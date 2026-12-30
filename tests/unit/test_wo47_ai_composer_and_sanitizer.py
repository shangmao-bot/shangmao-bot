"""WO-47 单元测试：脱敏变体/重叠合并/循环导入、离线编辑/最小权限逻辑与前端安全门禁。"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from shangmao.api.cockpit_auth import ViewerContext
from shangmao.modules import sanitizer as san_mod
from shangmao.modules.composer import (
    _UNSUPPORTED_HINTS,
    _clamp_visibility_for_actor,
    _derive_offline_title,
    _extract_exclusions,
    _extract_json_object,
)

pytestmark = pytest.mark.unit


def _viewer(role: str = "boss") -> ViewerContext:
    return ViewerContext(
        tenant_id="t-unit",
        user_id="owner",
        role=role,
        is_demo=False,
    )


def test_sanitizer_first_import_has_no_circular_import() -> None:
    """P2-8：在干净子进程中首个导入 shangmao.modules.sanitizer 不得触发循环导入。"""
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import shangmao.modules.sanitizer as s; assert s.SanitizerLoadError",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"循环导入失败: {proc.stderr}"


def test_sanitizer_variants_separators_money_docno_and_restore_rules(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P0-2：覆盖带分隔符手机号/座机/身份证、多种金额变体、单号、全角空格及非 PII 还原边界。"""
    monkeypatch.setattr(
        san_mod,
        "_query_matching_entities",
        lambda _s, _v, _h: [
            ("customer", "华润万家"),
            ("product", "特供酸奶礼盒"),
        ],
    )
    raw = (
        "帮我做个TOP-10门店排行，查华润　万家（进价是12.8）买的特供酸奶礼盒，"
        "单号 XS-2024-11-03-007，"
        "手机 138-0013-8000、139 0013 9000 和 138.1234.5678，座机 0755 8888 6666，"
        "身份证 110101 19900101 123X，银行卡 6222-0212-3456-7890-123，"
        "邮箱 boss@demo.cn，金额 12,345、1.2亿、3.5w、3千、五万元、一百块、¥888888.88"
    )
    redacted_list, summary = san_mod.sanitize_prompt_texts(
        session=None,  # type: ignore[arg-type]
        viewer=_viewer(),
        texts=[raw],
    )
    redacted = redacted_list[0]
    assert summary.redacted_text == redacted
    assert summary.entities_masked == 2
    assert summary.patterns_masked >= 14
    # N-P2-1：非单号的“TOP-10门店排行”必须保留业务语义不被吃掉
    assert "TOP-10门店排行" in redacted
    for secret in (
        "华润",
        "万家",
        "特供酸奶礼盒",
        "XS-2024-11-03-007",
        "138-0013-8000",
        "139 0013 9000",
        "138.1234.5678",
        "0755 8888 6666",
        "110101",
        "123X",
        "6222",
        "boss@demo.cn",
        "12,345",
        "1.2亿",
        "3.5w",
        "3千",
        "五万元",
        "一百块",
        "888888.88",
        "12.8",
    ):
        assert secret not in redacted, f"脱敏遗漏：{secret!r} 仍出现在 {redacted!r}"
    # 上下文词"进价是"保留语义，仅数字被掩码
    assert "进价是" in redacted

    # restore_safe_display 仅还原单实体非 PII（客户/商品），绝不还原单号/电话/金额/卡号
    restored = summary.restore_safe_display(redacted)
    assert "华润万家" in restored
    assert "特供酸奶礼盒" in restored
    for pii in (
        "XS-2024-11-03-007",
        "138-0013-8000",
        "0755 8888 6666",
        "123X",
        "boss@demo.cn",
        "12,345",
        "1.2亿",
        "3.5w",
        "五万元",
        "12.8",
    ):
        assert pii not in restored


