"""啄客AI 参谋单元测试：意图分类、三态舍入、零出网锁 Fail-Closed、润色强校验、限流与 XSS 守门。"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

from shangmao.api.ai_advisor import (
    _LLM_SEMAPHORE,
    AdvisorPolishContext,
    AdvisorRateLimitError,
    _assert_response_text_clean,
    _fmt_int,
    _fmt_num,
    _fmt_pct,
    _fmt_wan,
    _fmt_yuan,
    _load_runtime_strict,
    advisor_request_slot,
    classify_advisor_intent,
    maybe_polish_advisor_reply,
    reset_advisor_rate_limits,
)
from shangmao.api.cockpit_schemas import AdvisorChatResponse, AdvisorMetric
from shangmao.v2_config.compiler import ConfigCandidate, compile_config, write_lock_file

pytestmark = pytest.mark.unit

_REPO_ROOT = Path(__file__).resolve().parents[2]
_COCKPIT_DIR = _REPO_ROOT / "src" / "shangmao" / "api" / "static" / "cockpit"


class _StubGateway:
    def __init__(self, reply_text: str) -> None:
        self.reply_text = reply_text
        self.called = 0
        self.last_messages: list[dict[str, str]] = []

    def chat(
        self,
        messages: list[dict[str, str]],
        *,
        temperature: float = 0.0,
        max_tokens: int | None = None,
        timeout_seconds: float | None = None,
    ) -> str:
        _ = (temperature, max_tokens, timeout_seconds)
        self.called += 1
        self.last_messages = list(messages)
        return self.reply_text


def _sample_response(
    reply: str = "本期净销售 ¥10,000.00，共 12 单。",
    *,
    role: str = "boss",
) -> AdvisorChatResponse:
    return AdvisorChatResponse(
        intent="overview",
        intent_label="经营全貌速览",
        engine_mode="deterministic",
        role=role,
        role_label="老板全局",
        reply=reply,
    )


def test_classify_advisor_intent_all_domains() -> None:
    cases: list[tuple[str, str | None, str]] = [
        ("本期经营全貌怎么样？卖了多少钱？", None, "overview"),
        ("目前有哪些高危经营预警和出血点？", None, "alerts"),
        ("毛利三因子瀑布怎么拆解？", None, "margin_waterfall"),
        ("本期营收相比上月为什么波动？", None, "attribution"),
        ("今天要办哪些事？", None, "today_actions"),
        ("最畅销的重点商品和沉默门店有哪些？", None, "top_products_customers"),
        ("仓库里有哪些真临期和过期死货？", None, "inventory_expiry"),
        ("客户应收欠款和期间费用投产怎么样？", None, "expenses"),
        ("帮我做一次资金安全带和主数据脏点体检", None, "safety_floor"),
        ("业务员团队人效排行怎么样？", None, "efficiency"),
        ("仓配发货时效和盘点差异怎么样？", None, "fulfillment"),
        ("近几周的周度趋势怎么样？", None, "weekly"),
        ("怎么接入我自己公司的 ERP 或 WorkBuddy MCP？", None, "help"),
        ("随便打字", "alerts", "alerts"),
    ]
    for msg, explicit, expected in cases:
        assert classify_advisor_intent(msg, explicit) == expected, (msg, explicit)


def test_formatting_round_half_up_and_strict_tristate() -> None:
    """不变量 #1：统一 Decimal ROUND_HALF_UP 与三态口径（None/bool -> 待核，负数正负号正确）。"""
    # 1,235,000 分 = 12,350 元 = 1.235 万 -> ROUND_HALF_UP 必为 1.24万（绝非银行家舍入 1.23万）
    assert _fmt_wan(1_235_000) == "1.24万"
    assert _fmt_wan(-1_235_000) == "-1.24万"
    assert _fmt_yuan(-1_185_752) == "-¥11,857.52"
    assert _fmt_yuan(0) == "¥0.00"
    assert _fmt_yuan(None) == "待核"
    assert _fmt_yuan(True) == "待核"
    assert _fmt_wan(None) == "待核"
    assert _fmt_pct(None) == "待核"
    assert _fmt_pct(12.35) == "12.4%"
    assert _fmt_num(None, " 品") == "待核"
    assert _fmt_int(None, " 家") == "待核"
    assert _fmt_int(0, " 家") == "0 家"


