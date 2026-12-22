"""独立的去公司化全功能可视化演示租户（啄客AI v1.0）。

特点：
1. 100% 合成通用快消数据，不含任何真实公司名、品牌名、城市名或个人隐私；
2. 覆盖近 4 个完整自然月（2026-06-01 ~ 2026-09-30），贯通 L1 销库店 + L2 仓配采 + L3 业财返利；
3. 内置 5 类典型经营异常（大客户断单、临期清库、过期死货、单品倒挂、异常高退货），
   一键点亮全部 11 个驾驶舱视角、经营预警雷达、V2 毛利瀑布与移动端；
4. 固定随机种子 + 固定批次哈希，重复运行幂等复用同一批次，保留 DEMO-001 兼容历史契约测试。
"""

from __future__ import annotations

import random
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.finance.fee_ledger import upsert_fee_entry
from shangmao.ingest.standard_package import StandardPackage
from shangmao.ingest.tabular_importer import import_package

DEMO_TENANT = "smb-synthetic-demo"
DEMO_IDENTITY = (DEMO_TENANT, "demo-viewer", "boss")
DEMO_BATCH_HASH = "demo-showcase-v1.0.3"
DEMO_AS_OF = date(2026, 9, 30)

# 6 名虚构业务员 × 6 条配送线路（零真实人名/地名）
_REPS: tuple[tuple[str, str, str], ...] = (
    ("林青（城东一线）", "城东一线", "城东片区"),
    ("周远（城东二线）", "城东二线", "城东片区"),
    ("徐宁（城南三线）", "城南三线", "城南片区"),
    ("苏航（城南四线）", "城南四线", "城南片区"),
    ("何川（城西五线）", "城西五线", "城西片区"),
    ("高明（城北六线）", "城北六线", "城北片区"),
)

# 36 家去公司化通用门店（涵盖终端便利店、商超、连锁总部、二批）
_STORE_SPECS: tuple[tuple[str, str, str, int, bool], ...] = (
    # (code, name, role, rep_idx, is_vip_churn)
    ("S001", "城东·青禾便利店", "terminal", 0, False),
    ("S002", "城东·悦邻旗舰超市", "terminal", 0, True),  # VIP 断单预警
    ("S003", "城东·晨星生活超市", "terminal", 0, False),
    ("S004", "城东·百汇社区店", "terminal", 0, False),
    ("S005", "城东·松林平价超市", "terminal", 0, False),
    ("S006", "城东·好日子便利店", "terminal", 0, False),
    ("S007", "城东·优鲜量贩超市", "chain_hq", 1, False),
    ("S008", "城东·锦园生鲜百货", "terminal", 1, False),
    ("S009", "城东·晴空小卖部", "terminal", 1, False),
    ("S010", "城东·恒泰副食商行", "sub_distributor", 1, False),
    ("S011", "城东·乐民便利超市", "terminal", 1, False),
    ("S012", "城东·新雅社区便利", "terminal", 1, False),
    ("S013", "城南·盛华连锁超市", "chain_hq", 2, True),  # VIP 断单预警
    ("S014", "城南·悦购生鲜超市", "terminal", 2, False),
    ("S015", "城南·绿洲生活广场", "terminal", 2, False),
    ("S016", "城南·聚福平价卖场", "terminal", 2, False),
    ("S017", "城南·春风烟酒便利", "terminal", 2, False),
    ("S018", "城南·瑞康社区超市", "terminal", 2, False),
    ("S019", "城南·优选连锁总仓", "chain_hq", 3, False),
    ("S020", "城南·云帆副食批发", "sub_distributor", 3, False),
    ("S021", "城南·明朗便利店", "terminal", 3, False),
    ("S022", "城南·丰年日杂超市", "terminal", 3, False),
    ("S023", "城南·星悦社区生鲜", "terminal", 3, False),
    ("S024", "城南·欣荣便利店", "terminal", 3, False),
    ("S025", "城西·丰泽量贩超市", "terminal", 4, True),  # VIP 断单预警
    ("S026", "城西·合众二批商行", "sub_distributor", 4, False),
    ("S027", "城西·晨光百货超市", "terminal", 4, False),
    ("S028", "城西·安居便利超市", "terminal", 4, False),
    ("S029", "城西·四季生鲜商店", "terminal", 4, False),
    ("S030", "城西·远景副食店", "terminal", 4, False),
    ("S031", "城北·万家汇综合商超", "chain_hq", 5, True),  # VIP 断单预警
    ("S032", "城北·星河量贩零食", "terminal", 5, False),
    ("S033", "城北·北辰社区超市", "terminal", 5, False),
    ("S034", "城北·畅购平价超市", "terminal", 5, False),
    ("S035", "城北·启明便利店", "terminal", 5, False),
    ("S036", "城北·润泽副食批发", "sub_distributor", 5, False),
)

# 24 个去品牌通用快消品：
# (sku, name, category, trade_unit, base_unit, cost_yuan, price_yuan, pack_factor)
_SKU_SPECS: tuple[tuple[str, str, str, str, str, str, str, int], ...] = (
    # 饮品（7）
    ("000123", "清润绿茶 500ml×15", "饮品", "箱", "箱", "32.00", "42.00", 1),
    ("DM-BEV-02", "无糖乌龙茶 500ml×15", "饮品", "箱", "箱", "36.00", "48.00", 1),
    ("DM-BEV-03", "冰爽苏打水 330ml×24", "饮品", "箱", "箱", "28.00", "38.00", 1),
    ("DM-BEV-04", "鲜榨橙汁 1L×12", "饮品", "箱", "箱", "54.00", "72.00", 1),
    ("DM-BEV-05", "低糖气泡水 330ml×24", "饮品", "箱", "箱", "34.00", "44.00", 1),  # 9月局部倒挂
    ("DM-BEV-06", "冷萃拿铁咖啡 260ml×12", "饮品", "箱", "箱", "46.00", "64.00", 1),
    ("DM-BEV-07", "电解质运动饮 550ml×15", "饮品", "箱", "箱", "38.00", "51.00", 1),
    # 休闲食品（6）
    ("DM-SNK-01", "原味脆薯片 75g×20", "休闲食品", "箱", "箱", "58.00", "76.00", 1),
    ("DM-SNK-02", "海盐坚果礼盒 500g×10", "休闲食品", "箱", "箱", "168.00", "228.00", 1),
    ("DM-SNK-03", "香烤牛肉干 120g×15", "休闲食品", "箱", "箱", "142.00", "188.00", 1),
    ("DM-SNK-04", "手工蛋卷 180g×16", "休闲食品", "箱", "箱", "74.00", "98.00", 1),
    ("DM-SNK-05", "酥脆小麻花 200g×20", "休闲食品", "箱", "箱", "62.00", "82.00", 1),
    ("DM-SNK-06", "混合果干 150g×20", "休闲食品", "箱", "箱", "88.00", "118.00", 1),
    # 乳品（4）
    ("DM-DRY-01", "纯牛奶礼箱 250ml×16", "乳品", "箱", "箱", "44.00", "56.00", 1),
    ("DM-DRY-02", "低温发酵酸奶 200g×12", "乳品", "箱", "箱", "49.00", "65.00", 1),  # 9月高退货预警
    ("DM-DRY-03", "燕麦植物奶 1L×10", "乳品", "箱", "箱", "66.00", "89.00", 1),
    ("DM-DRY-04", "高钙奶酪棒 180g×20", "乳品", "箱", "箱", "92.00", "124.00", 1),
    # 粮油调味（4）
    ("DM-OIL-01", "古法酿造酱油 500ml×12", "粮油调味", "箱", "箱", "64.00", "84.00", 1),
    ("DM-OIL-02", "压榨花生油 5L×4", "粮油调味", "箱", "箱", "288.00", "326.00", 1),  # 9月局部倒挂
    ("DM-OIL-03", "鲜香蚝油 700g×12", "粮油调味", "箱", "箱", "58.00", "78.00", 1),
    ("DM-OIL-04", "香辣拌饭酱 260g×20", "粮油调味", "箱", "箱", "72.00", "96.00", 1),
    # 日化家清（3）
    ("DM-HHC-01", "抑菌洗衣液 2kg×6", "日化家清", "箱", "箱", "76.00", "102.00", 1),
    ("DM-HHC-02", "本色抽纸 24包/箱", "日化家清", "箱", "箱", "39.00", "52.00", 1),
    ("DM-HHC-03", "柠檬洗洁精 1kg×12", "日化家清", "箱", "箱", "48.00", "66.00", 1),
)