def test_sanitizer_overlapping_entities_merged_and_spoofed_brackets_escaped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P0-2 + P2-3：重叠实体合并替换绝不漏残片；用户伪造 ⟦C1⟧ 提前转义。"""
    monkeypatch.setattr(
        san_mod,
        "_query_matching_entities",
        lambda _s, _v, _h: [
            ("customer", "利民超市总店"),
            ("customer", "华润利民"),
        ],
    )
    texts = [
        "核对华润利民超市总店和用户伪造的⟦C1⟧以及⟦TEL1⟧",
    ]
    redacted, summary = san_mod.sanitize_prompt_texts(
        session=None,  # type: ignore[arg-type]
        viewer=_viewer(),
        texts=texts,
    )
    out = redacted[0]
    # 两实体交叠合并成一个 ⟦E1⟧，绝不残余"超市总店"或"华润"
    assert "华润" not in out
    assert "利民" not in out
    assert "超市总店" not in out
    assert "⟦E1⟧" in out
    # 伪造占位符已转义为 〔C1〕/〔TEL1〕
    assert "〔C1〕" in out
    assert "〔TEL1〕" in out
    # 合并块 ⟦E1⟧ 不参与 restore_safe_display
    assert "超市总店" not in summary.restore_safe_display(out)


def test_offline_helpers_safe_title_exclusions_visibility_and_hints() -> None:
    """P1-1 / P1-2 / P1-3 / P2-9 单元测试。"""
    # P1-2：引号内含危险字符或全空白时自动清洗或回退默认标题
    t1 = _derive_offline_title("做个《<b>门店</b>》看板 热销", ["products.pareto_abc"])
    assert "<" not in t1
    assert ">" not in t1
    t2 = _derive_offline_title('做个"   "看板 热销', ["products.pareto_abc"])
    assert t2 == "热销商品与铺货动销专题"

    # P1-1 + N-P2-5：删除意图识别，且“删掉热力图再加应收”无逗号时不误杀应收
    ex_w, ex_ds = _extract_exclusions("帮我删掉热力图，也不要毛利瀑布")
    assert "heatmap" in ex_w
    assert "stores.daily_heatmap" in ex_ds
    assert "finance.margin_waterfall" in ex_ds

    ex_w2, ex_ds2 = _extract_exclusions("删掉热力图再加应收")
    assert "heatmap" in ex_w2
    assert "finance.ar_top_balances" not in ex_ds2

    # P1-3：role_shared 但 suggested_roles 为空或无交集 -> 一律回落 private_owner
    v_boss = _viewer("boss")
    assert _clamp_visibility_for_actor(v_boss, ("boss", "finance"), "role_shared", []) == (
        "private_owner",
        ["boss"],
    )
    assert _clamp_visibility_for_actor(
        v_boss, ("boss", "finance"), "role_shared", ["sales"]
    ) == ("private_owner", ["boss"])
    assert _clamp_visibility_for_actor(
        v_boss, ("boss", "finance", "ops"), "role_shared", ["boss", "finance"]
    ) == ("role_shared", ["boss", "finance"])

    # P2-9："填写回款"不得误触 unsupported 关键词
    assert not any(tok in "帮我填写回款和应收核对看板" for tok in _UNSUPPORTED_HINTS)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ('{"mode":"clarify"}', {"mode": "clarify"}),
        ('```json\n{"mode":"compose","spec":{}}\n```', {"mode": "compose", "spec": {}}),
        (
            '说明文字\n{"mode":"unsupported","explanation":"超范围"}\n尾注',
            {"mode": "unsupported", "explanation": "超范围"},
        ),
    ],
)
def test_extract_json_object_valid(raw: str, expected: dict[str, Any]) -> None:
    assert _extract_json_object(raw) == expected


def test_extract_json_object_rejects_non_json() -> None:
    with pytest.raises(ValueError, match="未返回合法 JSON 对象"):
        _extract_json_object("这里根本没有 JSON")
    with pytest.raises(ValueError, match="未返回合法 JSON 对象"):
        _extract_json_object("[1, 2, 3]")


def test_wo47_frontend_static_security_and_race_guards() -> None:
    root = Path(__file__).resolve().parents[2] / "src/shangmao/api/static/cockpit"
    for fname in ("widgets.js", "module_renderer.js", "module_builder.js"):
        src = (root / fname).read_text(encoding="utf-8")
        for forbidden in (
            ".innerHTML",
            "insertAdjacentHTML",
            "outerHTML",
            "document.write",
            "eval(",
            "new Function",
        ):
            assert forbidden not in src, f"{fname} 严禁包含 {forbidden}"

    mb = (root / "module_builder.js").read_text(encoding="utf-8")
    for token in (
        "/api/workbench/modules/compose",
        "source_prompt",
        "cloneSectionsFromSpec",
        "disposeInside",
        "builderToken",
        "aiReqSeq",
        "manualDirty",
        "pendingAiResult",
    ):
        assert token in mb, f"module_builder.js 缺少关键防护标记: {token}"

    app_js = (root / "app.js").read_text(encoding="utf-8")
    assert "#mb-live-preview" in app_js
    assert "disposeInside" in app_js
    assert "builderToken" in app_js
    assert "&#39;" in app_js
    assert "buildWorkBuddyPrompt" in app_js
    assert "WorkBuddy进场自动校正执行手册.md" in app_js
    assert "data-wb-copy" in app_js

    charts_js = (root / "charts.js").read_text(encoding="utf-8")
    assert "function disposeInside(" in charts_js
