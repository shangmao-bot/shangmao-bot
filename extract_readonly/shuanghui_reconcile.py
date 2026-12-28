"""双汇云商离线月结。按来源保留金额，拒绝用一张表的均值覆盖另一张表。"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
import sys
from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal
from pathlib import Path

if __package__:
    from .shuanghui import DEFAULT, TYPES, make_directory, plan
else:
    from shuanghui import DEFAULT, TYPES, make_directory, plan

ZERO = Decimal("0")
CENT = Decimal("0.01")
SALES = [
    "itemTotalAmt",
    "costAmt",
    "grossAmt",
    "itemGoodsAmt",
    "itemTaxAmt",
    "disCountAmt",
    "itemQty",
]
GROSS = [
    "itemSaleAmt",
    "itemSaleCost",
    "itemSaleProfitAmt",
    "disAmt",
    "groupItemBrandAmt",
    "profitsAmt",
    "fullAmt",
    "lossAmt",
]
LOAN_TYPES = ("借还货出库单", "借还货入库单")
KEYS = {
    "brand": {k: k for k in GROSS},
    "product": {k: k for k in GROSS},
    "sales": {k: "sum" + k[:1].upper() + k[1:] for k in SALES},
    "fees": {"feeAmt": "feeTotal"},
    "clearing": {
        "realRecAmt": "sumRealRecAmt",
        "recAccountAmt": "sumRecAccountAmt",
        "discountAmt": "sumDiscountAmt",
        "preRecAmt": "sumPreRecAmt",
        "feeTotalAmt": "sumFeeTotalAmt",
        "billOccurAmt": "sumBillOccurAmt",
        "realClearAmt": "sumaRealClearAmt",
        "clearAmt": "sumClearAmt",
    },
    "purchases": {
        "itemQty": "itemQtyTotal",
        "basicUnitQty": "BasicUnitQtyTotal",
        "itemTotalAmt": "itemTotalAmtTotal",
        "itemTaxAmt": "itemTaxAmtTotal",
        "itemGoodsAmt": "itemGoodsAmtTotal",
    },
    "collections": {
        "realRecAmt": "RealRecAmt",
        "recAccountAmt": "RecAccountAmt",
        "discountAmt": "DiscountAmt",
        "preRecAmt": "PreRecAmt",
        "feeTotalAmt": "FeeTotalAmt",
    },
    "stock": {"itemCostAmt": "ItemCostAmt", "itemAmt": "ItemAmt", "itemQty": "ItemQty"},
    "summary": {
        "tolItemAmt": "sumTolItemAmt",
        "tolCostAmt": "sumTolCostAmt",
        "tolGrossRateAmt": "sumTolGrossRateAmt",
        "tolItemTaxAmt": "sumTaxAmt",
        "tolItemGoodsAmt": "sumItemAmt",
    },
}


def check(ok: bool, issue: str) -> None:
    if not ok:
        raise ValueError(issue)


def number(value: object, *, cents: bool = True) -> Decimal:
    s = format(value, "f") if isinstance(value, Decimal) else str(value)
    check(bool(re.fullmatch(r"-?\d{1,18}(?:\.\d{1,16})?", s)), "金额或数量缺失或非法")
    d = Decimal(s)
    check(not cents or d == d.quantize(CENT), "金额存在未声明的小数精度")
    return d


def total(rows: list, k: str, cents: bool = True) -> Decimal:
    return sum((number(r.get(k), cents=cents) for r in rows), ZERO)


def unique(rows: list, key: str) -> dict:
    index = {}
    for row in rows:
        val = str(row.get(key) or "").strip()
        check(bool(val) and val not in index, "缺失或重复标识 " + key)
        index[val] = row
    return index


def expected(report: str, start: str, end: str) -> dict:
    period = start[:7].replace("-", "")
    if report in ("brand", "product"):
        return {
            "queryType": "PP" if report == "brand" else "shangpin",
            "startPeriod": period,
            "endPeriod": period,
            "isContainRed": None,
        }
    if report == "fees":
        return {"startDate": start, "endDate": end, "billStatus": "B", "summaryMode": "day"}
    if report in ("sales", "summary"):
        filter_ = {"startBillDate": start, "endBillDate": end, "isRedFlush": "Y", "isNew": "N"}
        if report == "sales":
            return dict(filter_, isShowStandardPrice="N", isShowMinUnit="N")
        return dict(filter_, gatherType="BrandType", isCustomerAll="N")
    if report == "clearing":
        return {
            "startBillDate": start,
            "endBillDate": end,
            "clearSourceType": "REC",
            "isRedFlush": "Y",
        }
    if report == "purchases":
        return {"datetimeStart": start, "datetimeEnd": end, "isRed": "Y"}
    if report == "collections":
        return {
            "queryType": "kehu",
            "billStatus": "B",
            "dateTimeStart": start,
            "dateTimeEnd": end,
            "isContainRed": "Y",
        }
    if report == "stock":
        return {"dateTimeStart": start, "dateTimeEnd": end}
    if report == "movements":
        return {"account": "primary", "month": start[:7], "ledger": "区域立体价差"}
    if report == "pool":
        return {"startDate": start[:7], "endDate": start[:7]}
    filters = {"exeStartDate": start, "exeEndDate": end}
    return dict(filters, voucherNumSymbol=">") if report == "support" else filters


def in_range(day: str, doc: dict) -> bool:
    return doc["start"] <= day <= doc["end"] and date.fromisoformat(day).isoformat() == day


def verify(doc: dict) -> None:
    kind = doc["report"]
    check(kind in TYPES and doc["schema"] == "shys-projection-v1", "未知来源")
    start, end = doc["start"], doc["end"]
    check((kind, start, end) in plan([start[:7]], [kind]), "日期不在月度分段计划")
    check(doc["filters"] == expected(kind, start, end), "筛选条件不匹配 " + kind)
    rows = doc["rows"]
    n, size = doc["total"], doc["pageSize"]
    check(isinstance(rows, list) and len(rows) == n and 1 <= size <= 500, "行数与回执不符")
    check(
        doc["pages"] == max(1, (n + size - 1) // size) and doc["requests"] >= doc["pages"], "缺页"
    )
    ctrl = doc["control"]
    if kind in ("applications", "pool", "support"):
        check(ctrl == {"detailRowsOnly": n}, "无金额总计的报表行数不符")
    if not rows:
        check(kind in ("applications", "support", "pool"), "空表不能推定为零 " + kind)
        return
    for k, c in KEYS.get(kind, {}).items():
        money = kind != "stock" and k not in ("itemQty", "basicUnitQty")
        check(total(rows, k, money) == number(ctrl.get(c), cents=money), f"{kind} 合计不符 {c}")
    if kind == "clearing":
        check(all(in_range(r["billDate"], doc) for r in rows), "清欠日期越界")
        clearing_heads(rows)
    if kind == "purchases":
        for r in rows:
            check(in_range(r["billDate"], doc), "采购日期越界")
            check(
                all(
                    str(r.get(k) or "").strip()
                    for k in ("billNo", "itemCode", "unitName", "basicUnitName")
                ),
                "缺少采购单号、商品或单位",
            )
            check(
                r["billType"] in ("采购入库单", "采购退货单")
                and r["isRed"] in ("Y", "N")
                and r["isRedFlush"] in ("Y", "N")
                and not r["isRed"] == r["isRedFlush"] == "Y",
                "未知采购类型或红冲冲突",
            )
            sign = -1 if (r["billType"] == "采购退货单") != (r["isRed"] == "Y") else 1
            amount = number(r["itemTotalAmt"])
            check(
                number(r["itemQty"], cents=False) * sign > 0
                and number(r["basicUnitQty"], cents=False) * sign > 0
                and amount * sign >= 0,
                "采购金额或数量方向不符",
            )
            check(r["isGifts"] == ("Y" if amount == 0 else "N"), "采购赠品标志冲突")
            check(amount == number(r["itemGoodsAmt"]) + number(r["itemTaxAmt"]), "采购价税不符")
    if kind == "collections":
        other = [r for r in rows if r["customerCode"] is None]
        unique([r for r in rows if r["customerCode"] is not None], "customerCode")
        proof = doc.get("otherIncome")
        if other:
            check(
                len(other) == 1
                and isinstance(proof, dict)
                and proof["filters"] == dict(doc["filters"], recType="OTH")
                and proof["total"] == 1
                and proof["row"] == other[0]
                and doc["requests"] > doc["pages"],
                "无客户行缺少唯一的其他收入凭证",
            )
            for k, header in KEYS["collections"].items():
                check(number(other[0][k]) == number(proof["control"][header]), "其他收入控制数不符")
            check(
                all(number(other[0][k]) == 0 for k in ("discountAmt", "preRecAmt", "feeTotalAmt")),
                "其他收入含冲抵或优惠",
            )
        else:
            check(proof is None, "存在多余的其他收入凭证")
        for r in rows:
            check(
                number(r["realRecAmt"])
                == number(r["recAccountAmt"])
                + number(r["discountAmt"])
                + number(r["preRecAmt"])
                + number(r["feeTotalAmt"]),
                "收款总额与实收、优惠和冲抵之和不符",
            )
    if kind == "fees":
        for r in rows:
            daily = r["dayFee"]
            check(all(in_range(x["billDate"], doc) for x in daily), "费用日期越界")
            check(total(daily, "feeDayAmt") == number(r["feeAmt"]), "费用日明细不符")
    if kind in ("stock", "sales"):
        check(all(in_range(r["billDate"], doc) for r in rows), "单据日期越界")
    if kind == "pool":
        seen = set()
        for r in rows:
            pair = (r["account"], r["accountType"])
            check(pair not in seen and r["account"] in {"primary", "linked"}, "户头重复或未知")
            seen.add(pair)
            check(str(r["periodNumber"]) == start[:7].replace("-", ""), "户头月份错位")
            check(
                number(r["periodStartAmt"]) + number(r["periodInAmt"]) - number(r["periodOutAmt"])
                == number(r["periodEndAmt"]),
                "户头余额不平",
            )
    if kind == "sales":
        for r in rows:
            check(r["billStatus"] == "记账", "含未记账单据")
            check(
                r["isRed"] in ("Y", "N")
                and r["isRedFlush"] in ("是", "否")
                and (r["isRedFlush"] != "是" or r["isRed"] != "Y"),
                "红冲标记冲突",
            )
            check(r["billTypeName"] in ("销售出库单", "销售退货单"), "未知销售类型")
            check(
                all(
                    str(r.get(k) or "").strip()
                    for k in (
                        "billNo",
                        "customerCode",
                        "itemID",
                        "itemCode",
                        "minUnitName",
                        "unitName",
                    )
                ),
                "缺少单号、客户、商品或单位",
            )
            sign = -1 if (r["billTypeName"] == "销售退货单") != (r["isRed"] == "Y") else 1
            qty = number(r["itemQty"], cents=False)
            ratio = number(r["itemCovRatio"], cents=False)
            check(
                qty * sign > 0
                and ratio > 0
                and qty * ratio == number(r["minUnitqty"], cents=False),
                "方向或单位换算不符",
            )
            amount, cost = number(r["itemTotalAmt"]), number(r["costAmt"])
            check(amount * sign >= 0 and cost * sign >= 0, "金额或成本方向不符")
            check(amount - cost == number(r["grossAmt"]), "行毛利不符")
            check(r["isGifts"] == ("是" if amount == 0 else "否"), "赠品与零价不一致")
    if kind == "movements":
        check(
            rows[0]["category"] == "期初余额"
            and number(rows[0]["endAmt"]) == number(ctrl["periodStartAmt"])
            and number(rows[0]["inAmt"]) == number(rows[0]["outAmt"]) == 0,
            "期初余额存疑",
        )
        check(
            all(in_range(x["date"], doc) and x.get("billno") for x in rows[1:]),
            "资金池日期或单据异常",
        )
        inc, out = total(rows, "inAmt"), total(rows, "outAmt")
        check(
            inc == number(ctrl["periodInAmt"]) and out == number(ctrl["periodOutAmt"]),
            "资金池收支不符",
        )
        check(
            number(ctrl["periodStartAmt"]) + inc - out == number(ctrl["periodEndAmt"]),
            "期末余额不平",
        )
        # ERP may group categories out of order. Reconstruct only unique, dated steps.
        days: dict[str, dict[Decimal, list[Decimal]]] = defaultdict(lambda: defaultdict(list))
        for entry in rows[1:]:
            after = number(entry["endAmt"])
            before = after - number(entry["inAmt"]) + number(entry["outAmt"])
            days[entry["date"]][before].append(after)
        balance = number(ctrl["periodStartAmt"])
        for day in sorted(days):
            pending = days[day]
            while pending:
                options = pending.pop(balance, [])
                check(len(options) == 1, "逐笔余额断开或顺序不唯一，请核对原流水")
                balance = options[0]
        check(balance == number(ctrl["periodEndAmt"]), "逐笔余额与期末不符")
    if kind in ("applications", "support"):
        for r in rows:
            check(
                r.get("applyBillNo")
                and in_range(r["exeStartDate"], doc)
                and in_range(r["exeEndDate"], doc)
                and r["exeStartDate"] <= r["exeEndDate"],
                "促销活动跨期或缺少单号，请拆分复核",
            )
        if kind == "support":
            keys = {
                (r["billId"], r["rowNo"]) for r in rows if r["billId"] and r["rowNo"] is not None
            }
            check(len(keys) == len(rows), "重复或缺少申请明细行键")


def read_batches(paths: list[Path]) -> dict:
    batches = defaultdict(dict)
    scope = None
    for directory in paths:
        receipt = json.loads((directory / "receipt.json").read_text("utf-8"))
        if scope is None:
            scope = receipt["scope"]
        check(bool(re.fullmatch("[0-9a-f]{64}", scope)) and scope == receipt["scope"], "混合账套")
        files = receipt["files"]
        check(
            bool(files)
            and set(files)
            == {p.name for p in directory.glob("*.json") if p.name != "receipt.json"},
            "回执外文件或缺件",
        )
        for name, digest in files.items():
            path = directory / name
            check(path.is_file() and not path.is_symlink() and path.name == name, "路径异常")
            data = path.read_bytes()
            check(hashlib.sha256(data).hexdigest() == digest, "文件摘要不符")
            doc = json.loads(data, parse_float=Decimal)
            verify(doc)
            key = (doc["report"], doc["start"], doc["end"])
            month = doc["start"][:7]
            check(doc.get("scope") == scope and name == "_".join(key) + ".json", "账套或文件名不符")
            check(key not in batches[month], "重复月份区间")
            batches[month][key] = doc
    check(bool(batches), "没有可复算批次")
    return batches


def reconcile_support(heads: list, details: list, movements: list) -> dict:
    """只用申请原单号关联。活动、审核、入账、抵货分别保留。"""
    index = unique(heads, "applyBillNo")
    grouped = defaultdict(list)
    for r in details:
        grouped[r["applyBillNo"]].append(r)
    check(set(index) == set(grouped), "存在无单头或无明细的申请")
    posting = defaultdict(list)
    unmatched = []
    for r in movements:
        if r["category"] == "期初余额":
            continue
        k = r["billno"]
        if k in index and index[k]["account"] == "primary":
            check(number(r["outAmt"]) == 0, "申请号关联出账，须检查单据类型")
            posting[k].append(r)
        else:
            unmatched.append(r)
    claims = []
    for key, head in index.items():
        children = grouped[key]
        applied = number(head["applySupportAmt"])
        check(total(children, "supportAmt") == applied, "支持金额与申请单不一致")
        check(
            all(
                r["exeStartDate"] == head["exeStartDate"] and r["exeEndDate"] == head["exeEndDate"]
                for r in children
            ),
            "申请单与明细期间不一致",
        )
        cut = number(head["checkNoExeAmt"]) + number(head["checkTotalAmt"])
        converted = number(head["applySupportLastAmt"])
        archived = head["applyStatusName"] == "已归档" and head["isClose"] == "否"
        reviewed = head["zbCheckStatus"] == "Y"
        sent = head["isUpLoadErp"] == "Y"
        if not archived:
            state = "excluded"
        elif not (reviewed and sent):
            state = "pending"
        elif not (head["upLoadDateTime"] and applied == cut + converted):
            state = "exception"
        else:
            state = "uploaded"
        grouped_pay = Counter((r.get("storeCode"), r.get("payAmt")) for r in children)
        matches = posting.get(key, [])
        booked = total(matches, "inAmt") if matches else None
        match = "unseen"
        if matches:
            match = "by_number" if state == "uploaded" and converted == booked else "conflict"
        claims.append(
            {
                "bill": key,
                "account": head["account"],
                "activity": head["sourceLabelName"],
                "period": head["exeStartDate"][:7],
                "state": state,
                "source_status": head["applyStatusName"],
                "reviewed": reviewed,
                "sent": sent,
                "upload_date": head["upLoadDateTime"],
                "lines": len(children),
                "support": applied,
                "reduction": cut,
                "converted": converted,
                "line_pay_display": total(children, "payAmt"),
                "repeat_risk": any(n > 1 for n in grouped_pay.values()),
                "matching": match,
                "booked": booked,
                "posting_dates": [r["date"] for r in matches],
                "bank_receipt": None,
            }
        )
    return {
        "claims": claims,
        "unmatched_movements": unmatched,
        "matched_movements": sum(len(v) for v in posting.values()),
    }


def effective_rows(rows: list) -> list:
    """仅对已验证标记且当月红冲两边核平的单据使用。"""
    return [r for r in rows if r["isRed"] == "N" and r["isRedFlush"] == "否"]


def reversals(rows: list) -> dict:
    """被冲的原单和红字冲销单是两个标识。按多重集校验，不依据金额猜原单。"""

    def signature(r):
        return (
            r["customerCode"],
            r["itemID"],
            r["billTypeName"],
            r["isGifts"],
            r["minUnitName"],
            abs(number(r["minUnitqty"], cents=False)),
            abs(number(r["itemTotalAmt"])),
            abs(number(r["costAmt"])),
        )

    first = [r for r in rows if r["isRedFlush"] == "是"]
    other = [r for r in rows if r["isRed"] == "Y"]
    left = Counter(signature(r) for r in first)
    right = Counter(signature(r) for r in other)
    active = effective_rows(rows) if left == right else None
    return {
        "effective_rows": len(active) if active is not None else None,
        "effective_sales": (
            total([r for r in active if r["billTypeName"] == "销售出库单"], "itemTotalAmt")
            if active is not None
            else None
        ),
        "effective_returns": (
            -total([r for r in active if r["billTypeName"] == "销售退货单"], "itemTotalAmt")
            if active is not None
            else None
        ),
        "original_rows": len(first),
        "reversal_rows": len(other),
        "unpaired_original": (left - right).total(),
        "unpaired_reversal": (right - left).total(),
        "original_net": total(first, "itemTotalAmt"),
        "reversal_net": total(other, "itemTotalAmt"),
        "net_cost": total(first + other, "costAmt"),
    }


def clearing_heads(rows: list) -> dict:
    """同一收款单的金额在每条清欠行重复。先核原表总计，再还原唯一单头。"""
    grouped = defaultdict(list)
    pairs = set()
    fields = [*KEYS["collections"], "customerCode", "billDate", "isRed", "isRedFlush"]
    for r in rows:
        check(
            r["clearSourceType"] == "REC"
            and r["billStatus"] == "记账"
            and r["billTypeCode"] in ("销售出库单", "销售退货单", *LOAN_TYPES),
            "含未记账或未知来源的清欠单",
        )
        check(
            r["isRed"] in ("Y", "N")
            and r["isRedFlush"] in ("Y", "N")
            and not r["isRed"] == r["isRedFlush"] == "Y",
            "清欠红冲标记冲突",
        )
        pair = (r["billNo"], r["sourceBillNo"])
        check(
            all(str(k or "").strip() for k in (*pair, r["customerCode"])) and pair not in pairs,
            "缺失或重复的收款单和销售单对应关系",
        )
        pairs.add(pair)
        check(
            date.fromisoformat(r["sourceBillDate"]).isoformat() == r["sourceBillDate"],
            "销售单日期异常",
        )
        grouped[r["billNo"]].append(r)
    for lines in grouped.values():
        head = lines[0]
        check(all(r[k] == head[k] for r in lines for k in fields), "清欠单头字段不一致")
        check(
            total(lines, "realClearAmt")
            == number(head["realRecAmt"])
            == sum((number(head[k]) for k in KEYS["collections"] if k != "realRecAmt"), ZERO),
            "清欠冲抵金额与收款单不符",
        )
    return dict(grouped)


def clearing_review(
    rows: list, receipts: list, month: str, bill_items: dict, available: set
) -> dict:
    groups = clearing_heads(rows)
    heads = [lines[0] for lines in groups.values()]
    charges = defaultdict(Decimal)
    breakdown = {
        kind: {"bills": 0, "discount": ZERO} for kind in ("current", "previous", "mixed", "future")
    }
    missing = 0
    non_sales = []
    single = defaultdict(lambda: {"bills": 0, "discount": ZERO})
    mixed = ZERO
    for lines in groups.values():
        head = lines[0]
        periods = {r["sourceBillDate"][:7] for r in lines}
        brands = set()
        current_only = periods == {month}
        for r in lines:
            if r["billTypeCode"] in LOAN_TYPES:
                non_sales.append(r)
                current_only = False
                continue
            key = (r["sourceBillDate"][:7], r["sourceBillNo"])
            if key[0] not in available:
                missing += 1
                continue
            item = bill_items.get(key)
            check(
                item is not None
                and tuple(item[:3]) == (r["sourceBillDate"], r["customerCode"], r["billTypeCode"])
                and item[3] == number(r["billOccurAmt"]),
                "清欠明细与原销售单不匹配",
            )
            brands.update(item[4])
        discount = number(head["discountAmt"])
        if discount:
            charges[head["customerCode"]] += discount
            if current_only and len(brands) == 1:
                matched = single[next(iter(brands))]
                matched["bills"] += 1
                matched["discount"] += discount
            else:
                mixed += discount
            key = (
                "current"
                if periods == {month}
                else "previous"
                if max(periods) < month
                else "future"
                if max(periods) > month
                else "mixed"
            )
            breakdown[key]["bills"] += 1
            breakdown[key]["discount"] += discount
    # 两张表按独立口径保留，包括同额异户、相互抵消的差异。缺少汇总时未知。
    for receipt in receipts:
        charges[receipt["customerCode"]] -= number(receipt["discountAmt"])
    unmatched = [v for v in charges.values() if v != ZERO]
    return {
        "rows": len(rows),
        "receipt_bills": len(groups),
        "discount_bills": sum(number(r["discountAmt"]) != 0 for r in heads),
        "discount_on_rows": total(rows, "discountAmt"),
        "discount_once": total(heads, "discountAmt"),
        "duplicate_discount_avoided": total(rows, "discountAmt") - total(heads, "discountAmt"),
        "receipts_on_sales": total(heads, "realRecAmt"),
        "recorded_received": total(heads, "recAccountAmt"),
        "by_sales_period": breakdown,
        "sales_matched": len(rows) - missing - len(non_sales),
        "loan_rows": len(non_sales),
        "loan_cleared": total(non_sales, "realClearAmt"),
        "current_single_brand": dict(single),
        "discount_unallocated": mixed,
        "outside_supplied_months": missing,
        "receipt_before_sale": sum(r["billDate"] < r["sourceBillDate"] for r in rows),
        "customer_discounts_matched": not unmatched if receipts else None,
        "customers_in_dispute": len(unmatched) if receipts else None,
        "absolute_discount_difference": sum(map(abs, unmatched), ZERO) if receipts else None,
        "bank_receipt": None,
    }


def purchase_summary(rows: list) -> dict:
    """比较同商品、单位、数量和金额的红字组成，不能据此推断具体对应单号。"""

    def signature(r):
        return (
            r["itemCode"],
            r["billType"],
            r["unitName"],
            r["basicUnitName"],
            abs(number(r["itemQty"], cents=False)),
            abs(number(r["basicUnitQty"], cents=False)),
            abs(number(r["itemTotalAmt"])),
            abs(number(r["itemTaxAmt"])),
        )

    first = [r for r in rows if r["isRedFlush"] == "Y"]
    other = [r for r in rows if r["isRed"] == "Y"]
    left = Counter(signature(r) for r in first)
    right = Counter(signature(r) for r in other)
    return {
        "rows": len(rows),
        "bill_count": len({r["billNo"] for r in rows}),
        "original_rows": len(first),
        "reversal_rows": len(other),
        "unpaired_original": (left - right).total(),
        "unpaired_reversal": (right - left).total(),
        "reversal_net_with_originals": total(first + other, "itemTotalAmt"),
        "gift_rows_including_red": sum(r["isGifts"] == "Y" for r in rows),
        "net_tax_inclusive": total(rows, "itemTotalAmt"),
        "net_goods": total(rows, "itemGoodsAmt"),
        "net_tax": total(rows, "itemTaxAmt"),
    }


def product_review(rows: list, products: dict) -> dict:
    """已核平冲销后，在同一月份内按商品核对。原单名称只留在本机报告。"""
    grouped = defaultdict(list)
    renamed = defaultdict(list)
    for row in effective_rows(rows):
        pid = str(row["itemID"])
        item = products[pid]
        grouped[pid].append(row)
        check(row.get("itemSpec") == item.get("itemSpec"), "销售与商品表规格不符")
        original = str(row.get("itemName") or "").strip()
        reported = str(item.get("itemName") or "").strip()
        check(bool(original and reported), "商品品名缺失")
        if original != reported:
            renamed[pid, original, reported].append(row)

    differences = []
    for pid, item in products.items():
        lines = grouped.get(pid, [])
        check(len({r["minUnitName"] for r in lines}) <= 1, "同商品最小单位不一致")
        check(total(lines, "itemTotalAmt") == number(item["itemSaleAmt"]), "商品销售额不匹配")
        sent = total([r for r in lines if r["billTypeName"] == "销售出库单"], "minUnitqty", False)
        back = -total([r for r in lines if r["billTypeName"] == "销售退货单"], "minUnitqty", False)
        for field, actual in (("salQty", sent), ("returnQty", back), ("itemSaleQty", sent - back)):
            check(number(item.get(field), cents=False) == actual, "商品销退数量不符 " + field)
        cost = number(item["itemSaleCost"]) - total(lines, "costAmt")
        gross = number(item["itemSaleProfitAmt"]) - total(lines, "grossAmt")
        if cost or gross:
            differences.append({"code": item["itemCode"], "cost_delta": cost, "gross_delta": gross})
    return {
        "products": len(products),
        "with_sales": len(grouped),
        "cost_delta_count": sum(d["cost_delta"] != ZERO for d in differences),
        "gross_delta_count": sum(d["gross_delta"] != ZERO for d in differences),
        "cost_delta_abs": sum((abs(d["cost_delta"]) for d in differences), ZERO),
        "gross_delta_abs": sum((abs(d["gross_delta"]) for d in differences), ZERO),
        "differences": differences,
        "name_rows": sum(len(rs) for rs in renamed.values()),
        "name_notice": (
            "原单与商品表品名不同，按原单核实归属，不能自动认定厂投。" if renamed else None
        ),
        "name_changes": [
            {
                "code": products[pid]["itemCode"],
                "original": original,
                "reported": reported,
                "rows": len(rs),
                "net_sales": total(rs, "itemTotalAmt"),
                "line_gross": total(rs, "grossAmt"),
            }
            for (pid, original, reported), rs in sorted(renamed.items())
        ],
    }


def analyse_month(month: str, batch: dict) -> tuple[dict, list, dict]:
    check(all(j in batch for j in plan([month], list(DEFAULT))), "未取得完整的单月报表 " + month)
    by_type = defaultdict(list)
    controls = {}
    for key in sorted(batch):
        doc = batch[key]
        by_type[doc["report"]].extend(doc["rows"])
        if doc["report"] != "sales":
            controls[doc["report"]] = doc["control"]
    sales = by_type["sales"]
    products = unique(by_type["product"], "itemID")
    brands = unique(by_type["brand"], "goodsBrandName")
    summary = unique(by_type["summary"], "brandName")
    gross, items, fees = (controls[k] for k in ("brand", "product", "fees"))
    groups = defaultdict(list)
    bills = {}
    for r in sales:
        pid = str(r["itemID"])
        check(pid in products and products[pid]["itemCode"] == r["itemCode"], "商品映射缺失")
        brand = products[pid]["goodsBrandName"]
        check(brand in brands, "品牌映射缺失")
        groups[brand].append(r)
        party = (r["customerCode"], r["billDate"], r["billTypeName"], r["isRed"])
        check(bills.setdefault(r["billNo"], party) == party, "单号对应多个客户、日期或方向")
    check(
        total(sales, "itemTotalAmt")
        == number(gross["itemSaleAmt"])
        == number(items["itemSaleAmt"])
        == number(controls["summary"]["sumTolItemAmt"]),
        "四个销售来源未核平",
    )
    check(
        number(gross["groupItemBrandAmt"])
        == number(fees["feeTotal"])
        == number(items["groupItemBrandAmt"]),
        "费用与毛利查询未核平",
    )
    receipts = controls.get("collections")
    collection_check = None
    if receipts is not None:
        collection_check = {
            "group_rows": len(by_type["collections"]),
            "customer_rows": sum(r["customerCode"] is not None for r in by_type["collections"]),
            "noncustomer_receipts": total(
                [r for r in by_type["collections"] if r["customerCode"] is None], "realRecAmt"
            ),
            "discounted_rows": sum(number(r["discountAmt"]) != 0 for r in by_type["collections"]),
            "total": number(receipts["RealRecAmt"]),
            "recorded_received": number(receipts["RecAccountAmt"]),
            "discount": number(receipts["DiscountAmt"]),
            "prepaid_offset": number(receipts["PreRecAmt"]),
            "fee_offset": number(receipts["FeeTotalAmt"]),
            "discount_less_brand": number(receipts["DiscountAmt"]) - number(gross["disAmt"]),
            "bank_receipt": None,
        }
    pool = by_type["pool"]
    moves = by_type["movements"]
    primary = [r for r in pool if r["account"] == "primary" and r["accountType"] == "REGION"]
    if moves:
        check(
            len(primary) == 1
            and all(
                number(primary[0][k]) == number(controls["movements"][k])
                for k in ("periodStartAmt", "periodInAmt", "periodOutAmt", "periodEndAmt")
            ),
            "资金池单头与明细不匹配",
        )
    views = []
    for brand, b in brands.items():
        rs = groups[brand]
        check(
            brand in summary
            and total(rs, "itemTotalAmt")
            == number(b["itemSaleAmt"])
            == number(summary[brand]["tolItemAmt"]),
            "分品牌销售额不匹配",
        )
        gifts = [r for r in rs if r["isGifts"] == "是"]
        views.append(
            {
                "brand": brand,
                "sales": b["itemSaleAmt"],
                "cost": b["itemSaleCost"],
                "gross": b["itemSaleProfitAmt"],
                "expenses": b["groupItemBrandAmt"],
                "concession": b["disAmt"],
                "reported_profit": b["profitsAmt"],
                "cost_detail": total(rs, "costAmt"),
                "gross_detail": total(rs, "grossAmt"),
                "gift_cost_included": total(gifts, "costAmt"),
                "gift_lines": len(gifts),
                "gross_before_gifts": total(rs, "grossAmt") + total(gifts, "costAmt"),
            }
        )

    # 同口径独立求和，跨报表差异必须显示。有差额时不产生最终利润。
    def bridge(head: dict) -> Decimal:
        return (
            number(head["itemSaleProfitAmt"])
            - number(head["groupItemBrandAmt"])
            - number(head["disAmt"])
            + number(head["groupForOtherPayAmt"])
            + number(head["fullAmt"])
            - number(head["lossAmt"])
        )

    red = reversals(sales)
    detail_gp = total(sales, "grossAmt")
    below = {
        "brand_gp_less_lines": number(gross["itemSaleProfitAmt"]) - detail_gp,
        "summary_gp_less_lines": number(controls["summary"]["sumTolGrossRateAmt"]) - detail_gp,
        "product_gp_less_lines": number(items["itemSaleProfitAmt"]) - detail_gp,
        "brand_cost_less_lines": number(gross["itemSaleCost"]) - total(sales, "costAmt"),
        "summary_cost_less_lines": number(controls["summary"]["sumTolCostAmt"])
        - total(sales, "costAmt"),
        "product_cost_less_lines": number(items["itemSaleCost"]) - total(sales, "costAmt"),
        "brand_profit_unexplained": number(gross["profitsAmt"]) - bridge(gross),
        "product_profit_unexplained": number(items["profitsAmt"]) - bridge(items),
        "stock_less_product_net": total(by_type["stock"], "itemCostAmt", False)
        - number(items["fullAmt"])
        + number(items["lossAmt"]),
    }
    gift = [r for r in sales if r["isGifts"] == "是"]
    return (
        {
            "month": month,
            "sales_count": len(sales),
            "bill_count": len(bills),
            "customers": len({r["customerCode"] for r in sales}),
            "reversal_check": red,
            "product_check": (
                product_review(sales, products) if red["effective_rows"] is not None else None
            ),
            "red": sum(r["isRed"] == "Y" for r in sales),
            "returns": sum(r["billTypeName"] == "销售退货单" for r in sales),
            "gifts": len(gift),
            "net_sales": total(sales, "itemTotalAmt"),
            "net_cost": total(sales, "costAmt"),
            "line_gross": detail_gp,
            "included_gift_cost": total(gift, "costAmt"),
            "line_discount_display": total(sales, "disCountAmt"),
            "zero_cost_rows": sum(r["costAmt"] == 0 for r in sales),
            "fee_total": fees["feeTotal"],
            "collection_check": collection_check,
            "clearing_check": None,
            "purchase_check": (
                purchase_summary(by_type["purchases"]) if "purchases" in controls else None
            ),
            "brand_gross": gross["itemSaleProfitAmt"],
            "concession": gross["disAmt"],
            "other_pay": gross["groupForOtherPayAmt"],
            "brand_reported": gross["profitsAmt"],
            "item_reported": items["profitsAmt"],
            "gain": items["fullAmt"],
            "loss": items["lossAmt"],
            "stock_net": controls["stock"]["ItemCostAmt"],
            "pool_balance": primary[0]["periodEndAmt"] if primary else None,
            "pool_has_detail": bool(moves),
            "differences": below,
            "brands": views,
            "final_profit": None,
        },
        sales,
        products,
    )


def summarize_period(months: list) -> dict:
    """只合计可加的交易与发生额，保持明细、品牌口径分开。缺月不补零。"""
    fields = (
        "net_sales",
        "net_cost",
        "line_gross",
        "fee_total",
        "brand_gross",
        "concession",
        "other_pay",
        "brand_reported",
        "included_gift_cost",
        "gain",
        "loss",
    )
    first = months[0]["month"]
    last = months[-1]["month"]
    span = (int(last[:4]) - int(first[:4])) * 12 + int(last[-2:]) - int(first[-2:]) + 1
    summed = {k: total(months, k) for k in fields}
    # 红字含销退冲回，所有负数合计不能作为经营销退。未核平月份不外推。
    controls = [m["reversal_check"] for m in months]
    for key in ("effective_sales", "effective_returns", "effective_rows"):
        summed[key] = (
            sum(c[key] for c in controls) if all(c[key] is not None for c in controls) else None
        )
    summed.update(
        periods=[r["month"] for r in months],
        consecutive=span == len(months),
        sales_count=sum(r["sales_count"] for r in months),
        brand_cost=sum((total(m["brands"], "cost") for m in months), ZERO),
        brand_less_lines=summed["brand_gross"] - summed["line_gross"],
        purchase_net=(
            total([m["purchase_check"] for m in months], "net_tax_inclusive")
            if all(m["purchase_check"] for m in months)
            else None
        ),
        receipts_discount=(
            total([m["collection_check"] for m in months], "discount")
            if all(m["collection_check"] for m in months)
            else None
        ),
        final_profit=None,
    )
    return summed


def analyse(batches: dict) -> dict:
    months = []
    evidence = defaultdict(list)
    for month, batch in sorted(batches.items()):
        result, _, _ = analyse_month(month, batch)
        months.append(result)
        for doc in batch.values():
            if doc["report"] in ("applications", "support", "movements", "clearing"):
                evidence[doc["report"]].extend(doc["rows"])
    # 按清欠原单回查已取得的销售月份。跨月混合收款不按金额比例分摊。
    if evidence["clearing"]:
        bills = {}
        for m, batch in batches.items():
            brands = {
                str(r["itemID"]): r["goodsBrandName"]
                for d in batch.values()
                if d["report"] == "product"
                for r in d["rows"]
            }
            for doc in batch.values():
                if doc["report"] != "sales":
                    continue
                for row in doc["rows"]:
                    key = (m, row["billNo"])
                    first = bills.setdefault(
                        key,
                        [row["billDate"], row["customerCode"], row["billTypeName"], ZERO, set()],
                    )
                    first[3] += number(row["itemTotalAmt"])
                    first[4].add(brands[str(row["itemID"])])
        for detail in months:
            m = detail["month"]
            source = {
                k[0]: v["rows"]
                for k, v in batches[m].items()
                if k[0] in ("collections", "clearing")
            }
            if source.get("clearing"):
                detail["clearing_check"] = clearing_review(
                    source["clearing"], source.get("collections", []), m, bills, set(batches)
                )
    pool = reconcile_support(evidence["applications"], evidence["support"], evidence["movements"])
    return {
        "months": months,
        "period_sum": summarize_period(months),
        **pool,
        "release": False,
        "notice": "经营核对稿。未核销厂投、未取得凭证的余额均不计入最终利润。",
    }


def bundle(directory: Path, batches: dict, *, effective: bool = False) -> None:
    """只输出核平的已记账销退，按账户加盐替换交易、商品与客户原标识。"""
    check(len(batches) == 1, "一次仅生成一个月的脱敏复核包")
    month, docs = next(iter(batches.items()))
    view, sales, products = analyse_month(month, docs)
    red = view["reversal_check"]
    check(
        red["unpaired_original"] == red["unpaired_reversal"] == 0,
        "存在跨期或未配对的红冲，先核实原单",
    )
    if effective:
        sales = effective_rows(sales)
        check(bool(sales), "冲销后无有效行，不能生成经营预检包")
        check(
            red["effective_sales"] - red["effective_returns"] == view["net_sales"]
            and total(sales, "costAmt") == view["net_cost"],
            "冲销剔除后销售或成本不一致",
        )
    scope = bytes.fromhex(next(iter(docs.values()))["scope"])

    def token(prefix: str, value: str) -> str:
        return (
            prefix
            + "-"
            + hashlib.blake2b(
                str(value).encode(), key=scope, person=prefix.encode(), digest_size=12
            ).hexdigest()
        )

    fields = [
        "order_id",
        "line_no",
        "order_date",
        "order_status",
        "store_id",
        "store_name",
        "sku_id",
        "sku_name",
        "brand",
        "unit_basis",
        "quantity",
        "amount",
        "cost_amount",
        "gross_profit",
        "data_confidence",
        "return_source",
        "source_bill_type",
        "source_red",
        "source_reversed",
        "source_gift",
        "source_item_qty",
    ]
    seq = Counter()
    with (directory / "sales.csv").open("x", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        for r in sales:
            product = products[str(r["itemID"])]
            cust = token("C", r["customerCode"])
            item = token("P", r["itemID"])
            bill = token("B", r["billNo"])
            seq[bill] += 1
            unit = r["minUnitName"]
            check(
                bool(re.fullmatch(r"[\w（）()/·.-]{1,24}", unit))
                and not unit.startswith(("-", ".")),
                "单位需要复核",
            )
            qty = number(r["minUnitqty"], cents=False)
            check(qty == qty.quantize(Decimal("0.0001")), "基础单位小数精度超限")
            writer.writerow(
                {
                    "order_id": bill,
                    "line_no": seq[bill],
                    "order_date": r["billDate"],
                    "order_status": "confirmed",
                    "store_id": cust,
                    "store_name": cust,
                    "sku_id": item,
                    "sku_name": item,
                    "brand": token("G", product["goodsBrandName"]),
                    "unit_basis": unit,
                    "quantity": qty,
                    "amount": r["itemTotalAmt"],
                    "cost_amount": r["costAmt"],
                    "gross_profit": r["grossAmt"],
                    "data_confidence": "erp_verified",
                    "return_source": "erp_sales_flow_report",
                    "source_bill_type": r["billTypeName"],
                    "source_red": r["isRed"],
                    "source_reversed": r["isRedFlush"],
                    "source_gift": r["isGifts"],
                    "source_item_qty": r["itemQty"],
                }
            )
    note = {
        "source": "shys",
        "scope": "sales_only",
        "effective_only": effective,
        "source_rows": view["sales_count"],
        "name_review_rows": view["product_check"]["name_rows"],
        "period": month,
        "rows": len(sales),
        "warnings": [
            "仅作脱敏销退复核，非客户正式账。无原销单关联、客户角色和可售仓确认。",
            "零成本、红冲归属、厂投与品牌报表的差异须另审。不得启用考核。",
            "已排除同月成对冲销行，须用空白隔离库。"
            if effective
            else "含已冲销记录，只核流水，不可按正负方向统计出库和退货。",
        ],
    }
    if note["name_review_rows"]:
        note["warnings"].append(view["product_check"]["name_notice"])
    if effective:
        # 各列均来自已核原单。试算码绑定完整摘要，含账套内脱敏的销售文件指纹。
        note.update(
            schema="shys-effective-v1",
            sales_sha256=hashlib.sha256((directory / "sales.csv").read_bytes()).hexdigest(),
            control_cents={
                "outbound": int(red["effective_sales"] * 100),
                "returned": int(red["effective_returns"] * 100),
                "net_sales": int(view["net_sales"] * 100),
                "line_cost": int(view["net_cost"] * 100),
                "line_gross": int(view["line_gross"] * 100),
            },
        )
    (directory / "summary.json").write_text(json.dumps(note, ensure_ascii=False), encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folders", nargs="+", type=Path)
    parser.add_argument("--out", required=True, type=Path)
    preview = parser.add_mutually_exclusive_group()
    preview.add_argument("--sales-preview", action="store_true", help="附加单月脱敏销退预检包")
    preview.add_argument(
        "--monthly-previews", action="store_true", help="按实际取得的月份分别生成脱敏销退预检包"
    )
    preview.add_argument(
        "--effective-previews", action="store_true", help="核平后按月排除成对冲销，仅用于空白隔离库"
    )
    args = parser.parse_args()
    batches = read_batches(args.folders)
    result = analyse(batches)
    out = make_directory(args.out)
    if args.sales_preview:
        bundle(out, batches)
    if args.monthly_previews or args.effective_previews:
        for month, data in sorted(batches.items()):
            bundle(make_directory(out / month), {month: data}, effective=args.effective_previews)
    (out / "reconciliation.json").write_text(
        json.dumps(result, ensure_ascii=False, default=str, indent=2), encoding="utf-8"
    )
    for m in result["months"]:
        if args.effective_previews:
            summary = (out / m["month"] / "summary.json").read_bytes()
            print(m["month"], "本机试算码 --trial-code", hashlib.sha256(summary).hexdigest()[:24])
        item = m["product_check"]
        if item is None:
            print(m["month"], "红冲未配对，未核定逐品销退数量。")
        elif item["name_rows"]:
            print(m["month"], "原单与报表品名不同，待复核行数", item["name_rows"])
    print(f"已核对 {len(batches)} 个月。请查阅差异，厂投及最终利润未签收。")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, TypeError, OSError, ArithmeticError) as exc:
        reason = str(exc) if type(exc) is ValueError else type(exc).__name__
        sys.exit("停止核算，未通过完整性检查 " + reason)
