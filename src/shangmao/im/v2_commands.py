"""企微 V2.0 显式交互命令（V2-WO-04.5）：/today、/safety、/ack、/ignore。

纪律：
1. 仅识别显式前缀命令；非 V2 命令立即返回 None，且绝不调用 dedup_check
   （留给 V1.2 留言管道原样处理）；
2. 命中命令先 dedup_check 防重放：重复消息返回 duplicated=True 且不执行，
   杜绝 /ack、/ignore 被重放重复推进；
3. 命令体在 SAVEPOINT 内执行：业务校验错误与数据库约束/权限错误一律转为友好单行回执，绝不抛 500，
   且外层事务保持可用，调用方后续的 log_event 与幂等登记照常提交；
4. 身份（user_id / role）只来自服务端绑定表，绝不取自消息内容；
5. 行动状态映射：act_action_records 与 transition_action_status 仅允许
   open / in_progress / verified_closed / rejected / expired，
   因此「确认接手」映射为 in_progress，「忽略」映射为 rejected（须提供原因；业务员不可自行否决）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from shangmao.actions.cards import load_strategy_cards
from shangmao.actions.loop import (
    MAX_DAILY_PUSH_CAP,
    RoleHomeReport,
    create_action_from_signal,
    get_role_home_today_todos,
    transition_action_status,
)
from shangmao.im.gateway import InboundMessage, dedup_check
from shangmao.reconcile.safety_floor import evaluate_safety_floor
from shangmao.v2_runtime import sanitize_safety_floor_for_role, sanitize_sales_todo_text

ACK_TARGET_STATUS = "in_progress"
IGNORE_TARGET_STATUS = "rejected"

_TODAY_ALIASES: frozenset[str] = frozenset({"/today", "今日要办"})
_SAFETY_ALIASES: frozenset[str] = frozenset({"/safety", "资金安全带"})
_ACTION_ID_RE = re.compile(r"^[1-9]\d{0,18}$")
_SAFETY_SUMMARY_TOP = 3


@dataclass(frozen=True)
class V2CommandResult:
    """V2 命令处理结果：handled 恒为 True，duplicated=True 表示重放被幂等拦截。"""

    command: str
    receipt_text: str = ""
    duplicated: bool = False
    handled: bool = True


def _one_line(value: str) -> str:
    return " ".join(str(value).split())


def render_today_todos_text(report: RoleHomeReport) -> str:
    """把岗位「今日要办」渲染为简洁的 IM 文本（不带金额，最多展示钳制后的条数）。"""
    lines = [
        f"【今日要办】{report.as_of_date.isoformat()}（{report.role}，"
        f"最多 {report.effective_push_cap} 条）"
    ]
    if not report.items:
        lines.append("今日暂无待办行动")
    has_action = False
    has_signal = False
    for idx, item in enumerate(report.items, start=1):
        raw_title = (
            sanitize_sales_todo_text(item.title) if report.role == "sales" else item.title
        )
        title = _one_line(raw_title)
        if item.item_kind == "action":
            has_action = True
            due = item.due_date.isoformat() if item.due_date is not None else "—"
            overdue = "，已逾期" if item.is_overdue else ""
            lines.append(f"{idx}. [行动#{item.ref_id}] {title}（截止 {due}{overdue}）")
        else:
            has_signal = True
            lines.append(
                f"{idx}. [信号#{item.ref_id}] {title}（{item.signal_code}/{item.severity}）"
            )
    if report.overflow_count > 0:
        lines.append(f"另有 {report.overflow_count} 项已折叠，请登录工作台查看")
    hints: list[str] = []
    if has_action:
        hints.append("/ack <行动ID> 确认接手；/ignore <行动ID> <原因> 忽略")
    if has_signal:
        hints.append("/accept <信号ID> 认领信号生成行动")
    if hints:
        lines.append("回复 " + "；".join(hints))
    return "\n".join(lines)


def _parse_command(body: str) -> tuple[str, str] | None:
    """解析显式命令：返回 (command, args)；非 V2 命令返回 None。"""
    if body in _TODAY_ALIASES:
        return "today", ""
    if body in _SAFETY_ALIASES:
        return "safety", ""
    parts = body.split(maxsplit=1)
    head = parts[0] if parts else ""
    if head in ("/ack", "/ignore", "/accept"):
        return head[1:], (parts[1].strip() if len(parts) > 1 else "")
    return None


def _cmd_today(session: Session, tenant: str, role: str, user_id: str, eff_day: date) -> str:
    report = get_role_home_today_todos(
        session,
        tenant,
        role=role,
        user_id=user_id,
        as_of_date=eff_day,
        daily_push_cap=MAX_DAILY_PUSH_CAP,
    )
    return render_today_todos_text(report)


def _cmd_safety(session: Session, tenant: str, role: str, eff_day: date) -> str:
    if role == "sales":
        return "当前岗位（sales）无权查看资金安全带，请联系主管或财务。"
    raw_report = evaluate_safety_floor(session, tenant, as_of_date=eff_day)
    report = sanitize_safety_floor_for_role(raw_report, role)
    critical = [a for a in report.alerts if a.severity == "critical"]
    warning = [a for a in report.alerts if a.severity != "critical"]
    head = (
        f"【资金安全带】{eff_day.isoformat()}：命中 {len(report.alerts)} 条"
        f"（critical {len(critical)} / warning {len(warning)}）"
    )
    if not report.alerts:
        return (
            f"{head}。本次 6 项安全带 0 命中，披露 {len(report.disclosures)} 条，"
            "不视为平安，请以工作台体检为准。"
        )
    lines = [head]
    ranked = sorted(report.alerts, key=lambda a: (a.severity != "critical", a.invariant_id))
    for alert in ranked[:_SAFETY_SUMMARY_TOP]:
        lines.append(f"- [{alert.invariant_id[:5]}] {_one_line(alert.detail)}")
    if len(report.alerts) > _SAFETY_SUMMARY_TOP:
        lines.append(f"- 其余 {len(report.alerts) - _SAFETY_SUMMARY_TOP} 条请登录工作台查看")
    if report.disclosures:
        lines.append(f"披露 {len(report.disclosures)} 条：{_one_line(report.disclosures[0])}")
    return "\n".join(lines)


def _cmd_ack(session: Session, tenant: str, user_id: str, args: str, eff_day: date) -> str:
    action_txt = args.strip()
    if not _ACTION_ID_RE.fullmatch(action_txt):
        return "用法：/ack <行动ID>（正整数），例如 /ack 12"
    record = transition_action_status(
        session,
        tenant,
        action_id=int(action_txt),
        new_status=ACK_TARGET_STATUS,
        actor_user_id=user_id,
        as_of_date=eff_day,
    )
    return (
        f"行动 #{record.action_id} 已确认接手（状态 {record.status}，"
        f"截止 {record.due_date.isoformat()}）。"
    )


def _cmd_ignore(
    session: Session, tenant: str, user_id: str, args: str, eff_day: date
) -> str:
    usage = "用法：/ignore <行动ID> <原因>，例如 /ignore 12 重复建单取消"
    parts = args.split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        return usage
    action_txt, reason = parts[0], parts[1].strip()
    if not _ACTION_ID_RE.fullmatch(action_txt):
        return usage
    record = transition_action_status(
        session,
        tenant,
        action_id=int(action_txt),
        new_status=IGNORE_TARGET_STATUS,
        actor_user_id=user_id,
        reason=reason,
        as_of_date=eff_day,
    )
    return f"行动 #{record.action_id} 已忽略（原因：{_one_line(reason)[:40]}）。"


def _cmd_accept(
    session: Session, tenant: str, role: str, user_id: str, args: str, eff_day: date
) -> str:
    sig_txt = args.strip()
    if not _ACTION_ID_RE.fullmatch(sig_txt):
        return "用法：/accept <信号ID>（正整数），例如 /accept 12"
    sig_id = int(sig_txt)
    sig_row = (
        session.execute(
            text(
                "SELECT signal_id, signal_code, status, billing_customer_id"
                " FROM sig_signal_events"
                " WHERE tenant_id = :t AND signal_id = :sid"
            ),
            {"t": tenant, "sid": sig_id},
        )
        .mappings()
        .one_or_none()
    )
    if sig_row is None:
        raise LookupError(f"未找到信号 #{sig_id}")
    if str(sig_row["status"]) != "open":
        raise ValueError(f"信号 #{sig_id} 当前状态为 {sig_row['status']}，无法重复认领")
    lib = load_strategy_cards()
    matched, disclosures = lib.match_for_signal(str(sig_row["signal_code"]), as_of_date=eff_day)
    if not matched:
        reason = disclosures[0] if disclosures else f"信号 {sig_row['signal_code']} 暂无可用策略卡"
        raise ValueError(reason)
    card = matched[0]
    if not card.candidate_actions:
        raise ValueError(f"策略卡 {card.card_id} 缺少候选动作")
    opt_id = card.candidate_actions[0].option_id
    bc_val = (
        int(sig_row["billing_customer_id"])
        if sig_row["billing_customer_id"] is not None
        else None
    )
    created = create_action_from_signal(
        session,
        tenant,
        signal_id=sig_id,
        card_id=card.card_id,
        selected_option=opt_id,
        owner_user_id=user_id,
        due_date=eff_day + timedelta(days=3),
        as_of_date=eff_day,
        library=lib,
        owner_role_override=role if role != "sales" else None,
        billing_customer_id=bc_val,
    )
    record = transition_action_status(
        session,
        tenant,
        action_id=created.action_id,
        new_status=ACK_TARGET_STATUS,
        actor_user_id=user_id,
        as_of_date=eff_day,
    )
    return (
        f"信号 #{sig_id} 已认领并生成行动 #{record.action_id}（状态 {record.status}，"
        f"截止 {record.due_date.isoformat()}）。"
    )


def _friendly(exc: Exception) -> str:
    if isinstance(exc, PermissionError):
        return f"无权操作：{_one_line(str(exc))}"
    if isinstance(exc, LookupError):
        return f"未找到：{_one_line(str(exc))}"
    return f"操作未完成：{_one_line(str(exc))}"


_DB_FAILURE_TEXT = "操作未完成：数据库约束或权限限制，请稍后重试或联系管理员。"


def handle_v2_command(
    session: Session,
    msg: InboundMessage,
    *,
    user_id: str,
    role: str,
    as_of_date: date | None = None,
) -> V2CommandResult | None:
    """处理一条企微消息中的 V2 显式命令；非 V2 命令返回 None（不做任何幂等登记）。"""
    parsed = _parse_command(msg.text.strip())
    if parsed is None:
        return None
    command, args = parsed
    if not dedup_check(session, msg.tenant_id, msg.channel, msg.msg_id):
        return V2CommandResult(command=command, receipt_text="", duplicated=True)
    eff_day = as_of_date or datetime.now(ZoneInfo("Asia/Shanghai")).date()
    try:
        with session.begin_nested():
            if command == "today":
                receipt = _cmd_today(session, msg.tenant_id, role, user_id, eff_day)
            elif command == "safety":
                receipt = _cmd_safety(session, msg.tenant_id, role, eff_day)
            elif command == "ack":
                receipt = _cmd_ack(session, msg.tenant_id, user_id, args, eff_day)
            elif command == "accept":
                receipt = _cmd_accept(session, msg.tenant_id, role, user_id, args, eff_day)
            else:
                receipt = _cmd_ignore(session, msg.tenant_id, user_id, args, eff_day)
    except (ValueError, PermissionError, LookupError) as exc:
        receipt = _friendly(exc)
    except SQLAlchemyError:
        receipt = _DB_FAILURE_TEXT
    return V2CommandResult(command=command, receipt_text=receipt)