def build_demo_package() -> StandardPackage:
    """构建 100% 确定性、去公司名的全功能演示 StandardPackage。"""
    rng = random.Random(20260930)
    start_day = date(2026, 6, 1)
    end_day = DEMO_AS_OF
    total_days = (end_day - start_day).days + 1  # 122 天

    customers: list[dict[str, Any]] = []
    assignments: list[dict[str, Any]] = []
    for code, name, role, rep_idx, _ in _STORE_SPECS:
        rep_id, _route, _region = _REPS[rep_idx]
        customers.append(
            {
                "external_code": code,
                "name": name,
                "customer_role": role,
                "has_cooler": role in {"terminal", "chain_hq"},
                "has_freezer": role == "chain_hq",
                "payment_term_days": 30 if role in {"chain_hq", "sub_distributor"} else 15,
            }
        )
        assignments.append(
            {
                "customer_name": name,
                "rep_user_id": rep_id,
                "valid_from": "2026-01-01",
                "assignment_source": "erp_master",
            }
        )

    products: list[dict[str, Any]] = [
        {
            "sku": sku,
            "name": name,
            "base_category": cat,
            "unit_cost": cost,
            "attr_tags": [cat],
        }
        for sku, name, cat, _tu, _bu, cost, _price, _pf in _SKU_SPECS
    ]

    warehouses: list[dict[str, Any]] = [
        {"name": "一号总仓", "warehouse_type": "main", "is_sellable": True},
        {"name": "二号冷链分仓", "warehouse_type": "main", "is_sellable": True},
    ]

    sales_orders: list[dict[str, Any]] = []
    sales_order_lines: list[dict[str, Any]] = []
    deliveries: list[dict[str, Any]] = []
    delivery_lines: list[dict[str, Any]] = []
    returns: list[dict[str, Any]] = []
    return_lines: list[dict[str, Any]] = []
    payments: list[dict[str, Any]] = []
    payment_allocations: list[dict[str, Any]] = []

    # 1) 保留 DEMO-001 兼容既有安全与详情页契约测试，同时补齐 9 月发货单保证仓配履约 100% 闭环
    sales_orders.append(
        {
            "doc_no": "DEMO-001",
            "business_date": "2026-09-28",
            "customer_name": "城东·青禾便利店",
            "route_name": "城东一线",
        }
    )
    sales_order_lines.append(
        {
            "doc_no": "DEMO-001",
            "line_no": "1",
            "sku": "000123",
            "trade_unit": "箱",
            "base_unit": "箱",
            "trade_qty": "6",
            "base_qty": "6",
            "ordered_base_qty": "6",
            "trade_unit_price": "42.00",
            "unit_cost": "32.00",
        }
    )
    sales_order_lines.append(
        {
            "doc_no": "DEMO-001",
            "line_no": "2",
            "sku": "DM-SNK-01",
            "trade_unit": "箱",
            "base_unit": "箱",
            "trade_qty": "4",
            "base_qty": "4",
            "ordered_base_qty": "4",
            "trade_unit_price": "76.00",
            "unit_cost": "58.00",
        }
    )
    deliveries.append(
        {
            "doc_no": "DL-DEMO-001",
            "business_date": "2026-09-28",
            "warehouse_name": "一号总仓",
            "sales_order_doc": "DEMO-001",
        }
    )
    delivery_lines.extend(
        [
            {
                "doc_no": "DL-DEMO-001",
                "line_no": "1",
                "sku": "000123",
                "base_qty": "6",
                "signed_base_qty": "6",
                "order_doc_no": "DEMO-001",
                "order_line_no": "1",
            },
            {
                "doc_no": "DL-DEMO-001",
                "line_no": "2",
                "sku": "DM-SNK-01",
                "base_qty": "4",
                "signed_base_qty": "4",
                "order_doc_no": "DEMO-001",
                "order_line_no": "2",
            },
        ]
    )

    # 2) 生成 2026-06-01 ~ 2026-09-30 共约 210 张真实感快消销售单
    order_seq = 1001
    delivery_seq = 2001
    return_seq = 3001
    payment_seq = 4001

    sep_orders_for_pay: list[tuple[str, str, str, Decimal]] = []

    # 2a) 4 家 VIP 门店 6~8 月高频复购（每 7 天一单），9 月起断单 -> 触发大客户失联雷达
    vip_stores = [s for s in _STORE_SPECS if s[4]]
    for store_idx, (_code, store_name, _role, rep_idx, _) in enumerate(vip_stores):
        route_name = _REPS[rep_idx][1]
        cur = start_day + timedelta(days=store_idx)
        while cur <= date(2026, 8, 28):
            doc_no = f"SO-{cur.strftime('%Y%m%d')}-{order_seq}"
            order_seq += 1
            sales_orders.append(
                {
                    "doc_no": doc_no,
                    "business_date": cur.isoformat(),
                    "customer_name": store_name,
                    "route_name": route_name,
                }
            )
            chosen_skus = rng.sample(_SKU_SPECS[:18], 3)
            for lidx, spec in enumerate(chosen_skus, 1):
                sku, _nm, _cat, tu, bu, cost_s, price_s, _pf = spec
                qty = rng.randint(14, 28)
                sales_order_lines.append(
                    {
                        "doc_no": doc_no,
                        "line_no": str(lidx),
                        "sku": sku,
                        "trade_unit": tu,
                        "base_unit": bu,
                        "trade_qty": str(qty),
                        "base_qty": str(qty),
                        "trade_unit_price": price_s,
                        "unit_cost": cost_s,
                    }
                )
            cur += timedelta(days=7)

    # 2b) 其余 32 家常规活跃门店 4 个月铺货复购（含 2 家 9 月新开店、2 家沉默店与片区掉单）
    new_sep_codes = {"S006", "S012"}
    silent_sep_codes = {"S028", "S030"}
    active_stores = [s for s in _STORE_SPECS if not s[4]]
    for day_offset in range(0, total_days, 1):
        bdate = start_day + timedelta(days=day_offset)
        # 6~8月排除 9 月新开店，9 月排除 2 家沉默机会店，确保生命周期与机会店列表饱满真实
        if bdate.month == 9:
            pool = [
                s
                for s in active_stores
                if s[0] not in silent_sep_codes and (s[3] != 4 or day_offset % 3 == 0)
            ]
            n_orders = rng.choice([4, 5])
        else:
            pool = [s for s in active_stores if s[0] not in new_sep_codes]
            n_orders = rng.choice([2, 3])
        picked_stores = rng.sample(pool, min(n_orders, len(pool)))
        # 保障 9 月末残周（W40: 9/28~9/30）6 条线路均保持活跃开单，城西五线仍明显低于 8 月基线
        if bdate == date(2026, 9, 28):
            must_routes = {0, 1, 2, 3, 5}
            have_routes = {s[3] for s in picked_stores}
            for r_need in sorted(must_routes - have_routes):
                cand = [s for s in active_stores if s[3] == r_need and s[0] not in silent_sep_codes]
                if cand:
                    picked_stores.append(cand[0])
        elif bdate == date(2026, 9, 29):
            if not any(s[3] == 4 for s in picked_stores):
                west_cand = [s for s in active_stores if s[3] == 4 and s[0] not in silent_sep_codes]
                if west_cand:
                    picked_stores.append(west_cand[0])
            for new_c in sorted(new_sep_codes):
                if not any(s[0] == new_c for s in picked_stores):
                    nc = [s for s in active_stores if s[0] == new_c]
                    if nc:
                        picked_stores.append(nc[0])
        for _code, store_name, role, rep_idx, _ in picked_stores:
            route_name = _REPS[rep_idx][1]
            doc_no = f"SO-{bdate.strftime('%Y%m%d')}-{order_seq}"
            order_seq += 1
            sales_orders.append(
                {
                    "doc_no": doc_no,
                    "business_date": bdate.isoformat(),
                    "customer_name": store_name,
                    "route_name": route_name,
                }
            )
            line_cnt = rng.choice([3, 4]) if bdate.month == 9 else rng.choice([2, 3])
            chosen_skus = rng.sample(_SKU_SPECS, line_cnt)
            order_total = Decimal("0.00")
            deliv_no = f"DL-{bdate.strftime('%Y%m%d')}-{delivery_seq}"
            make_delivery = bdate.month == 9
            if make_delivery:
                delivery_seq += 1
                wh_name = "二号冷链分仓" if any(s[2] == "乳品" for s in chosen_skus) else "一号总仓"
                lead_roll = rng.random()
                if lead_roll < 0.68:
                    lead_d = 0
                elif lead_roll < 0.90:
                    lead_d = 1
                elif lead_roll < 0.97:
                    lead_d = 2
                else:
                    lead_d = 3
                ship_date = min(DEMO_AS_OF, bdate + timedelta(days=lead_d))
                deliveries.append(
                    {
                        "doc_no": deliv_no,
                        "business_date": ship_date.isoformat(),
                        "warehouse_name": wh_name,
                        "sales_order_doc": doc_no,
                    }
                )
            for lidx, spec in enumerate(chosen_skus, 1):
                sku, _nm, _cat, tu, bu, cost_s, price_s, _pf = spec
                base_mult = 2 if role in {"chain_hq", "sub_distributor"} else 1
                qty = rng.randint(4, 14) * base_mult
                if bdate.month == 9 and rep_idx == 4:
                    qty = max(2, qty // 2)
                price_d = Decimal(price_s)
                cost_d = Decimal(cost_s)
                # 9月人为制造两款爆品在部分订单“促销击穿进价”倒挂，供预警雷达与 V2 倒挂体检抓取
                if bdate.month == 9 and sku == "DM-BEV-05" and rng.random() < 0.7:
                    price_d = Decimal("30.50")  # 低于成本 34.00
                elif bdate.month == 9 and sku == "DM-OIL-02" and rng.random() < 0.65:
                    price_d = Decimal("274.00")  # 低于成本 288.00
                elif bdate.month == 9 and rng.random() < 0.2:
                    price_d = (price_d * Decimal("0.96")).quantize(Decimal("0.01"))
                sales_order_lines.append(
                    {
                        "doc_no": doc_no,
                        "line_no": str(lidx),
                        "sku": sku,
                        "trade_unit": tu,
                        "base_unit": bu,
                        "trade_qty": str(qty),
                        "base_qty": str(qty),
                        "ordered_base_qty": str(qty),
                        "trade_unit_price": f"{price_d:.2f}",
                        "unit_cost": f"{cost_d:.2f}",
                    }
                )
                order_total += price_d * qty
                if make_delivery:
                    signed = qty if rng.random() < 0.88 else max(1, qty - 1)
                    delivery_lines.append(
                        {
                            "doc_no": deliv_no,
                            "line_no": str(lidx),
                            "sku": sku,
                            "base_qty": str(qty),
                            "signed_base_qty": str(signed),
                            "order_doc_no": doc_no,
                            "order_line_no": str(lidx),
                        }
                    )
            if bdate.month == 9:
                sep_orders_for_pay.append((doc_no, bdate.isoformat(), store_name, order_total))

    # 3) 生成正常少量销退 + 9 月「低温发酵酸奶 DM-DRY-02」与 2 家门店的异常高退货预警
    # 先确保 2 家门店 9 月有明确的 DM-DRY-02 销售与高退货
    spike_targets = [
        ("城南·悦购生鲜超市", "城南三线", "2026-09-10", "2026-09-14", 24, 14),
        ("城西·晨光百货超市", "城西五线", "2026-09-16", "2026-09-20", 20, 12),
        ("城东·锦园生鲜百货", "城东二线", "2026-09-22", "2026-09-25", 18, 9),
    ]
    for s_name, r_name, s_date, r_date, s_qty, r_qty in spike_targets:
        so_no = f"SO-DRY-{order_seq}"
        order_seq += 1
        sales_orders.append(
            {
                "doc_no": so_no,
                "business_date": s_date,
                "customer_name": s_name,
                "route_name": r_name,
            }
        )
        sales_order_lines.append(
            {
                "doc_no": so_no,
                "line_no": "1",
                "sku": "DM-DRY-02",
                "trade_unit": "箱",
                "base_unit": "箱",
                "trade_qty": str(s_qty),
                "base_qty": str(s_qty),
                "ordered_base_qty": str(s_qty),
                "trade_unit_price": "65.00",
                "unit_cost": "49.00",
            }
        )
        dl_dry = f"DL-DRY-{delivery_seq}"
        delivery_seq += 1
        deliveries.append(
            {
                "doc_no": dl_dry,
                "business_date": s_date,
                "warehouse_name": "二号冷链分仓",
                "sales_order_doc": so_no,
            }
        )
        delivery_lines.append(
            {
                "doc_no": dl_dry,
                "line_no": "1",
                "sku": "DM-DRY-02",
                "base_qty": str(s_qty),
                "signed_base_qty": str(s_qty),
                "order_doc_no": so_no,
                "order_line_no": "1",
            }
        )
        rt_no = f"RT-{r_date.replace('-', '')}-{return_seq}"
        return_seq += 1
        returns.append(
            {
                "doc_no": rt_no,
                "business_date": r_date,
                "customer_name": s_name,
            }
        )
        return_lines.append(
            {
                "doc_no": rt_no,
                "line_no": "1",
                "sku": "DM-DRY-02",
                "trade_unit": "箱",
                "base_unit": "箱",
                "trade_qty": str(r_qty),
                "base_qty": str(r_qty),
                "received_base_qty": str(r_qty),
                "trade_unit_price": "65.00",
                "unit_cost": "49.00",
                "order_doc_no": so_no,
                "order_line_no": "1",
            }
        )

    # 常规零星退货（6~9月共 10 笔，保持整体正常退货基线约 1.5%~2.5%）
    routine_return_dates = [
        ("2026-06-18", "城东·百汇社区店", "000123", "42.00", "32.00", 2),
        ("2026-07-09", "城南·绿洲生活广场", "DM-SNK-01", "76.00", "58.00", 2),
        ("2026-07-24", "城西·安居便利超市", "DM-BEV-03", "38.00", "28.00", 3),
        ("2026-08-11", "城北·星河量贩零食", "DM-SNK-04", "98.00", "74.00", 2),
        ("2026-08-26", "城东·松林平价超市", "DM-HHC-02", "52.00", "39.00", 2),
        ("2026-09-08", "城南·聚福平价卖场", "DM-BEV-02", "48.00", "36.00", 2),
        ("2026-09-19", "城北·畅购平价超市", "DM-SNK-05", "82.00", "62.00", 2),
        ("2026-09-26", "城东·乐民便利超市", "DM-OIL-03", "78.00", "58.00", 1),
    ]
    # 仅为合成账中可唯一匹配的同店、同品、同价退货补原单引用。
    demo_orders = {o["doc_no"]: o for o in sales_orders}
    for r_date, c_name, sku, price_s, cost_s, r_qty in routine_return_dates:
        matches = [
            line for line in sales_order_lines
            if line["sku"] == sku and line["trade_unit_price"] == price_s
            and demo_orders[line["doc_no"]]["customer_name"] == c_name
            and demo_orders[line["doc_no"]]["business_date"] <= r_date
            and int(line["base_qty"]) >= r_qty
        ]
        rt_no = f"RT-{r_date.replace('-', '')}-{return_seq}"
        return_seq += 1
        returns.append({"doc_no": rt_no, "business_date": r_date, "customer_name": c_name})
        return_lines.append(
            {
                "doc_no": rt_no,
                "line_no": "1",
                "sku": sku,
                "trade_unit": "箱",
                "base_unit": "箱",
                "trade_qty": str(r_qty),
                "base_qty": str(r_qty),
                "received_base_qty": str(r_qty),
                "trade_unit_price": price_s,
                "unit_cost": cost_s,
            }
        )
        if len(matches) == 1:
            return_lines[-1]["order_doc_no"] = matches[0]["doc_no"]
            return_lines[-1]["order_line_no"] = matches[0]["line_no"]

    # 4) 仓库库存快照（覆盖 24 品：正常周转 + 4 临期 + 3 滞销；过期死货单独隔离）
    inventory_snapshots: list[dict[str, Any]] = []
    near_expiry_days: dict[str, int] = {
        "DM-DRY-02": 14,  # 14 天到期 + 高库存 -> 紧急临期
        "DM-BEV-06": 26,  # 26 天到期 -> 高风险临期
        "DM-SNK-02": 42,  # 42 天到期 -> 临期促销
        "DM-DRY-04": 55,  # 55 天到期 -> 临期关注
    }
    overstock_skus = {"DM-SNK-02", "DM-OIL-04", "DM-HHC-01"}

    for sku, _nm, cat, _tu, _bu, _cost, _price, _pf in _SKU_SPECS:
        wh = "二号冷链分仓" if cat == "乳品" else "一号总仓"
        if sku in near_expiry_days:
            exp_d = (DEMO_AS_OF + timedelta(days=near_expiry_days[sku])).isoformat()
            on_hand = 260
            alloc = 12
        elif sku in overstock_skus:
            exp_d = (DEMO_AS_OF + timedelta(days=190)).isoformat()
            on_hand = 420
            alloc = 15
        else:
            exp_d = (DEMO_AS_OF + timedelta(days=rng.randint(150, 300))).isoformat()
            on_hand = rng.randint(55, 165)
            alloc = rng.randint(0, 14)
        unit_cost_dec = Decimal(_cost)
        book_val_dec = (unit_cost_dec * Decimal(on_hand)).quantize(Decimal("0.01"))
        inventory_snapshots.append(
            {
                "snapshot_date": DEMO_AS_OF.isoformat(),
                "snapshot_scope": "full",
                "warehouse_name": wh,
                "sku": sku,
                "on_hand": str(on_hand),
                "allocated": str(alloc),
                "available": str(max(0, on_hand - alloc)),
                "expiry_date": exp_d,
                "unit_cost": f"{unit_cost_dec:.2f}",
                "book_value": f"{book_val_dec:.2f}",
                "cost_source": "snapshot_total",
            }
        )

    # 已过期未核销的账面死货批次（单独剥离，不污染正常可售库存，同时点亮预警雷达与采购页死货清单）
    extra_raw_docs: list[tuple[str, dict[str, Any]]] = [
        (
            "lakala_expired_inventory_lot",
            {
                "warehouse_name": "一号总仓",
                "sku": "DM-SNK-06",
                "sku_name": "混合果干 150g×20",
                "product_name": "混合果干 150g×20",
                "category": "休闲食品",
                "batch_no": "LOT-20251102",
                "production_date": "2025-11-02",
                "expired_qty": "42",
                "expired_value_yuan": "3696.00",
                "expiry_date": "2026-09-02",
                "days_expired": 28,
            },
        ),
        (
            "lakala_expired_inventory_lot",
            {
                "warehouse_name": "一号总仓",
                "sku": "DM-BEV-04",
                "sku_name": "鲜榨橙汁 1L×12",
                "product_name": "鲜榨橙汁 1L×12",
                "category": "饮品",
                "batch_no": "LOT-20260315",
                "production_date": "2026-03-15",
                "expired_qty": "56",
                "expired_value_yuan": "3024.00",
                "expiry_date": "2026-09-15",
                "days_expired": 15,
            },
        ),
        (
            "lakala_expired_inventory_lot",
            {
                "warehouse_name": "二号冷链分仓",
                "sku": "DM-DRY-03",
                "sku_name": "燕麦植物奶 1L×10",
                "product_name": "燕麦植物奶 1L×10",
                "category": "乳品",
                "batch_no": "LOT-20260618",
                "production_date": "2026-06-18",
                "expired_qty": "24",
                "expired_value_yuan": "1584.00",
                "expiry_date": "2026-09-18",
                "days_expired": 12,
            },
        ),
    ]

    # 5) 采购订单（3 家虚构上游厂家，共 10 笔采购单，点亮采购与库存健康页）
    suppliers = ("清泉饮品制造厂", "星禾休闲食品厂", "优品日化粮油厂")
    purchase_orders: list[dict[str, Any]] = []
    purchase_order_lines: list[dict[str, Any]] = []
    for pidx in range(10):
        pdate = date(2026, 9, 2) + timedelta(days=pidx * 3)
        po_no = f"PO-202609-{pidx + 1:03d}"
        sup = suppliers[pidx % len(suppliers)]
        purchase_orders.append(
            {
                "doc_no": po_no,
                "business_date": pdate.isoformat(),
                "supplier_name": sup,
                "po_status": "confirmed" if pidx < 9 else "pending",
            }
        )
        po_skus = _SKU_SPECS[(pidx * 2) % len(_SKU_SPECS) : (pidx * 2) % len(_SKU_SPECS) + 3]
        if not po_skus:
            po_skus = _SKU_SPECS[:3]
        for lidx, spec in enumerate(po_skus, 1):
            sku, _nm, _cat, tu, bu, cost_s, _price, _pf = spec
            pqty = rng.randint(60, 140)
            purchase_order_lines.append(
                {
                    "doc_no": po_no,
                    "line_no": str(lidx),
                    "sku": sku,
                    "trade_unit": tu,
                    "base_unit": bu,
                    "trade_qty": str(pqty),
                    "base_qty": str(pqty),
                    "trade_unit_price": cost_s,
                    "unit_cost": cost_s,
                }
            )

    # 6) 应收快照（含原生四档账龄与合同逾期）+ 应付到期快照 + 回款核销
    ar_snapshots: list[dict[str, Any]] = []
    ar_targets: list[tuple[str, ...]] = [
        # (客户名, 净余额, 0-30, 31-60, 61-90, 91+, 预收, 逾1-30, 逾31-60, 逾61+)
        (
            "城南·优选连锁总仓", "48600.00", "22000.00", "14600.00",
            "8000.00", "4000.00", "0.00", "8000.00", "4000.00", "0.00",
        ),
        (
            "城东·优鲜量贩超市", "36200.00", "18200.00", "9000.00",
            "5500.00", "3500.00", "0.00", "5500.00", "3500.00", "0.00",
        ),
        (
            "城西·合众二批商行", "29400.00", "10400.00", "7000.00",
            "6000.00", "6000.00", "0.00", "7000.00", "6000.00", "6000.00",
        ),
        (
            "城南·盛华连锁超市", "26800.00", "16800.00", "7000.00",
            "3000.00", "0.00", "0.00", "3000.00", "0.00", "0.00",
        ),
        (
            "城北·万家汇综合商超", "21500.00", "13500.00", "5000.00",
            "3000.00", "0.00", "0.00", "0.00", "0.00", "0.00",
        ),
        (
            "城东·恒泰副食商行", "18900.00", "8900.00", "4500.00",
            "3000.00", "2500.00", "0.00", "4500.00", "3000.00", "2500.00",
        ),
        (
            "城南·云帆副食批发", "16400.00", "11400.00", "5000.00",
            "0.00", "0.00", "0.00", "0.00", "0.00", "0.00",
        ),
        (
            "城北·润泽副食批发", "12800.00", "9800.00", "4000.00",
            "0.00", "0.00", "1000.00", "0.00", "0.00", "0.00",
        ),
        (
            "城东·悦邻旗舰超市", "11200.00", "11200.00", "0.00",
            "0.00", "0.00", "0.00", "0.00", "0.00", "0.00",
        ),
        (
            "城西·丰泽量贩超市", "9600.00", "6600.00", "3000.00",
            "0.00", "0.00", "0.00", "0.00", "0.00", "0.00",
        ),
        (
            "城南·绿洲生活广场", "7400.00", "7400.00", "0.00",
            "0.00", "0.00", "0.00", "0.00", "0.00", "0.00",
        ),
        (
            "城东·锦园生鲜百货", "5300.00", "5300.00", "0.00",
            "0.00", "0.00", "0.00", "0.00", "0.00", "0.00",
        ),
    ]
    for c_name, bal, b0, b1, b2, b3, cred, ov1, ov2, ov3 in ar_targets:
        ar_snapshots.append(
            {
                "snapshot_date": DEMO_AS_OF.isoformat(),
                "customer_name": c_name,
                "balance": bal,
                "snapshot_scope": "full",
                "bucket_0_30": b0,
                "bucket_31_60": b1,
                "bucket_61_90": b2,
                "bucket_91_plus": b3,
                "bucket_unknown": "0.00",
                "credit_balance": cred,
                "overdue_1_30": ov1,
                "overdue_31_60": ov2,
                "overdue_61_plus": ov3,
                "overdue_unknown": "0.00",
            }
        )

    ap_snapshots: list[dict[str, Any]] = [
        {
            "snapshot_date": DEMO_AS_OF.isoformat(),
            "snapshot_scope": "full",
            "supplier_code": "SUP-DEMO-BEV",
            "supplier_name": "星河饮品有限公司",
            "brand_code": "饮料",
            "balance": "68000.00",
            "payable": "88000.00",
            "prepayment": "20000.00",
            "overdue": "12000.00",
            "due_7d": "26000.00",
            "due_30d": "34000.00",
            "due_later": "16000.00",
            "due_unknown": "0.00",
        },
        {
            "snapshot_date": DEMO_AS_OF.isoformat(),
            "snapshot_scope": "full",
            "supplier_code": "SUP-DEMO-DRY",
            "supplier_name": "晨光乳业有限公司",
            "brand_code": "乳品",
            "balance": "54000.00",
            "payable": "54000.00",
            "prepayment": "0.00",
            "overdue": "0.00",
            "due_7d": "18000.00",
            "due_30d": "24000.00",
            "due_later": "12000.00",
            "due_unknown": "0.00",
        },
        {
            "snapshot_date": DEMO_AS_OF.isoformat(),
            "snapshot_scope": "full",
            "supplier_code": "SUP-DEMO-SNK",
            "supplier_name": "乐享食品有限公司",
            "brand_code": "休闲食品",
            "balance": "31500.00",
            "payable": "31500.00",
            "prepayment": "0.00",
            "overdue": "0.00",
            "due_7d": "9500.00",
            "due_30d": "14000.00",
            "due_later": "5000.00",
            "due_unknown": "3000.00",
        },
        {
            "snapshot_date": DEMO_AS_OF.isoformat(),
            "snapshot_scope": "full",
            "supplier_code": "SUP-DEMO-OIL",
            "supplier_name": "丰年粮油有限公司",
            "brand_code": "粮油调味",
            "balance": "-35000.00",
            "payable": "0.00",
            "prepayment": "35000.00",
            "overdue": "0.00",
            "due_7d": "0.00",
            "due_30d": "0.00",
            "due_later": "0.00",
            "due_unknown": "0.00",
        },
        {
            "snapshot_date": DEMO_AS_OF.isoformat(),
            "snapshot_scope": "full",
            "supplier_code": "SUP-DEMO-HHC",
            "supplier_name": "洁净日化有限公司",
            "brand_code": "日化洗护",
            "balance": "19500.00",
            "payable": "19500.00",
            "prepayment": "0.00",
            "overdue": "0.00",
            "due_7d": "4500.00",
            "due_30d": "9000.00",
            "due_later": "6000.00",
            "due_unknown": "0.00",
        },
    ]

    for doc_no, bdate_s, store_name, order_total in sep_orders_for_pay[:22]:
        pay_no = f"PAY-{payment_seq}"
        payment_seq += 1
        paid_amt = (order_total * Decimal("0.85")).quantize(Decimal("0.01"))
        payments.append(
            {
                "doc_no": pay_no,
                "business_date": bdate_s,
                "customer_name": store_name,
                "amount": f"{paid_amt:.2f}",
            }
        )
        payment_allocations.append(
            {
                "payment_doc_no": pay_no,
                "order_doc_no": doc_no,
                "amount": f"{paid_amt:.2f}",
            }
        )

    # 7) 仓配盘点 + 库存调拨/报损流水（点亮仓配履约与盘点页）
    stock_counts: list[dict[str, Any]] = [
        {"doc_no": "SC-202609-01", "business_date": "2026-09-15", "warehouse_name": "一号总仓"},
        {"doc_no": "SC-202609-02", "business_date": "2026-09-29", "warehouse_name": "一号总仓"},
        {"doc_no": "SC-202609-03", "business_date": "2026-09-29", "warehouse_name": "二号冷链分仓"},
    ]
    stock_count_lines: list[dict[str, Any]] = [
        {
            "doc_no": "SC-202609-01",
            "line_no": "1",
            "business_date": "2026-09-15",
            "sku": "000123",
            "counted_qty": "138",
        },
        {
            "doc_no": "SC-202609-01",
            "line_no": "2",
            "business_date": "2026-09-15",
            "sku": "DM-SNK-01",
            "counted_qty": "92",
        },
        {
            "doc_no": "SC-202609-02",
            "line_no": "1",
            "business_date": "2026-09-29",
            "sku": "DM-BEV-05",
            "counted_qty": "116",
        },
        {
            "doc_no": "SC-202609-02",
            "line_no": "2",
            "business_date": "2026-09-29",
            "sku": "DM-OIL-02",
            "counted_qty": "68",
        },
        {
            "doc_no": "SC-202609-03",
            "line_no": "1",
            "business_date": "2026-09-29",
            "sku": "DM-DRY-01",
            "counted_qty": "124",
        },
        {
            "doc_no": "SC-202609-03",
            "line_no": "2",
            "business_date": "2026-09-29",
            "sku": "DM-DRY-02",
            "counted_qty": "258",
        },
    ]
    inventory_moves: list[dict[str, Any]] = [
        # 9 月初盘点基准期初结存（点亮「单仓盘点与应存差异」真实应存/差异核算，不再全部标待核）
        {
            "doc_no": "OPEN-202609-01",
            "line_no": "1",
            "business_date": "2026-09-01",
            "source_doc_no": "INIT-202609",
            "move_kind": "opening",
            "sku": "000123",
            "to_warehouse": "一号总仓",
            "base_qty": "130",
        },
        {
            "doc_no": "OPEN-202609-01",
            "line_no": "2",
            "business_date": "2026-09-01",
            "source_doc_no": "INIT-202609",
            "move_kind": "opening",
            "sku": "DM-SNK-01",
            "to_warehouse": "一号总仓",
            "base_qty": "95",
        },
        {
            "doc_no": "OPEN-202609-01",
            "line_no": "3",
            "business_date": "2026-09-01",
            "source_doc_no": "INIT-202609",
            "move_kind": "opening",
            "sku": "DM-BEV-05",
            "to_warehouse": "一号总仓",
            "base_qty": "120",
        },
        {
            "doc_no": "OPEN-202609-01",
            "line_no": "4",
            "business_date": "2026-09-01",
            "source_doc_no": "INIT-202609",
            "move_kind": "opening",
            "sku": "DM-OIL-02",
            "to_warehouse": "一号总仓",
            "base_qty": "68",
        },
        {
            "doc_no": "OPEN-202609-02",
            "line_no": "1",
            "business_date": "2026-09-01",
            "source_doc_no": "INIT-202609",
            "move_kind": "opening",
            "sku": "DM-DRY-01",
            "to_warehouse": "二号冷链分仓",
            "base_qty": "86",
        },
        {
            "doc_no": "OPEN-202609-02",
            "line_no": "2",
            "business_date": "2026-09-01",
            "source_doc_no": "INIT-202609",
            "move_kind": "opening",
            "sku": "DM-DRY-02",
            "to_warehouse": "二号冷链分仓",
            "base_qty": "256",
        },
        {
            "doc_no": "MV-202609-01",
            "line_no": "1",
            "business_date": "2026-09-06",
            "source_doc_no": "SC-202609-01",
            "move_kind": "adjust",
            "sku": "000123",
            "to_warehouse": "一号总仓",
            "base_qty": "6",
        },
        {
            "doc_no": "MV-202609-02",
            "line_no": "1",
            "business_date": "2026-09-12",
            "source_doc_no": "DMG-0912",
            "move_kind": "adjust",
            "sku": "DM-BEV-04",
            "from_warehouse": "一号总仓",
            "base_qty": "8",
        },
        {
            "doc_no": "MV-202609-03",
            "line_no": "1",
            "business_date": "2026-09-18",
            "source_doc_no": "TRF-0918",
            "move_kind": "transfer",
            "sku": "DM-DRY-01",
            "from_warehouse": "一号总仓",
            "to_warehouse": "二号冷链分仓",
            "base_qty": "40",
        },
        {
            "doc_no": "MV-202609-04",
            "line_no": "1",
            "business_date": "2026-09-24",
            "source_doc_no": "SC-202609-02",
            "move_kind": "adjust",
            "sku": "DM-SNK-06",
            "from_warehouse": "一号总仓",
            "base_qty": "5",
        },
        {
            "doc_no": "MV-202609-05",
            "line_no": "1",
            "business_date": "2026-09-27",
            "source_doc_no": "SC-202609-03",
            "move_kind": "adjust",
            "sku": "DM-DRY-02",
            "to_warehouse": "二号冷链分仓",
            "base_qty": "4",
        },
    ]

    # 8) 结算单、费用单、银行回单与返利政策（点亮费用与投产 + 到账核验）
    settlements: list[dict[str, Any]] = [
        {"doc_no": "ST-202609-01", "business_date": "2026-09-10", "counterparty": "清泉饮品制造厂"},
        {"doc_no": "ST-202609-02", "business_date": "2026-09-18", "counterparty": "星禾休闲食品厂"},
        {"doc_no": "ST-202609-03", "business_date": "2026-09-25", "counterparty": "优品日化粮油厂"},
        {
            "doc_no": "ST-202609-04",
            "business_date": "2026-09-28",
            "counterparty": "城南·优选连锁总仓",
        },
    ]
    settlement_lines: list[dict[str, Any]] = [
        {
            "doc_no": "ST-202609-01",
            "line_no": "1",
            "business_date": "2026-09-10",
            "source_doc_no": "PO-202609-001",
            "amount": "18500.00",
        },
        {
            "doc_no": "ST-202609-02",
            "line_no": "1",
            "business_date": "2026-09-18",
            "source_doc_no": "PO-202609-002",
            "amount": "24200.00",
        },
        {
            "doc_no": "ST-202609-03",
            "line_no": "1",
            "business_date": "2026-09-25",
            "source_doc_no": "PO-202609-003",
            "amount": "16800.00",
        },
        {
            "doc_no": "ST-202609-04",
            "line_no": "1",
            "business_date": "2026-09-28",
            "source_doc_no": "DEMO-001",
            "amount": "12400.00",
        },
    ]
    fee_items: list[dict[str, Any]] = [
        {
            "doc_no": "FEE-202609-01",
            "line_no": "1",
            "business_date": "2026-09-05",
            "charge_type": "终端陈列费",
            "amount": "2400.00",
            "sku": "000123",
            "settlement_doc_no": "ST-202609-01",
        },
        {
            "doc_no": "FEE-202609-01",
            "line_no": "2",
            "business_date": "2026-09-08",
            "charge_type": "终端陈列费",
            "amount": "2200.00",
            "sku": "DM-BEV-02",
            "settlement_doc_no": "ST-202609-01",
        },
        {
            "doc_no": "FEE-202609-02",
            "line_no": "1",
            "business_date": "2026-09-10",
            "charge_type": "节日促销折让",
            "amount": "3400.00",
            "sku": "DM-SNK-02",
            "settlement_doc_no": "ST-202609-02",
        },
        {
            "doc_no": "FEE-202609-02",
            "line_no": "2",
            "business_date": "2026-09-12",
            "charge_type": "节日促销折让",
            "amount": "2600.00",
            "sku": "DM-SNK-01",
            "settlement_doc_no": "ST-202609-02",
        },
        {
            "doc_no": "FEE-202609-03",
            "line_no": "1",
            "business_date": "2026-09-15",
            "charge_type": "商超进场条码费",
            "amount": "2800.00",
            "sku": "DM-OIL-02",
            "settlement_doc_no": "ST-202609-03",
        },
        {
            "doc_no": "FEE-202609-03",
            "line_no": "2",
            "business_date": "2026-09-18",
            "charge_type": "商超进场条码费",
            "amount": "1900.00",
            "sku": "DM-HHC-01",
            "settlement_doc_no": "ST-202609-03",
        },
        {
            "doc_no": "FEE-202609-04",
            "line_no": "1",
            "business_date": "2026-09-21",
            "charge_type": "临期清库搭赠费",
            "amount": "2100.00",
            "sku": "DM-DRY-01",
            "settlement_doc_no": "ST-202609-04",
        },
        {
            "doc_no": "FEE-202609-04",
            "line_no": "2",
            "business_date": "2026-09-23",
            "charge_type": "临期清库搭赠费",
            "amount": "1800.00",
            "sku": "DM-BEV-05",
            "settlement_doc_no": "ST-202609-04",
        },
        {
            "doc_no": "FEE-202609-05",
            "line_no": "1",
            "business_date": "2026-09-25",
            "charge_type": "业务员激励奖金",
            "amount": "2900.00",
        },
        {
            "doc_no": "FEE-202609-06",
            "line_no": "1",
            "business_date": "2026-09-28",
            "charge_type": "物流运费补贴",
            "amount": "3100.00",
        },
    ]
    # 故意留 ST-202609-04 缺银行回单，真实示范“到账待核”三态业财口径
    bank_receipts: list[dict[str, Any]] = [
        {
            "doc_no": "BR-202609-01",
            "business_date": "2026-09-12",
            "amount": "18500.00",
            "settlement_doc_no": "ST-202609-01",
        },
        {
            "doc_no": "BR-202609-02",
            "business_date": "2026-09-20",
            "amount": "24200.00",
            "settlement_doc_no": "ST-202609-02",
        },
        {
            "doc_no": "BR-202609-03",
            "business_date": "2026-09-27",
            "amount": "16800.00",
            "settlement_doc_no": "ST-202609-03",
        },
    ]
    policies: list[dict[str, Any]] = [
        {
            "name": "2026Q3 饮品季末达量阶梯返利",
            "valid_from": "2026-07-01",
            "valid_to": "2026-09-30",
        },
        {
            "name": "2026 休食重点终端堆头陈列补贴",
            "valid_from": "2026-06-01",
            "valid_to": "2026-10-31",
        },
        {
            "name": "2026 粮油季度经销进货价保政策",
            "valid_from": "2026-07-01",
            "valid_to": "2026-09-30",
        },
    ]

    # 9) 完整覆盖 122 天的销退/成本/销售明细覆盖声明，解锁净销售、退货率与 V2 三因子毛利瀑布
    coverage = [
        {
            "domain": dom,
            "business_date": (start_day + timedelta(days=i)).isoformat(),
            "status": "complete",
            "reason": "去公司化全功能演示数据已完整覆盖当日销售、成本与销退明细",
        }
        for i in range(total_days)
        for dom in ("returns", "cost", "sales_lines")
    ]

    return StandardPackage(
        tenant_id=DEMO_TENANT,
        batch_hash=DEMO_BATCH_HASH,
        data_cutoff_at="2026-09-30T22:00:00+08:00",
        exporter_name="synthetic-demo-v1.0",
        tables={
            "customers": customers,
            "assignments": assignments,
            "products": products,
            "warehouses": warehouses,
            "sales_orders": sales_orders,
            "sales_order_lines": sales_order_lines,
            "deliveries": deliveries,
            "delivery_lines": delivery_lines,
            "returns": returns,
            "return_lines": return_lines,
            "inventory_snapshots": inventory_snapshots,
            "purchase_orders": purchase_orders,
            "purchase_order_lines": purchase_order_lines,
            "ar_snapshots": ar_snapshots,
            "ap_snapshots": ap_snapshots,
            "payments": payments,
            "payment_allocations": payment_allocations,
            "stock_counts": stock_counts,
            "stock_count_lines": stock_count_lines,
            "inventory_moves": inventory_moves,
            "settlements": settlements,
            "settlement_lines": settlement_lines,
            "fee_items": fee_items,
            "bank_receipts": bank_receipts,
            "policies": policies,
        },
        coverage=coverage,
        extra_raw_docs=extra_raw_docs,
    )


def seed_demo(session: Session) -> int:
    """幂等写入去公司化全功能可视化演示租户，返回 batch_id。"""
    package = build_demo_package()
    imp_res = import_package(session, package)
    batch_id = imp_res.batch_id
    if imp_res.skipped_as_duplicate:
        has_demo_ap = bool(
            session.scalar(
                text("SELECT 1 FROM std_ap_snapshots WHERE tenant_id = :t LIMIT 1"),
                {"t": DEMO_TENANT},
            )
        )
        has_demo_ar_aging = bool(
            session.scalar(
                text(
                    "SELECT 1 FROM std_ar_snapshots"
                    " WHERE tenant_id = :t AND aging_source = 'erp_native' LIMIT 1"
                ),
                {"t": DEMO_TENANT},
            )
        )
        # 老演示库升级后，不能把未声明范围的旧记录直接认定为全量。
        # 仅在显式重建演示租户时，从合成原包重新导入三个快照域。
        full_domains = session.scalar(
            text(
                "SELECT COUNT(DISTINCT domain) FROM snapshot_editions"
                " WHERE tenant_id=:t AND snapshot_date=:day AND snapshot_scope='full'"
            ),
            {"t": DEMO_TENANT, "day": DEMO_AS_OF},
        )
        if not has_demo_ap or not has_demo_ar_aging or full_domains != 3:
            heal_idx = int(
                session.scalar(
                    text("SELECT COUNT(*) FROM sync_batches WHERE tenant_id = :t"),
                    {"t": DEMO_TENANT},
                )
                or 0
            )
            heal_pkg = StandardPackage(
                tenant_id=DEMO_TENANT,
                batch_hash=f"{DEMO_BATCH_HASH}-wo55-heal-{heal_idx}",
                data_cutoff_at=package.data_cutoff_at,
                exporter_name=package.exporter_name,
                source_system=package.source_system,
                tables={
                    "inventory_snapshots": list(package.tables.get("inventory_snapshots") or []),
                    "ar_snapshots": list(package.tables.get("ar_snapshots") or []),
                    "ap_snapshots": list(package.tables.get("ap_snapshots") or []),
                },
            )
            import_package(session, heal_pkg)

    # 同步写入 2026-08 / 2026-09 厂家返利与费用台账（幂等 UPSERT）
    fee_rows = (
        (
            "2026-08",
            "清泉饮品制造厂",
            "月度达量返利",
            1680000,
            1680000,
            1560000,
            420000,
            180000,
            "complete",
        ),
        (
            "2026-08",
            "星禾休闲食品厂",
            "终端陈列核销",
            980000,
            920000,
            900000,
            360000,
            0,
            "complete",
        ),
        (
            "2026-09",
            "清泉饮品制造厂",
            "月度达量返利",
            1950000,
            1420000,
            1820000,
            480000,
            220000,
            "complete",
        ),
        (
            "2026-09",
            "星禾休闲食品厂",
            "中秋堆头陈列补贴",
            1260000,
            840000,
            1140000,
            620000,
            0,
            "complete",
        ),
        ("2026-09", "优品日化粮油厂", "季度进货返利", 880000, 0, 0, 310000, 140000, "pending"),
    )
    for period, cp, item, recv, rcvd, comp, adv, offset, status in fee_rows:
        upsert_fee_entry(
            session,
            DEMO_TENANT,
            period,
            cp,
            item,
            receivable_cents=recv,
            received_cents=rcvd,
            confirmed_comp_cents=comp,
            advanced_cents=adv,
            cost_offset_cents=offset,
            due_date="2026-10-15",
            owner_dept="采销部",
            evidence_status=status,
        )

    _seed_demo_ontology_v2_and_facts(session)
    return batch_id


def _seed_demo_ontology_v2_and_facts(session: Session) -> None:
    """幂等补齐演示租户的片区线路维度树、商品箱规、已核现场事实与 V2 今日要办行动卡。"""
    session.execute(text("SELECT set_config('app.tenant_id', :t, true)"), {"t": DEMO_TENANT})
    session.execute(text("SELECT set_config('app.role', 'boss', true)"))

    # 1) 商贸本体：配送线路(route) + 片区与配送线路(sales_region) 维度树（全 8 预置场景就绪）
    session.execute(
        text(
            "INSERT INTO ont_dimensions (tenant_id, dim_key, name, target_entity_type)"
            " VALUES (:t, 'route', '配送线路', 'customer')"
            " ON CONFLICT (tenant_id, dim_key) DO NOTHING"
        ),
        {"t": DEMO_TENANT},
    )
    flat_route_node_by_idx: dict[int, str] = {}
    for ridx, (_rep_label, route_name, _area_name) in enumerate(_REPS):
        rcode = f"route_{ridx + 1}"
        rnk = f"route:{rcode}"
        flat_route_node_by_idx[ridx] = rnk
        session.execute(
            text(
                "INSERT INTO ont_dimension_nodes"
                " (tenant_id, node_key, dim_key, code, name, parent_node_key, depth)"
                " VALUES (:t, :nk, 'route', :c, :n, NULL, 0)"
                " ON CONFLICT (tenant_id, node_key) DO NOTHING"
            ),
            {"t": DEMO_TENANT, "nk": rnk, "c": rcode, "n": route_name},
        )

    dim_key = "sales_region"
    session.execute(
        text(
            "INSERT INTO ont_dimensions (tenant_id, dim_key, name, target_entity_type)"
            " VALUES (:t, :dk, '片区与配送线路', 'customer')"
            " ON CONFLICT (tenant_id, dim_key) DO NOTHING"
        ),
        {"t": DEMO_TENANT, "dk": dim_key},
    )
    areas = (
        ("area_east", "城东片区"),
        ("area_south", "城南片区"),
        ("area_west", "城西片区"),
        ("area_north", "城北片区"),
    )
    area_key_by_name = {name: f"{dim_key}:{code}" for code, name in areas}
    for code, name in areas:
        session.execute(
            text(
                "INSERT INTO ont_dimension_nodes"
                " (tenant_id, node_key, dim_key, code, name, parent_node_key, depth)"
                " VALUES (:t, :nk, :dk, :c, :n, NULL, 0)"
                " ON CONFLICT (tenant_id, node_key) DO NOTHING"
            ),
            {"t": DEMO_TENANT, "nk": f"{dim_key}:{code}", "dk": dim_key, "c": code, "n": name},
        )
    route_node_by_idx: dict[int, str] = {}
    for ridx, (_rep_label, route_name, area_name) in enumerate(_REPS):
        rcode = f"route_{ridx + 1}"
        rnk = f"{dim_key}:{rcode}"
        route_node_by_idx[ridx] = rnk
        session.execute(
            text(
                "INSERT INTO ont_dimension_nodes"
                " (tenant_id, node_key, dim_key, code, name, parent_node_key, depth)"
                " VALUES (:t, :nk, :dk, :c, :n, :pnk, 1)"
                " ON CONFLICT (tenant_id, node_key) DO NOTHING"
            ),
            {
                "t": DEMO_TENANT,
                "nk": rnk,
                "dk": dim_key,
                "c": rcode,
                "n": route_name,
                "pnk": area_key_by_name[area_name],
            },
        )

    canon_rows = (
        session.execute(
            text(
                "SELECT customer_id, name, canonical_key FROM v_canonical_customers"
                " WHERE tenant_id = :t"
            ),
            {"t": DEMO_TENANT},
        )
        .mappings()
        .all()
    )
    cust_by_name = {
        str(r["name"]): (int(r["customer_id"]), str(r["canonical_key"])) for r in canon_rows
    }
    for code, sname, _role, ridx, _vip in _STORE_SPECS:
        info = cust_by_name.get(sname)
        if info is None:
            continue
        _cid, ckey = info
        session.execute(
            text(
                "INSERT INTO ont_entity_dimension_bindings"
                " (tenant_id, binding_key, entity_type, entity_key, dim_key, node_key,"
                "  valid_from, source, evidence_ref, confirmed_by)"
                " VALUES (:t, :bk, 'customer', :ek, 'route', :nk,"
                "  '2026-01-01', 'manual', '演示配送线路台账', 'demo-seed')"
                " ON CONFLICT (tenant_id, binding_key) DO NOTHING"
            ),
            {
                "t": DEMO_TENANT,
                "bk": f"demo_route:{code}",
                "ek": ckey,
                "nk": flat_route_node_by_idx[ridx],
            },
        )
        session.execute(
            text(
                "INSERT INTO ont_entity_dimension_bindings"
                " (tenant_id, binding_key, entity_type, entity_key, dim_key, node_key,"
                "  valid_from, source, evidence_ref, confirmed_by)"
                " VALUES (:t, :bk, 'customer', :ek, :dk, :nk,"
                "  '2026-01-01', 'manual', '演示片区线路台账', 'demo-seed')"
                " ON CONFLICT (tenant_id, binding_key) DO NOTHING"
            ),
            {
                "t": DEMO_TENANT,
                "bk": f"demo_dim:{code}",
                "ek": ckey,
                "dk": dim_key,
                "nk": route_node_by_idx[ridx],
            },
        )

    # 启用全部 8 个预置经营场景，避免数据健康页出现「待接入」缺口
    enabled_scenarios = (
        ("route_weekly", "线路/片区周度经营"),
        ("brand_distribution", "品牌/品线铺货与动销"),
        ("silent_stores", "沉默与流失预警门店"),
        ("stock_health", "库存健康与效期预警"),
        ("fulfillment_gap", "订/发/签/净发履约对照"),
        ("inventory_audit", "单仓盘点与应存差异"),
        ("settlement_trace", "平台结算、扣费与到账"),
        ("brand_margin_ledger", "品牌/厂家毛利与返利台账"),
    )
    for tpl_id, sc_title in enabled_scenarios:
        session.execute(
            text(
                "INSERT INTO ont_enabled_scenarios"
                " (tenant_id, template_id, title, enabled, confirmed_by)"
                " VALUES (:t, :tid, :ttl, TRUE, 'demo-seed')"
                " ON CONFLICT (tenant_id, template_id) DO NOTHING"
            ),
            {"t": DEMO_TENANT, "tid": tpl_id, "ttl": sc_title},
        )

    # 2) 商品箱规表（全部 24 个通用快消品，点亮数据健康箱规覆盖）
    pack_units: dict[str, tuple[str, str]] = {
        "饮品": ("瓶", "15"),
        "休闲食品": ("袋", "20"),
        "乳品": ("盒", "12"),
        "粮油调味": ("瓶", "12"),
        "日化家清": ("件", "6"),
    }
    for sku, _nm, cat, tu, _bu, _cost, _price, _pf in _SKU_SPECS:
        base_u, upt = pack_units.get(cat, ("件", "12"))
        if "×24" in _nm:
            upt = "24"
        elif "×4" in _nm:
            upt = "4"
        elif "×10" in _nm:
            upt = "10"
        elif "×16" in _nm:
            upt = "16"
        session.execute(
            text(
                "INSERT INTO ont_product_packs"
                " (tenant_id, pack_key, canonical_sku, unit_name, base_unit, units_per_trade,"
                "  valid_from, status, evidence_ref, confirmed_by)"
                " VALUES (:t, :pk, :sku, :tu, :bu, :upt,"
                "  '2026-01-01', 'confirmed', '演示商品箱规台账', 'demo-seed')"
                " ON CONFLICT (tenant_id, pack_key) DO NOTHING"
            ),
            {
                "t": DEMO_TENANT,
                "pk": f"demo_pack:{sku}:{tu}",
                "sku": sku,
                "tu": tu,
                "bu": base_u,
                "upt": upt,
            },
        )

    # 3) 已核现场业务事实（点亮「🔍 经营波动归因」抽屉里的已核实业务事实）
    demo_facts = (
        (
            "demo_fact_vip_drop_01",
            "2026-09-05T10:30:00+08:00",
            "城东·悦邻旗舰超市",
            "DM-OIL-02",
            "9 月初巡店核实：该旗舰店附近新开一家硬折扣店，"
            "店长暂缓粮油补货并要求节前给一次堆头让利支持。",
        ),
        (
            "demo_fact_promo_inv_02",
            "2026-09-26T10:30:00+08:00",
            "城东·青禾便利店",
            "000123",
            "9 月下旬终端反馈：清润绿茶与脆薯片中秋连带陈列动销良好，"
            "但气泡水竞品降价引发局部特批价倒挂。",
        ),
    )
    for ikey, fact_at, cname, tag_sku, ftxt in demo_facts:
        cinfo = cust_by_name.get(cname)
        if cinfo is None:
            continue
        cid, _ckey = cinfo
        rec_id = session.execute(
            text(
                "INSERT INTO kb_personal_records"
                " (tenant_id, owner_user_id, source, content_text, recorded_at,"
                "  speaker_label, consent_status, idempotency_key)"
                " VALUES (:t, 'demo-viewer', 'wecom_note', :txt, :at,"
                "  '业务主管巡店记录', 'consented', :ik)"
                " ON CONFLICT (tenant_id, owner_user_id, idempotency_key) DO NOTHING"
                " RETURNING record_id"
            ),
            {"t": DEMO_TENANT, "txt": ftxt, "at": fact_at, "ik": ikey},
        ).scalar()
        if rec_id is None:
            rec_id = session.execute(
                text(
                    "SELECT record_id FROM kb_personal_records"
                    " WHERE tenant_id = :t AND owner_user_id = 'demo-viewer'"
                    "   AND idempotency_key = :ik LIMIT 1"
                ),
                {"t": DEMO_TENANT, "ik": ikey},
            ).scalar()
            if rec_id is None:
                continue
            existing_fact = session.execute(
                text(
                    "SELECT f.fact_id FROM kb_company_customer_facts f"
                    " JOIN kb_customer_matters m ON m.matter_id = f.source_matter_id"
                    " WHERE f.tenant_id = :t AND m.source_record_id = :rid LIMIT 1"
                ),
                {"t": DEMO_TENANT, "rid": int(rec_id)},
            ).scalar()
            if existing_fact is not None:
                continue
        matter_id = session.execute(
            text(
                "INSERT INTO kb_customer_matters"
                " (tenant_id, customer_id, matter_text, speaker_role, status,"
                "  source_record_id, created_by, confirmed_at)"
                " VALUES (:t, :cid, :txt, 'ops', 'confirmed', :rid, 'demo-viewer',"
                "  :at)"
                " RETURNING matter_id"
            ),
            {"t": DEMO_TENANT, "cid": cid, "txt": ftxt, "at": fact_at, "rid": int(rec_id)},
        ).scalar()
        if matter_id is None:
            continue
        fact_id = session.execute(
            text(
                "INSERT INTO kb_company_customer_facts"
                " (tenant_id, customer_id, fact_text, fact_kind, speaker_role,"
                "  source_matter_id, created_by, created_at)"
                " VALUES (:t, :cid, :txt, 'market_feedback', 'ops', :mid, 'demo-viewer',"
                "  :at)"
                " RETURNING fact_id"
            ),
            {"t": DEMO_TENANT, "cid": cid, "txt": ftxt, "at": fact_at, "mid": int(matter_id)},
        ).scalar()
        if fact_id is None:
            continue
        session.execute(
            text(
                "INSERT INTO kb_fact_product_tags (tenant_id, fact_id, canonical_sku)"
                " VALUES (:t, :fid, :sku) ON CONFLICT DO NOTHING"
            ),
            {"t": DEMO_TENANT, "fid": int(fact_id), "sku": tag_sku},
        )

    # 4) V2 行动闭环：预置 3 条高价值信号与老板「今日要办」待核验行动卡（告别 /v2 首屏空白）
    vip_cid = cust_by_name.get("城东·悦邻旗舰超市", (None, ""))[0]
    v2_demo_items = (
        (
            "demo_v2_sig_s2_yogurt",
            "S2",
            "product",
            "DM-DRY-02",
            None,
            "critical",
            "短保临期预警：「低温发酵酸奶 200g×12」剩余 14 天到期，预计 144 箱自然卖不完",
            "按近 30 天实际日均流速测算，到期前仍有约 144 箱无法自然出清，"
            "涉及记账货值 ¥7,056.00，建议立即启动渠道折价或厂家调换评估。",
            705600,
            "SC-02",
            "opt_channel_markdown",
            "A_direct_erp_doc",
        ),
        (
            "demo_v2_sig_s5_vip",
            "S5",
            "customer",
            "S002",
            vip_cid,
            "critical",
            "核心大户断单预警：「城东·悦邻旗舰超市」已连续 37 天未下单",
            "该店历史每 7 天稳定补货一次，9 月完全静默，按历史毛利贡献折算"
            "潜在月度毛利流失 ¥4,699.92，建议片区主管 48 小时内带方案回访。",
            469992,
            "SC-05",
            "opt_rep_visit",
            "B_indirect_observation",
        ),
        (
            "demo_v2_sig_s4_oil_inv",
            "S4",
            "product",
            "DM-OIL-02",
            None,
            "high",
            "价盘倒挂与费用垫付核账：「压榨花生油 5L×4」9 月多笔订单成交价低于进价",
            "9 月共有 7 笔已确认订单以 ¥274.00/箱放货（低于进价 ¥288.00/箱），"
            "累计倒挂亏损 ¥1,456.00；请财务核对是否有厂家价保核销凭据。",
            145600,
            "SC-04",
            "opt_voucher_reconcile",
            "A_direct_erp_doc",
        ),
    )
    for (
        dkey,
        scode,
        etype,
        eid,
        bcid,
        sev,
        title,
        detail,
        amt,
        card_id,
        opt_id,
        vlevel,
    ) in v2_demo_items:
        sig_id = session.execute(
            text(
                "INSERT INTO sig_signal_events"
                " (tenant_id, dedup_key, signal_code, entity_type, entity_id,"
                "  billing_customer_id, severity, title, detail, amount_cents,"
                "  evidence_docs, status)"
                " VALUES (:t, :dk, :sc, :et, :eid, :bc, :sev, :ttl, :det, :amt,"
                "  '[]'::jsonb, 'open')"
                " ON CONFLICT (tenant_id, dedup_key) DO NOTHING"
                " RETURNING signal_id"
            ),
            {
                "t": DEMO_TENANT,
                "dk": dkey,
                "sc": scode,
                "et": etype,
                "eid": eid,
                "bc": bcid,
                "sev": sev,
                "ttl": f"【9 月末演示任务快照】{title}",
                "det": f"固定教学样例，按建单时的任务范围与单位列示，实时预警另计。{detail}",
                "amt": amt,
            },
        ).scalar()
        if sig_id is None:
            continue
        session.execute(
            text(
                "INSERT INTO act_action_records"
                " (tenant_id, signal_id, card_id, selected_option,"
                "  owner_role, owner_user_id, billing_customer_id,"
                "  status, verification_level, due_date)"
                " VALUES (:t, :sid, :cid, :opt, 'boss', 'demo-viewer', :bc,"
                "  'open', :vl, '2026-12-15')"
            ),
            {
                "t": DEMO_TENANT,
                "sid": int(sig_id),
                "cid": card_id,
                "opt": opt_id,
                "bc": bcid,
                "vl": vlevel,
            },
        )

    # 5) 历史月结冻结快照与 1 笔跨月反过账差异披露（点亮「毛利与应收」月结冻结对账卡片）
    frozen_rows = (
        ("net_sales_cents", "2026-06", 24865000, "2026-07-02T22:00:00+08:00"),
        ("gross_profit_one_cents", "2026-06", 5967600, "2026-07-02T22:00:00+08:00"),
        ("net_sales_cents", "2026-07", 27428000, "2026-08-02T22:00:00+08:00"),
        ("gross_profit_one_cents", "2026-07", 6527900, "2026-08-02T22:00:00+08:00"),
        ("net_sales_cents", "2026-08", 29642000, "2026-09-02T22:00:00+08:00"),
        ("gross_profit_one_cents", "2026-08", 7054800, "2026-09-02T22:00:00+08:00"),
    )
    for m_name, m_period, m_val, m_cut in frozen_rows:
        session.execute(
            text(
                "INSERT INTO metric_frozen_snapshots"
                " (tenant_id, metric_name, period, value_cents, cutoff_at)"
                " VALUES (:t, :mn, :pd, :val, :cut)"
                " ON CONFLICT (tenant_id, metric_name, period) DO NOTHING"
            ),
            {"t": DEMO_TENANT, "mn": m_name, "pd": m_period, "val": m_val, "cut": m_cut},
        )
    has_diff = session.scalar(
        text(
            "SELECT 1 FROM metric_recalc_diffs"
            " WHERE tenant_id = :t AND metric_name = 'net_sales_cents' AND period = '2026-08'"
            " LIMIT 1"
        ),
        {"t": DEMO_TENANT},
    )
    if not has_diff:
        session.execute(
            text(
                "INSERT INTO metric_recalc_diffs"
                " (tenant_id, metric_name, period, old_value_cents, new_value_cents,"
                "  changed_doc_refs)"
                " VALUES (:t, 'net_sales_cents', '2026-08', 29642000, 29590000,"
                "  ARRAY['sales_order:DEMO-001'])"
            ),
            {"t": DEMO_TENANT},
        )

    # 6) 公司价值判断知识库预置 4 条典型《公司生意逻辑》样例（供角色本体参谋与 /v2 演示）
    from shangmao.knowledge.judgment_kb import seed_demo_judgment_rules

    seed_demo_judgment_rules(session, DEMO_TENANT)

    # 7) 目标与毛利（target-profit）2026-09 幂等演示样本：
    #    - 兼容 BEFORE INSERT 触发器：使用 INSERT ... SELECT ... WHERE NOT EXISTS
    #    - 覆盖靠厂投兜底、健康达成、进货口径+随货冲进价带垫付、无厂投缺口、未配标准参考线
    _seed_demo_target_profit(session)


def _seed_demo_target_profit(session: Session) -> None:
    """幂等写入 2026-09 目标与毛利演示计划、个人目标与台账 brand_key 绑定。"""
    fee_updates = (
        (
            "清泉饮品制造厂",
            "月度达量返利",
            "cat:饮品",
            1900000,
            "2026-09-28",
            "split_by_voucher_evidence",
        ),
        (
            "星禾休闲食品厂",
            "中秋堆头陈列补贴",
            "cat:休闲食品",
            1260000,
            "2026-09-25",
            "platform_or_promo_expense",
        ),
        (
            "优品日化粮油厂",
            "季度进货返利",
            "cat:粮油调味",
            880000,
            "2026-09-29",
            "purchase_cost",
        ),
    )
    for cp, item, bkey, claimed, cdate, target_off in fee_updates:
        session.execute(
            text(
                "UPDATE fin_fee_ledger"
                " SET brand_key = :bk,"
                "     claimed_cents = :cl,"
                "     claim_submitted_at = CAST(:cd AS date),"
                "     unique_offset_target = COALESCE(unique_offset_target, :ut)"
                " WHERE tenant_id = :t"
                "   AND period = '2026-09'"
                "   AND counterparty = :cp"
                "   AND item_name = :it"
                "   AND brand_key IS NULL"
            ),
            {
                "t": DEMO_TENANT,
                "cp": cp,
                "it": item,
                "bk": bkey,
                "cl": claimed,
                "cd": cdate,
                "ut": target_off,
            },
        )

    plan_specs = (
        (
            "cat:饮品",
            "清泉饮品",
            "net_sales",
            11500000,
            2700,
            "boss_confirmed",
            "城东饮品组",
            "清泉饮品制造厂",
            "9月气泡水局部促销拉低前台毛利，靠月度达量返利兜底，重点盯核销兑现。",
        ),
        (
            "cat:休闲食品",
            "星禾零食",
            "net_sales",
            8600000,
            2200,
            "written_contract",
            "零食特通组",
            "星禾休闲食品厂",
            "中秋礼盒与堆头动销健康，前台毛利稳定达标。",
        ),
        (
            "cat:粮油调味",
            "优品粮油",
            "confirmed_purchase",
            6200000,
            1800,
            "written_contract",
            "采销粮油组",
            "优品日化粮油厂",
            "按厂家确认进货任务考核；随货返利已冲进价，垫付需盯厂家对账。",
        ),
        (
            "cat:乳品",
            "牧晨乳品",
            "net_sales",
            5800000,
            2600,
            "boss_confirmed",
            "冷链乳品组",
            None,
            "9月酸奶高退货拉低净销与前台毛利，暂无厂投补贴兜底。",
        ),
    )
    for bkey, bdisp, basis, amt, gm_bps, src, owner, plan_cp, note in plan_specs:
        session.execute(
            text(
                "INSERT INTO tgt_brand_plans ("
                " tenant_id, period, brand_key, brand_display, version_no, is_active,"
                " target_basis, target_amount_cents, std_front_gm_bps, std_source,"
                " owner_name, fee_counterparty, note, confirmed_by"
                ")"
                " SELECT :t, '2026-09', :bk, :bd, 1, TRUE,"
                "        :bs, :amt, :gm, :src, :own, :cp, :note,"
                "        COALESCE(NULLIF(current_setting('app.user_id', true), ''), 'demo-viewer')"
                " WHERE NOT EXISTS ("
                "   SELECT 1 FROM tgt_brand_plans"
                "   WHERE tenant_id = :t AND period = '2026-09' AND brand_key = :bk"
                " )"
            ),
            {
                "t": DEMO_TENANT,
                "bk": bkey,
                "bd": bdisp,
                "bs": basis,
                "amt": amt,
                "gm": gm_bps,
                "src": src,
                "own": owner,
                "cp": plan_cp,
                "note": note,
            },
        )

    rep_goal_specs = (
        ("林青（城东一线）", "__ALL__", 6200000, 6),
        ("林青（城东一线）", "cat:饮品", 2400000, 5),
        ("周远（城东二线）", "__ALL__", 5800000, 6),
        ("周远（城东二线）", "cat:休闲食品", 1800000, 5),
    )
    for rep_id, bkey, tgt_amt, tgt_dist in rep_goal_specs:
        session.execute(
            text(
                "INSERT INTO tgt_rep_goals ("
                " tenant_id, period, rep_user_id, brand_key, version_no, is_active,"
                " net_sales_target_cents, target_dist_stores, confirmed_by"
                ")"
                " SELECT :t, '2026-09', :rep, :bk, 1, TRUE, :amt, :dist,"
                "        COALESCE(NULLIF(current_setting('app.user_id', true), ''), 'demo-viewer')"
                " WHERE NOT EXISTS ("
                "   SELECT 1 FROM tgt_rep_goals"
                "   WHERE tenant_id = :t AND period = '2026-09'"
                "     AND rep_user_id = :rep AND brand_key = :bk"
                " )"
            ),
            {
                "t": DEMO_TENANT,
                "rep": rep_id,
                "bk": bkey,
                "amt": tgt_amt,
                "dist": tgt_dist,
            },
        )
