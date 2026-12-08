"""留言管道：自由留言入档 + 1 行回执 + 「改XX店」「撤回」更正。

- 身份三元组只来自 im_user_bindings（服务端维护），绝不取自消息内容；
- msg_id 幂等防重；撤回/改店只作用于本人最近一条留言；
- 入档的是个人库记录（RLS 锁本人），门店关联存 im_note_state。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import NoResultFound
from sqlalchemy.orm import Session

from shangmao.im.gateway import InboundMessage, build_note_receipt, dedup_check
from shangmao.knowledge.personal_kb import add_record
from shangmao.semantic.entity_resolver import Ambiguous, Resolved, resolve_customer


class IdentityUnknown(PermissionError):
    """企微 UserId 未绑定内部身份。"""


def resolve_identity(
    session: Session,
    channel: str,
    external_user_id: str,
    *,
    corp_id: str = "",
) -> tuple[str, str, str]:
    """外部 UserId -> (tenant_id, user_id, role)。通过受限 SECURITY DEFINER 函数精确单行解析。"""
    try:
        row = session.execute(
            text(
                "SELECT tenant_id, user_id, role"
                " FROM fn_resolve_im_binding(:c, :e, :corp)"
            ),
            {"c": channel, "e": external_user_id, "corp": corp_id},
        ).one()
    except NoResultFound:
        raise IdentityUnknown(f"未绑定的外部用户: {external_user_id}") from None
    return str(row[0]), str(row[1]), str(row[2])


def _latest_note_state(
    session: Session, tenant: str, user: str
) -> dict[str, Any] | None:
    row = session.execute(
        text(
            "SELECT s.record_id, s.customer_id, s.withdrawn FROM im_note_state s"
            " JOIN kb_personal_records r ON r.record_id = s.record_id"
            " WHERE s.tenant_id = :t AND r.owner_user_id = :u"
            " ORDER BY s.record_id DESC LIMIT 1"
        ),
        {"t": tenant, "u": user},
    ).mappings().first()
    return dict(row) if row is not None else None


@dataclass
class NoteResult:
    receipt_text: str
    record_id: int | None
    duplicated: bool = False


_EXPLICIT_REASSIGN_RE = re.compile(r"^改(?:成|为|到|记到|记为|[：:\s]+)\s*(.+)$")
_NON_STORE_REASSIGN_RE = re.compile(
    r"^(?:明[天日]|后天|大后天|今天|今日|本?周[一二三四五六日天]|下周|月[初底中]|"
    r"[一二三四五六七八九十\d]+[天日号周月点件箱瓶元块]|"
    r"(?:一下|价格|地址|时间|日期|送货|配送|陈列|数量|促销))"
)
_COMMON_NON_REASSIGN_PREFIXES: tuple[str, ...] = (
    "改天",
    "改日",
    "改期",
    "改价",
    "改单",
    "改货",
    "改款",
    "改数",
    "改陈列",
    "改送",
    "改约",
    "改签",
    "改址",
    "改配",
    "改了",
    "改一",
    "改下",
    "改善",
    "改进",
    "改造",
    "改动",
    "改好",
)


def _extract_reassign_target(body: str) -> str | None:
    """仅当显式表达改记目标客户时提取店名，严防正常笔记（如'改天去顺发超市送货'）被劫持。"""
    if any(body.startswith(pfx) for pfx in _COMMON_NON_REASSIGN_PREFIXES):
        return None
    if any(ch in body for ch in ("，", ",", "。", "！", "!", "？", "?")):
        return None
    m = _EXPLICIT_REASSIGN_RE.match(body)
    if m:
        cand = m.group(1).strip()
        if not cand or len(cand) > 32 or _NON_STORE_REASSIGN_RE.match(cand):
            return None
        return cand
    if not body.startswith("改") or len(body) <= 1 or len(body) > 20:
        return None
    cand_short = body[1:].strip()
    if not cand_short or _NON_STORE_REASSIGN_RE.match(cand_short):
        return None
    return cand_short


def handle_note_message(
    session: Session, msg: InboundMessage, *, user_id: str
) -> NoteResult:
    """处理一条已认证留言。返回回执文本（由调用方经 IMGateway 发送）。"""
    if not dedup_check(session, msg.tenant_id, msg.channel, msg.msg_id):
        return NoteResult(receipt_text="（重复消息，已忽略）", record_id=None, duplicated=True)

    body = msg.text.strip()
    if body == "撤回":
        state = _latest_note_state(session, msg.tenant_id, user_id)
        if state is None or state["withdrawn"]:
            return NoteResult("没有可撤回的留言。", None)
        session.execute(
            text("UPDATE im_note_state SET withdrawn = TRUE WHERE record_id = :r"),
            {"r": state["record_id"]},
        )
        return NoteResult("已撤回你上一条留言。", int(state["record_id"]))

    reassign_spoken = _extract_reassign_target(body)
    if reassign_spoken is not None:
        state = _latest_note_state(session, msg.tenant_id, user_id)
        if state is None or state["withdrawn"]:
            return NoteResult("没有可更正的留言。", None)
        r = resolve_customer(session, msg.tenant_id, reassign_spoken)
        if isinstance(r, Resolved):
            session.execute(
                text("UPDATE im_note_state SET customer_id = :c WHERE record_id = :r"),
                {"c": r.customer_id, "r": state["record_id"]},
            )
            return NoteResult(f"已改记到 {r.name}。", int(state["record_id"]))
        if isinstance(r, Ambiguous):
            return NoteResult(f"「{reassign_spoken}」有多家候选：{r.prompt_options()}，"
                              "请回复完整店名。", int(state["record_id"]))
        return NoteResult(f"没找到「{reassign_spoken}」这家店，留言维持原样。",
                          int(state["record_id"]))

    rec = add_record(
        session, msg.tenant_id, user_id, source="wecom_note", content=body,
        recorded_at=msg.timestamp, idempotency_key=f"{msg.channel}:{msg.msg_id}",
    )
    # 留言里提到的店：整句交给消歧器（店名/别名包含匹配 + 别名 + 模糊），不猜词
    customer_id = None
    r = resolve_customer(session, msg.tenant_id, body)
    if isinstance(r, Resolved):
        customer_id = r.customer_id
    session.execute(
        text("INSERT INTO im_note_state (tenant_id, record_id, customer_id)"
             " VALUES (:t, :r, :c)"),
        {"t": msg.tenant_id, "r": rec.record_id, "c": customer_id},
    )
    store_name = None
    if customer_id is not None:
        store_name = session.execute(
            text("SELECT name FROM std_customers WHERE customer_id = :c"),
            {"c": customer_id},
        ).scalar()
    receipt = build_note_receipt(rec.record_id, str(store_name) if store_name else None)
    return NoteResult(receipt.text, rec.record_id)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()
