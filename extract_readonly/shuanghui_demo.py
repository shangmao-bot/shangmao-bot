"""完全离线的双汇月结样例。所有标识和金额均为合成。"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

if __package__:
    from .shuanghui import TYPES, make_directory, plan, seal
    from .shuanghui_reconcile import analyse, bundle, expected, read_batches
else:
    from shuanghui import TYPES, make_directory, plan, seal
    from shuanghui_reconcile import analyse, bundle, expected, read_batches

MONTH = "2024-02"
BEGIN = "2024-02-01"
END = "2024-02-29"
BRAND = "演示品牌"
SCOPE = "f" * 64


def sample(kind: str, start: str, end: str) -> dict:
    control = {}
    rows = []
    if kind == "sales":
        cases = {
            "01": (100, 60, "否", "N", "销售出库单", 10),
            "08": (20, 12, "是", "N", "销售出库单", 2),
            "15": (-20, -12, "否", "Y", "销售出库单", -2),
            "22": (0, 3, "否", "N", "销售出库单", 1),
            "29": (-10, -6, "否", "N", "销售退货单", -1),
        }
        amount, cost, flushed, red, kind_name, qty = cases[end[-2:]]
        rows = [
            {
                "billDate": end,
                "billNo": "DEMO-" + end[-2:],
                "itemCode": "SYNTH",
                "itemID": "73",
                "itemName": "样例饮品",
                "customerCode": "DEMO-CLIENT",
                "unitName": "件",
                "minUnitName": "瓶",
                "itemQty": qty,
                "minUnitqty": qty * 6,
                "itemCovRatio": 6,
                "itemTotalAmt": amount,
                "itemGoodsAmt": amount,
                "itemTaxAmt": 0,
                "disCountAmt": 0,
                "costAmt": cost,
                "grossAmt": amount - cost,
                "billStatus": "记账",
                "isRed": red,
                "isRedFlush": flushed,
                "billTypeName": kind_name,
                "isGifts": "是" if amount == 0 else "否",
            }
        ]
        control = {
            "sumItemTotalAmt": amount,
            "sumItemGoodsAmt": amount,
            "sumItemTaxAmt": 0,
            "sumCostAmt": cost,
            "sumGrossAmt": amount - cost,
            "sumDisCountAmt": 0,
            "sumItemQty": qty,
        }
    elif kind in ("brand", "product"):
        is_product = kind == "product"
        control = {
            "itemSaleAmt": 90,
            "itemSaleCost": 57,
            "itemSaleProfitAmt": 33,
            "groupItemBrandAmt": 40,
            "disAmt": 1,
            "fullAmt": 2 if is_product else 0,
            "lossAmt": 0,
            "profitsAmt": -6 if is_product else -8,
            "groupForOtherPayAmt": 0,
        }
        rows = [{**control, "goodsBrandName": BRAND, "itemID": 73, "itemCode": "SYNTH"}]
        if is_product:
            rows[0].update(itemName="样例饮品", salQty=66, returnQty=6, itemSaleQty=60)
    elif kind == "summary":
        rows = [
            {
                "brandName": BRAND,
                "tolItemAmt": 90,
                "tolCostAmt": 57,
                "tolGrossRateAmt": 33,
                "tolItemTaxAmt": 0,
                "tolItemGoodsAmt": 90,
            }
        ]
        control = {
            "sumTolItemAmt": 90,
            "sumTolCostAmt": 57,
            "sumTolGrossRateAmt": 33,
            "sumItemAmt": 90,
            "sumTaxAmt": 0,
        }
    elif kind == "clearing":
        # 同一张收款单冲抵两张原单。表尾重复单头金额，冲抵额才逐行可加。
        for day, amount, alloc in (("01", 100, 90), ("08", 20, 10)):
            rows.append(
                {
                    "billNo": "DEMO-RECEIPT",
                    "billDate": end,
                    "customerCode": "DEMO-CLIENT",
                    "sourceBillNo": "DEMO-" + day,
                    "sourceBillDate": MONTH + "-" + day,
                    "billTypeCode": "销售出库单",
                    "billOccurAmt": amount,
                    "realClearAmt": alloc,
                    "clearAmt": amount - alloc,
                    "clearSourceType": "REC",
                    "isRed": "N",
                    "isRedFlush": "N",
                    "realRecAmt": 100,
                    "recAccountAmt": 92,
                    "discountAmt": 1,
                    "preRecAmt": 5,
                    "feeTotalAmt": 2,
                    "billStatus": "记账",
                }
            )
        control = {
            "sumRealRecAmt": 200,
            "sumRecAccountAmt": 184,
            "sumDiscountAmt": 2,
            "sumPreRecAmt": 10,
            "sumFeeTotalAmt": 4,
            "sumaRealClearAmt": 100,
            "sumClearAmt": 20,
            "sumBillOccurAmt": 120,
        }
    elif kind == "purchases":
        # 入库、被冲原单、红字冲销、退货与采购赠品。采购额与销售成本分开。
        for i, (qty, amount, tax, red, flushed) in enumerate(
            [
                (11, 110, 10, "N", "N"),
                (6, 60, 5, "N", "Y"),
                (-6, -60, -5, "Y", "N"),
                (-1, -10, -1, "N", "N"),
                (1, 0, 0, "N", "N"),
            ]
        ):
            rows.append(
                {
                    "billDate": end,
                    "billNo": f"SYNTH-BUY-{i}",
                    "billType": "采购退货单" if i == 3 else "采购入库单",
                    "itemCode": "SYNTH",
                    "itemID": None,
                    "unitName": "件",
                    "basicUnitName": "瓶",
                    "itemQty": qty,
                    "basicUnitQty": qty * 6,
                    "itemTotalAmt": amount,
                    "itemTaxAmt": tax,
                    "itemGoodsAmt": amount - tax,
                    "isRed": red,
                    "isRedFlush": flushed,
                    "isGifts": "Y" if amount == 0 else "N",
                }
            )
        control = {
            "itemQtyTotal": 11,
            "BasicUnitQtyTotal": 66,
            "itemTotalAmtTotal": 100,
            "itemTaxAmtTotal": 9,
            "itemGoodsAmtTotal": 91,
        }
    elif kind == "collections":
        control = {
            "RealRecAmt": 100,
            "RecAccountAmt": 92,
            "DiscountAmt": 1,
            "PreRecAmt": 5,
            "FeeTotalAmt": 2,
        }
        fields = {k[0].lower() + k[1:]: v for k, v in control.items()}
        rows = [{"customerCode": "DEMO-CLIENT", **fields}]
    elif kind == "fees":
        rows = [
            {
                "feeItemsCodeName": "演示运费",
                "feeAmt": 40,
                "dayFee": [
                    {"billDate": BEGIN, "feeDayAmt": 24},
                    {"billDate": END, "feeDayAmt": 16},
                ],
            }
        ]
        control = {"feeTotal": 40}
    elif kind == "stock":
        rows = [
            {"billDate": END, "billTypeName": "盘盈", "itemCostAmt": 2, "itemQty": 1, "itemAmt": 3}
        ]
        control = {"ItemCostAmt": 2, "ItemQty": 1, "ItemAmt": 3}
    elif kind in ("applications", "support"):
        for idx in (1, 2):
            common = {"applyBillNo": f"SYNTH-{idx}", "exeStartDate": start, "exeEndDate": end}
            if kind == "applications":
                rows.append(
                    {
                        **common,
                        "applyStatusName": "已归档",
                        "zbCheckStatus": "Y" if idx == 1 else "N",
                        "isUpLoadErp": "Y" if idx == 1 else "N",
                        "isClose": "否",
                        "account": "primary",
                        "sourceLabelName": "演示活动",
                        "applySupportAmt": 18 if idx == 1 else 4,
                        "checkNoExeAmt": 0,
                        "checkTotalAmt": 3 if idx == 1 else 0,
                        "applySupportLastAmt": 15 if idx == 1 else 0,
                        "upLoadDateTime": END + " 09:00:00" if idx == 1 else None,
                    }
                )
            else:
                for line in (1, 2):
                    rows.append(
                        {
                            **common,
                            "rowNo": line,
                            "billId": idx,
                            "storeCode": "DEMO",
                            "supportAmt": 9 if idx == 1 else 2,
                            "payAmt": 7.5 if idx == 1 else 3,
                        }
                    )
        control = {"detailRowsOnly": len(rows)}
    elif kind in ("pool", "movements"):
        values = {"periodStartAmt": 5, "periodInAmt": 15, "periodOutAmt": 7, "periodEndAmt": 13}
        if kind == "pool":
            rows = [
                {**values, "periodNumber": "202402", "account": "primary", "accountType": "REGION"}
            ]
            control = {"detailRowsOnly": 1}
        else:
            rows = [
                {"category": "期初余额", "endAmt": 5, "inAmt": 0, "outAmt": 0},
                {
                    "date": END,
                    "billno": "SYNTH-1",
                    "category": "C-陈列",
                    "inAmt": 15,
                    "outAmt": 0,
                    "endAmt": 20,
                },
                {
                    "date": END,
                    "billno": "DEMO-OFF",
                    "category": "",
                    "inAmt": 0,
                    "outAmt": 7,
                    "endAmt": 13,
                },
            ]
            control = values
    else:
        raise ValueError("未知报表")
    return {
        "schema": "shys-projection-v1",
        "scope": SCOPE,
        "sample": True,
        "report": kind,
        "start": start,
        "end": end,
        "pages": 1,
        "pageSize": 20,
        "requests": 1,
        "filters": expected(kind, start, end),
        "control": control,
        "total": len(rows),
        "rows": rows,
    }


def create(directory: Path) -> None:
    jobs = plan([MONTH], list(TYPES))
    for job in jobs:
        target = directory / ("_".join(job) + ".json")
        with target.open("x", encoding="utf-8") as f:
            json.dump(sample(*job), f, ensure_ascii=False)
    seal(directory, jobs)


def smoke(root: Path) -> None:
    folder = make_directory(root / "input")
    create(folder)
    batches = read_batches([folder])
    data = analyse(batches)
    detail = data["months"][0]
    claims = data["claims"]
    checks = [
        detail["net_sales"] == 90,
        detail["line_gross"] == 33,
        detail["brand_reported"] == -8,
        detail["item_reported"] == -6,
        detail["pool_balance"] == 13,
        detail["gifts"] == 1,
        detail["collection_check"]["discount_less_brand"] == 0,
        detail["collection_check"]["recorded_received"] == 92,
        detail["collection_check"]["bank_receipt"] is None,
        detail["purchase_check"]["net_tax_inclusive"] == 100,
        detail["purchase_check"]["net_goods"] == 91,
        detail["clearing_check"]["receipt_bills"] == 1,
        detail["clearing_check"]["discount_once"] == 1,
        detail["clearing_check"]["duplicate_discount_avoided"] == 1,
        detail["clearing_check"]["customer_discounts_matched"] is True,
        detail["clearing_check"]["sales_matched"] == 2,
        detail["purchase_check"]["gift_rows_including_red"] == 1,
        detail["purchase_check"]["unpaired_original"] == 0,
        detail["purchase_check"]["reversal_net_with_originals"] == 0,
        detail["reversal_check"]["original_rows"] == detail["reversal_check"]["reversal_rows"] == 1,
        detail["reversal_check"]["net_cost"] == 0,
        claims[0]["matching"] == "by_number",
        claims[0]["booked"] == 15,
        claims[1]["state"] == "pending",
        claims[1]["repeat_risk"],
        claims[1]["bank_receipt"] is None,
        detail["final_profit"] is None,
        all(x == 0 for x in detail["differences"].values()),
    ]
    if not all(checks):
        raise ValueError("合成样本核对失败")
    out = make_directory(root / "preview")
    bundle(out, batches)
    result = {
        "synthetic": True,
        "checks": len(checks),
        "net_sales": 90,
        "line_gross": 33,
        "brand_profit": -8,
        "product_profit": -6,
        "pool_end": 13,
        "posted": 15,
        "purchases": 100,
        "receipt_discount_once": 1,
        "pending": 4,
        "bank_receipt": None,
        "release": False,
    }
    with (root / "result.json").open("x", encoding="utf-8") as stream:
        json.dump(result, stream, indent=2)
    print(json.dumps(result))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    smoke(make_directory(parser.parse_args().out))