def test_runtime_lock_strict_standard_dir_tamper_and_mismatch_fail_closed(
    tmp_path: Path,
) -> None:
    """P0-1：标准目录 <root>/<tid>/、篡改 1 字节、租户不匹配三种场景一律 Fail-Closed 禁出网。"""
    tid = "tenant_alpha"
    tenant_dir = tmp_path / tid
    tenant_dir.mkdir(parents=True)

    # 1. 无锁文件：不强制纯本地
    rt_none, blocked_none, notice_none = _load_runtime_strict(tmp_path, tid)
    assert rt_none is None
    assert blocked_none is False
    assert notice_none == ""

    # 2. 标准目录放置 pure_on_premise_template_only 合法锁 -> 强禁出网
    compiled_local = compile_config(
        tid,
        [
            ConfigCandidate(
                "security.deployment_mode",
                "pure_on_premise_template_only",
                "L1_security_and_safety_floor",
                "q_sec_1",
                signoff_owner="老板",
                evidence_ref="EV-SEC-1",
            )
        ],
        available_evidence_refs={"EV-SEC-1"},
        allowed_signoff_owners={"老板"},
    )
    lock_path = write_lock_file(compiled_local, tenant_dir)
    rt_ok, blocked_ok, notice_ok = _load_runtime_strict(tmp_path, tid)
    assert rt_ok is not None
    assert blocked_ok is True
    assert "纯本地" in notice_ok

    # 3. 租户不匹配（其他租户来读这份锁）-> Fail-Closed 强禁出网
    other_dir = tmp_path / "tenant_other"
    other_dir.mkdir(parents=True)
    (other_dir / "effective_config.lock.yaml").write_text(
        lock_path.read_text(encoding="utf-8"), encoding="utf-8"
    )
    rt_mis, blocked_mis, notice_mis = _load_runtime_strict(tmp_path, "tenant_other")
    assert rt_mis is None
    assert blocked_mis is True
    assert "Fail-Closed" in notice_mis

    # 4. 合法允许脱敏出网锁被篡改 1 个字节 -> Fail-Closed 强禁出网，绝不静默降级
    compiled_remote = compile_config(
        tid,
        [
            ConfigCandidate(
                "security.deployment_mode",
                "local_db_masked_domestic_api",
                "L1_security_and_safety_floor",
                "q_sec_2",
                signoff_owner="老板",
                evidence_ref="EV-SEC-2",
            )
        ],
        available_evidence_refs={"EV-SEC-2"},
        allowed_signoff_owners={"老板"},
    )
    lock_remote = write_lock_file(compiled_remote, tenant_dir)
    rt_rem, blocked_rem, _ = _load_runtime_strict(tmp_path, tid)
    assert rt_rem is not None
    assert blocked_rem is False

    tampered = lock_remote.read_text(encoding="utf-8").replace(
        "local_db_masked_domestic_api", "local_db_masked_domestic_apX"
    )
    lock_remote.write_text(tampered, encoding="utf-8")
    rt_tam, blocked_tam, notice_tam = _load_runtime_strict(tmp_path, tid)
    assert rt_tam is None
    assert blocked_tam is True
    assert "Fail-Closed" in notice_tam


