"""企业页面配置只选择内置确定性查询和标题。"""

from html import escape
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict
from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.reconcile.business_facts import (
    count_differences,
    evidenced_shipped_base_qty,
    net_shipped_base_qty,
    ordered_base_qty,
    settlement_evidence,
    shipped_base_qty,
    signed_base_qty,
)
from shangmao.security.signed_link import LinkSecretNotConfiguredError, sign_detail_link


class Page(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str
    view: Literal["inventory", "settlements"]


def load_pages(folder: Path) -> dict[str, Page]:
    return {
        path.stem: Page.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
        for path in sorted((folder / "pages").glob("*.yaml"))
    }


def html_table(
    title: str,
    headers: tuple[str, ...],
    rows: list[list[Any]],
    documents: tuple[int, ...] = (),
    demo: bool = False,
    doc_prefix: str = "evidence",
) -> str:
    columns = "".join(f"<th>{escape(h)}</th>" for h in headers)
    body = ""
    for row in rows:
        cells = []
        for index, value in enumerate(row):
            if index in documents and value not in (None, "", "-"):
                links = []
                for number in value if isinstance(value, list) else [value]:
                    if number in (None, "", "-"):
                        continue
                    try:
                        url = sign_detail_link("/d", f"{doc_prefix}:{number}")
                    except LinkSecretNotConfiguredError:
                        links.append(escape(str(number)))
                    else:
                        url += "&demo=1" if demo else ""
                        links.append(f"<a href='{escape(url)}'>{escape(str(number))}</a>")
                display = "、".join(links) if links else "-"
            else:
                display = escape(str(value)) if value is not None else "待核"
            cells.append(f"<td>{display}</td>")
        body += "<tr>" + "".join(cells) + "</tr>"
    return (
        f"<table><caption>{escape(title)}</caption><thead><tr>{columns}</tr></thead>"
        f"<tbody>{body}</tbody></table>"
    )


def render_page(session: Session, page: Page, selector: str, demo: bool) -> str:
    if page.view == "inventory":
        counts = count_differences(session, selector)
        result = html_table(
            page.title,
            ("盘点单", "仓库", "商品", "应存", "实盘", "差异"),
            [
                [
                    r[k]
                    for k in (
                        "doc_no",
                        "warehouse_name",
                        "sku",
                        "expected",
                        "counted_qty",
                        "difference",
                    )
                ]
                for r in counts
            ],
            (0,),
            demo,
        )
        if selector:
            quantities = [
                f(session, selector)
                for f in (
                    ordered_base_qty,
                    evidenced_shipped_base_qty,
                    shipped_base_qty,
                    signed_base_qty,
                    net_shipped_base_qty,
                )
            ]
            result += html_table(
                "履约（基础单位）",
                ("订货", "交接已证实发", "全量实发", "签收", "净发货"),
                [quantities],
            )
        moves = session.execute(
            text(
                "SELECT doc_no,source_doc_no,move_kind,sku,from_warehouse,to_warehouse,base_qty "
                "FROM std_inventory_moves WHERE (:sku='' OR sku=:sku) "
                "ORDER BY business_date,doc_no,line_no"
            ),
            {"sku": selector},
        )
        return result + html_table(
            "库存移动凭据",
            ("流水单", "来源单", "类型", "商品", "出仓", "入仓", "数量"),
            [list(row) for row in moves],
            (0,),
            demo,
        )
    records = settlement_evidence(session, selector)
    rows = [
        [
            r["doc_no"],
            r["counterparty"],
            r["settled"],
            r["fees"],
            r["bank"],
            r["sources"],
            r["fee_docs"],
            r["bank_docs"],
        ]
        for r in records
    ]
    result = html_table(
        page.title,
        (
            "结算单",
            "结算方",
            "结算（分）",
            "费用（分）",
            "到账（分）",
            "业务凭据",
            "费用单",
            "银行回单",
        ),
        rows,
        (0, 5, 6, 7),
        demo,
    )
    missing = session.scalar(
        text("SELECT COUNT(*) FROM std_products WHERE unit_cost_cents IS NULL")
    )
    unallocated = session.execute(
        text(
            "SELECT doc_no,line_no,amount_cents FROM std_fee_items "
            "WHERE sku IS NULL ORDER BY doc_no,line_no"
        )
    )
    return (
        result
        + f"<p>缺成本商品 {int(missing or 0)} 项</p>"
        + html_table(
            "未分配到商品的费用（全公司）",
            ("费用单", "行", "金额（分）"),
            [list(row) for row in unallocated],
            (0,),
            demo,
        )
    )
