"""WO-38 单元测试：分页去重后唯一明细核对与 uvicorn 访问日志签名脱敏。"""

from __future__ import annotations

import logging
from pathlib import Path

from shangmao.cli import _UvicornSigRedactFilter
from shangmao.connectors.adapters import extract_page_info_from_files


def test_wo38_pagination_reconciles_unique_count_after_dedup(tmp_path: Path) -> None:
    # 1) A, B, C 三条不重（total=3, dedup=0 -> 核平）
    p1 = tmp_path / "c1" / "销售明细查询_第1页.json"
    p2 = tmp_path / "c1" / "销售明细查询_第2页.json"
    info_ok = extract_page_info_from_files(
        [p1, p2],
        {
            p1.name: {"current": 1, "total": 3, "records": [{"id": "A"}, {"id": "B"}]},
            p2.name: {"current": 2, "total": 3, "records": [{"id": "C"}]},
        },
        deduped_count=0,
    )
    assert info_ok["missing_pages"] == []
    assert info_ok["actual_record_count"] == 3
    assert info_ok["unique_record_count"] == 3
    assert info_ok["page_count_reconciled"] == "ok"
    assert "无缺页" in str(info_ok["pagination_note"])

    # 2) A, B, B 跨页重叠掩盖缺失 C（total=3, 实读3, 去重1 -> 唯一2 < 3 -> 未核平）
    info_overlap_short = extract_page_info_from_files(
        [p1, p2],
        {
            p1.name: {"current": 1, "total": 3, "records": [{"id": "A"}, {"id": "B"}]},
            p2.name: {"current": 2, "total": 3, "records": [{"id": "B"}]},
        },
        deduped_count=1,
    )
    assert info_overlap_short["missing_pages"] == []
    assert info_overlap_short["actual_record_count"] == 3
    assert info_overlap_short["unique_record_count"] == 2
    assert info_overlap_short["page_count_reconciled"] == "missing"
    assert "跨页重叠" in str(info_overlap_short["pagination_note"])

    # 3) 拉卡拉 L-401, L-402 第1页 + L-402 第2页（total=2, 实读3, 去重1 -> 唯一2 == 2 -> 核平）
    lk1 = tmp_path / "lk" / "订单查询_第1页.json"
    lk2 = tmp_path / "lk" / "订单查询_第2页.json"
    info_lk = extract_page_info_from_files(
        [lk1, lk2],
        {
            lk1.name: {"page": 1, "total": 2, "orders": [{"id": "401"}, {"id": "402"}]},
            lk2.name: {"page": 2, "total": 2, "orders": [{"id": "402"}]},
        },
        deduped_count=1,
    )
    assert info_lk["missing_pages"] == []
    assert info_lk["unique_record_count"] == 2
    assert info_lk["page_count_reconciled"] == "ok"

    # 4) 声明 total=5, size=2 但仅有第1页 2 条 -> 缺第 2, 3 页
    pgap = tmp_path / "gap" / "销售明细查询_第1页.json"
    info_gap = extract_page_info_from_files(
        [pgap],
        {pgap.name: {"current": 1, "size": 2, "total": 5, "records": [{"id": "A"}, {"id": "B"}]}},
        deduped_count=0,
    )
    assert info_gap["missing_pages"] == [2, 3]
    assert info_gap["page_count_reconciled"] == "missing"


def test_wo38_uvicorn_sig_redact_filter() -> None:
    flt = _UvicornSigRedactFilter()
    rec = logging.LogRecord(
        name="uvicorn.access",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg='%s - "%s %s HTTP/%s" %d',
        args=(
            "127.0.0.1:12345",
            "GET",
            "/d?obj=sales_order%3ASO-1&exp=1700&sig=SECRET_SIG_ABC",
            "1.1",
            200,
        ),
        exc_info=None,
    )
    assert flt.filter(rec) is True
    rendered = rec.getMessage()
    assert "SECRET_SIG_ABC" not in rendered
    assert "sig=[REDACTED]" in rendered