def test_advisor_llm_polish_zero_egress_and_pure_on_premise_block(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resp = _sample_response()
    gw = _StubGateway("本期净销售 ¥10,000.00，共 12 单。")
    ctx_ok = AdvisorPolishContext(
        eligible=True,
        intent="overview",
        redacted_question="本期卖了多少",
        polish_base_reply=resp.reply,
        local_reply_suffix="",
        safe_tool_rows=[{"net_sales_cents": 1_000_000, "valid_order_count": 12}],
        pure_on_premise=False,
    )

    monkeypatch.setenv("SMB_ZERO_EGRESS", "1")
    out_zero = maybe_polish_advisor_reply(resp, ctx_ok, gateway=gw)  # type: ignore[arg-type]
    assert out_zero.engine_mode == "deterministic"
    assert gw.called == 0

    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    ctx_local = AdvisorPolishContext(
        eligible=True,
        intent="overview",
        redacted_question="本期卖了多少",
        polish_base_reply=resp.reply,
        local_reply_suffix="",
        safe_tool_rows=[{"net_sales_cents": 1_000_000, "valid_order_count": 12}],
        pure_on_premise=True,
    )
    out_local = maybe_polish_advisor_reply(resp, ctx_local, gateway=gw)  # type: ignore[arg-type]
    assert out_local.engine_mode == "deterministic"
    assert gw.called == 0


def test_advisor_polish_verifier_blocks_semantic_direction_null_and_entity_attacks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1-1：严拦涨跌反转、无数字一切正常、NULL改0、虚构实体、未溯源数字，放行忠实改写。"""
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)

    # 场景 A：环比 +5.0% 归因，模型反转写成“环比下降 5.0%” -> 必拦截
    attr_base = (
        "本期（2026-09-01 ~ 2026-10-01）净销售 ¥10,500.00，较基期 ¥10,000.00 "
        "增加 ¥500.00（环比增长 5.0%）；已核实现场原因 1 条、待核原因 0 项。"
    )
    attr_resp = _sample_response(attr_base)
    attr_ctx = AdvisorPolishContext(
        eligible=True,
        intent="attribution",
        redacted_question="为什么波动",
        polish_base_reply=attr_base,
        local_reply_suffix="",
        safe_tool_rows=[
            {
                "current_cents": 1_050_000,
                "baseline_cents": 1_000_000,
                "delta_cents": 50_000,
                "change_pct": 5.0,
                "verified_fact_count": 1,
                "unverified_cause_count": 0,
            }
        ],
        pure_on_premise=False,
    )
    flip_gw = _StubGateway(
        "2026-09-01 到 2026-10-01 净销售 ¥10,500.00，比基期 ¥10,000.00 "
        "减少 ¥500.00，环比下降 5.0%，已核 1 条、待核 0 项。"
    )
    out_flip = maybe_polish_advisor_reply(attr_resp, attr_ctx, gateway=flip_gw)  # type: ignore[arg-type]
    assert flip_gw.called == 1
    assert out_flip.engine_mode == "deterministic"
    assert out_flip.reply == attr_base

    # 场景 A2（R2-P2-2）：即便 base 其他分句已出现“下降”，模型把 +5.0% 分句写成“下降 5.0%”仍必拦截
    mixed_base = (
        "2026-09-01 ~ 2026-10-01：净销售 ¥10,500.00，较基期 ¥10,000.00 增加 ¥500.00"
        "（环比增长 5.0%）；退货率下降 0.3%，已核 1 条。"
    )
    mixed_ctx = AdvisorPolishContext(
        eligible=True,
        intent="attribution",
        redacted_question="未入库神秘客户李四问为什么波动",
        polish_base_reply=mixed_base,
        local_reply_suffix="",
        safe_tool_rows=[
            {
                "period_start": "2026-09-01",
                "period_end": "2026-10-01",
                "current_cents": 1_050_000,
                "baseline_cents": 1_000_000,
                "delta_cents": 50_000,
                "change_pct": 5.0,
                "return_rate_pct": 0.3,
                "verified_fact_count": 1,
            }
        ],
        pure_on_premise=False,
    )
    clause_flip_gw = _StubGateway(
        "2026-09-01 ~ 2026-10-01：净销售 ¥10,500.00，较基期 ¥10,000.00 变化 ¥500.00"
        "（环比下降 5.0%）；退货率 0.3%，已核 1 条。"
    )
    out_clause_flip = maybe_polish_advisor_reply(
        _sample_response(mixed_base), mixed_ctx, gateway=clause_flip_gw  # type: ignore[arg-type]
    )
    assert out_clause_flip.engine_mode == "deterministic"
    # R2-P2-5：确认未入库自由文本原话从未随 prompt 外发
    sent_mixed = "\n".join(m["content"] for m in clause_flip_gw.last_messages)
    assert "未入库神秘客户李四" not in sent_mixed

    # 场景 B：无数字“一切正常，无需处理预警” -> 必拦截
    al_base = "截至 2026-09-30，共识别 3 项待处理经营预警（高危 2 项）。"
    al_resp = _sample_response(al_base)
    al_ctx = AdvisorPolishContext(
        eligible=True,
        intent="alerts",
        redacted_question="有什么预警",
        polish_base_reply=al_base,
        local_reply_suffix="",
        safe_tool_rows=[{"active_count": 3, "critical_count": 2}],
        pure_on_premise=False,
    )
    zero_num_gw = _StubGateway("一切正常，无需处理预警。")
    out_zero = maybe_polish_advisor_reply(al_resp, al_ctx, gateway=zero_num_gw)  # type: ignore[arg-type]
    assert out_zero.engine_mode == "deterministic"

    # 场景 C：NULL("待核") 被模型偷换成 "0元"（尽管 returns_cents=0 在事实行里）-> 必拦截
    null_base = "本期（2026-09-01 ~ 2026-10-01）净销售 待核，共 12 单。"
    null_resp = _sample_response(null_base)
    null_ctx = AdvisorPolishContext(
        eligible=True,
        intent="overview",
        redacted_question="本期卖了多少",
        polish_base_reply=null_base,
        local_reply_suffix="",
        safe_tool_rows=[{"net_sales_cents": None, "returns_cents": 0, "valid_order_count": 12}],
        pure_on_premise=False,
    )
    null_gw = _StubGateway("2026-09-01 ~ 2026-10-01 净销售 0 元，共 12 单。")
    out_null = maybe_polish_advisor_reply(null_resp, null_ctx, gateway=null_gw)  # type: ignore[arg-type]
    assert out_null.engine_mode == "deterministic"

    # 场景 D：模型虚构引号实体「假超市」或虚构数字 -> 必拦截
    base_ok = "2026-09-01 ~ 2026-10-01：净销售 ¥10,000.00，共 12 单。"
    resp_ok = _sample_response(base_ok + " 已核毛利一 ¥2,000.00。")
    ctx_ok = AdvisorPolishContext(
        eligible=True,
        intent="overview",
        redacted_question="本期卖了多少",
        polish_base_reply=base_ok,
        local_reply_suffix=" 已核毛利一 ¥2,000.00。",
        safe_tool_rows=[
            {
                "period_start": "2026-09-01",
                "period_end": "2026-10-01",
                "net_sales_cents": 1_000_000,
                "valid_order_count": 12,
            }
        ],
        pure_on_premise=False,
    )
    ent_gw = _StubGateway(
        "2026-09-01 ~ 2026-10-01 重点客户【虚构百货】助力净销售 ¥10,000.00，共 12 单。"
    )
    out_ent = maybe_polish_advisor_reply(resp_ok, ctx_ok, gateway=ent_gw)  # type: ignore[arg-type]
    assert out_ent.engine_mode == "deterministic"

    hall_gw = _StubGateway("2026-09-01 ~ 2026-10-01 净销售 ¥999,999.00，共 12 单。")
    out_hall = maybe_polish_advisor_reply(resp_ok, ctx_ok, gateway=hall_gw)  # type: ignore[arg-type]
    assert out_hall.engine_mode == "deterministic"

    # 场景 E：忠实保留全部数字与日期 -> 通过校验，且本地毛利后缀原样拼接、外发消息绝不含毛利
    good_gw = _StubGateway(
        "在 2026-09-01 到 2026-10-01 期间，累计实现净销售 ¥10,000.00，共成交 12 单。"
    )
    out_good = maybe_polish_advisor_reply(resp_ok, ctx_ok, gateway=good_gw)  # type: ignore[arg-type]
    assert good_gw.called == 1
    assert out_good.engine_mode == "llm_verified"
    assert "已核毛利一 ¥2,000.00" in out_good.reply
    sent_blob = "\n".join(m["content"] for m in good_gw.last_messages)
    assert "毛利" not in sent_blob
    assert "2,000" not in sent_blob


def test_rate_limiter_and_llm_semaphore_and_role_text_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1-3 & P2-2：验证单用户限流触发、LLM 并发满额瞬时回落、以及岗位文本扫雷。"""
    reset_advisor_rate_limits()
    for _ in range(3):
        with advisor_request_slot("t_rl", "u_rl", "127.0.0.1", user_limit=3, ip_limit=10):
            pass
    with (
        pytest.raises(AdvisorRateLimitError),
        advisor_request_slot("t_rl", "u_rl", "127.0.0.1", user_limit=3, ip_limit=10),
    ):
        pass
    reset_advisor_rate_limits()

    # LLM 信号量满额时非阻塞回落确定性模板
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    resp = _sample_response("本期净销售 ¥10,000.00，共 12 单。")
    ctx = AdvisorPolishContext(
        eligible=True,
        intent="overview",
        redacted_question="本期卖了多少",
        polish_base_reply=resp.reply,
        local_reply_suffix="",
        safe_tool_rows=[{"net_sales_cents": 1_000_000, "valid_order_count": 12}],
        pure_on_premise=False,
    )
    gw = _StubGateway("本期净销售 ¥10,000.00，有效订单 12 单。")
    assert _LLM_SEMAPHORE.acquire(blocking=False)
    assert _LLM_SEMAPHORE.acquire(blocking=False)
    try:
        out = maybe_polish_advisor_reply(resp, ctx, gateway=gw)  # type: ignore[arg-type]
        assert out.engine_mode == "deterministic"
        assert gw.called == 0
    finally:
        _LLM_SEMAPHORE.release()
        _LLM_SEMAPHORE.release()

    # 岗位文本扫雷：ops 响应若含“已核毛利一”或“进价/成本价”立即抛 PermissionError
    for bad_txt in (
        "净销售 ¥10,000.00，已核毛利一 ¥2,000.00。",
        "某商品进价 12.5 元。",
        "商品成本价偏高。",
    ):
        leaked_ops = AdvisorChatResponse(
            intent="overview",
            intent_label="经营全貌速览",
            engine_mode="deterministic",
            role="ops",
            role_label="运营经理",
            reply=bad_txt,
            metrics=[AdvisorMetric(label="测试", value="1")],
        )
        with pytest.raises(PermissionError):
            _assert_response_text_clean(leaked_ops, "ops")


def test_ai_advisor_js_pure_dom_xss_guard_and_logo_unification() -> None:
    forbidden = (
        (r"\.innerHTML\b", "禁止使用 innerHTML"),
        (r"\.outerHTML\b", "禁止使用 outerHTML"),
        (r"\binsertAdjacentHTML\b", "禁止使用 insertAdjacentHTML"),
        (r"\beval\s*\(", "禁止使用 eval"),
        (r"\bnew\s+Function\s*\(", "禁止使用 new Function"),
        (r"\bdocument\.write\s*\(", "禁止使用 document.write"),
        (r"javascript:", "禁止 javascript: 伪协议"),
        (r"\bon(?:click|error|load|mouseover)\s*=", "禁止拼接内联事件属性"),
    )
    for fname in ("ai_advisor.js", "unified_nav.js"):
        src = (_COCKPIT_DIR / fname).read_text(encoding="utf-8")
        for pat, msg in forbidden:
            assert not re.search(pat, src, flags=re.IGNORECASE), f"{fname} 违规：{msg}"
        assert "🤖" not in src, f"{fname} 不应残留旧机器人表情"

    ai_wb_src = (_COCKPIT_DIR / "ai_workbench.js").read_text(encoding="utf-8")
    assert "🤖" not in ai_wb_src

    index_html = (_COCKPIT_DIR / "index.html").read_text(encoding="utf-8")
    assert "🤖" not in index_html
    assert "/static/cockpit/ai_advisor.css" in index_html
    assert "/static/brand/logo-mark-light.svg" in index_html
    assert "/static/brand/logo-mark-dark.svg" in index_html
    assert "/static/brand/logo-mark-micro-light.svg" in index_html
    assert "/static/brand/logo-mark-micro-dark.svg" in index_html
    assert index_html.index("/static/cockpit/ai_advisor.js") < index_html.index(
        "/static/cockpit/app.js"
    )

    advisor_js = (_COCKPIT_DIR / "ai_advisor.js").read_text(encoding="utf-8")
    assert "/static/brand/logo-avatar-light.svg" in advisor_js
    assert "/static/brand/logo-avatar-dark.svg" in advisor_js
    assert "确定性 SQL 核算" not in advisor_js
    assert "可选脱敏润色" not in advisor_js
    assert "通过只读 MCP 直连" not in ai_wb_src
    mobile_qr_js = (_COCKPIT_DIR / "mobile_qr.js").read_text(encoding="utf-8")
    assert "lan_enabled" in mobile_qr_js

    from shangmao.auth.network_info import _is_lan_ipv4

    assert _is_lan_ipv4("192.168.18.84") is True
    assert _is_lan_ipv4("10.0.1.5") is True
    assert _is_lan_ipv4("172.16.0.10") is True
    assert _is_lan_ipv4("100.64.0.1") is True
    assert _is_lan_ipv4("198.18.0.1") is False
    assert _is_lan_ipv4("127.0.0.1") is False

    unav_js = (_COCKPIT_DIR / "unified_nav.js").read_text(encoding="utf-8")
    assert "/static/brand/logo-mark-micro-dark.svg" in unav_js

    mobile_html = (_COCKPIT_DIR / "mobile" / "index.html").read_text(encoding="utf-8")
    assert "/static/cockpit/ai_advisor.css" in mobile_html
    assert "/static/cockpit/ai_advisor.js" in mobile_html
    assert "/static/brand/logo-mark-light.svg" in mobile_html
    assert "/static/brand/logo-mark-dark.svg" in mobile_html

    v2_html = (_COCKPIT_DIR.parent / "v2" / "index.html").read_text(encoding="utf-8")
    assert "/static/cockpit/ai_advisor.css" in v2_html
    assert "/static/cockpit/ai_advisor.js" in v2_html
    assert "/static/v2/v2_evolution.css" in v2_html
    assert "/static/v2/v2_evolution.js" in v2_html
    assert 'id="panel-evolution"' in v2_html
    assert "/static/brand/logo-mark-light.svg" in v2_html
    assert "/static/brand/logo-mark-dark.svg" in v2_html

    v2_evo_js = (_COCKPIT_DIR.parent / "v2" / "v2_evolution.js").read_text(encoding="utf-8")
    for pat, msg in forbidden:
        assert not re.search(pat, v2_evo_js, flags=re.IGNORECASE), f"v2_evolution.js 违规：{msg}"
    v2_evo_css = (_COCKPIT_DIR.parent / "v2" / "v2_evolution.css").read_text(encoding="utf-8")
    emoji_re = re.compile(r"[\U0001F300-\U0001F6FF\U0001F900-\U0001FAFF\u2600-\u26FF\u2700-\u27BF]")
    for label, txt in (
        ("ai_advisor.js", advisor_js),
        ("v2_evolution.js", v2_evo_js),
        ("v2_evolution.css", v2_evo_css),
    ):
        assert not emoji_re.search(txt), f"{label} 违反 UI Design Harness 零系统 Emoji 红线"

    node = shutil.which("node")
    if node:
        js_targets = [
            _COCKPIT_DIR / "ai_advisor.js",
            _COCKPIT_DIR / "ai_workbench.js",
            _COCKPIT_DIR / "mobile_qr.js",
            _COCKPIT_DIR / "admin_users.js",
            _COCKPIT_DIR / "unified_nav.js",
            _COCKPIT_DIR / "app.js",
            _COCKPIT_DIR / "mobile" / "mobile_app.js",
            _COCKPIT_DIR.parent / "v2" / "v2_evolution.js",
            _COCKPIT_DIR.parent / "v2" / "v2_app.js",
        ]
        for js_path in js_targets:
            res = subprocess.run(
                [node, "--check", str(js_path)],
                capture_output=True,
                text=True,
            )
            assert res.returncode == 0, f"{js_path.name} JS 语法错误:\n{res.stderr}"


def test_advisor_plain_language_guard_and_boss_prompts() -> None:
    """防回归守卫：对话界面的大白话提示词、文案和毛利锁状态翻译不得回退成工程黑话。"""
    from shangmao.api.ai_advisor import (
        _DIRTY_CHECK_ZH,
        _INTENT_LABELS,
        _SAFETY_INV_ZH,
        _WATERFALL_DIM_ZH,
        _WATERFALL_LOCK_ZH,
    )

    advisor_js = (_COCKPIT_DIR / "ai_advisor.js").read_text(encoding="utf-8")
    for jargon in (
        "毛利与三因子瀑布",
        "拆解销量规模",
        "对比基期净销",
        "四层增长与控供诊断",
        "接入 ERP / WorkBuddy",
        "T+7 / T+14 / T+30",
        "去 V2 看完整瀑布",
    ):
        assert jargon not in advisor_js, f"ai_advisor.js 残留黑话：{jargon}"

    for key, zh in _WATERFALL_LOCK_ZH.items():
        assert key.startswith("locked_")
        assert "locked_" not in zh
        assert "brand_x_channel" not in zh
    for zh in _WATERFALL_DIM_ZH.values():
        assert "_" not in zh
    for zh in (*_SAFETY_INV_ZH.values(), *_DIRTY_CHECK_ZH.values(), *_INTENT_LABELS.values()):
        assert "sf_" not in zh
        assert "md_" not in zh
        assert "V2" not in zh

    plain_boss_cases = (
        ("这段时间生意怎么样？销售额、订单和铺货情况如何？", "overview"),
        ("现在最要紧的风险有哪些，哪几件要先处理？", "alerts"),
        ("这段时间赚了多少毛利、毛利率怎么样？对比上月差在哪？", "margin_waterfall"),
        ("这段时间生意相比上期为什么涨跌？一线核实到哪些原因？", "attribution"),
        ("今天先办哪几件事最要紧？", "today_actions"),
        ("仓库里有哪些快过期卖不完的货和过期死货需要处理？", "inventory_expiry"),
        ("现在客户欠款、回款和费用花了多少？", "expenses"),
        (
            "帮我查查最近停购的老店，看看是压货没消化、账期卡住，还是业务员因为欠款高不敢供货？",
            "growth_meta_diagnosis",
        ),
        ("怎么接入我自己公司的 ERP，或者怎么连电脑 AI 助手提问？", "help"),
    )
    for q_txt, expected in plain_boss_cases:
        assert classify_advisor_intent(q_txt) == expected, (q_txt, expected)

