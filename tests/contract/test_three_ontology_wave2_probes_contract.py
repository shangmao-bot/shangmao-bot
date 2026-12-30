"""Wave 2 身份净身与 L1 共享三张探针卡契约测试。

验证点：
1. dealer_bundle 同名异码客户绝不默默合并；缺码客户显式落 key_quality='name_fallback'；
   sales.csv 开单人/制单人写入 std_sales_order_actors，绝不污染 std_assignments；
2. 员工清洗剥离手机号、整词过滤脏占位符，绝不误杀纯数字工号(0231)与英文名(Leon/Noel)；
3. 内勤集中录单(>60% 且跨 >=3 线路)自动标定并从归属偏差探针豁免；
4. name_fallback 客户与未归一员工明文排除出卡 3 归属待对齐探针；
5. 卡 2 纯事实排序（赠品 Top 5、大单 Top 5、连锁/二批）零统计比价；
6. people_supply_skill 与 L1 卡 3 共用唯一探针 discovery_probes；sales 角色调用被拒。
"""

from __future__ import annotations

import csv
from datetime import date
from pathlib import Path

import pytest
from sqlalchemy import text

from shangmao.connectors.adapters.dealer_bundle import build_standard_package_from_dealer_bundle
from shangmao.diagnosis.people_supply_skill import diagnose_people_supply_from_db
from shangmao.ingest.tabular_importer import import_package
from shangmao.ontology.discovery_probes import (
    build_l1_onboarding_cards,
    clean_rep_tokens,
    ownership_drift_fingerprint,
    probe_ownership_alignment,
)
from shangmao.ontology.event_log import OntologyEvent
from shangmao.ontology.event_store import append_and_apply_event

pytestmark = pytest.mark.contract


def _write_csv(path: Path, headers: list[str], rows: list[list[str]]) -> None:
    with path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(headers)
        w.writerows(rows)


def test_clean_rep_tokens_preserves_numeric_ids_and_english_names() -> None:
    """整词占位符过滤不得误杀纯数字工号(0231)或含 none/no 子串的英文名(Leon/Noel)。"""
    assert clean_rep_tokens("张三 13800138000") == ["张三"]
    assert clean_rep_tokens("0231 / Leon, Noel") == ["0231", "Leon", "Noel"]
    assert clean_rep_tokens("无/暂无/待分配/空/None/null/---/—") == []
    assert clean_rep_tokens("(李四) 15912345678；王五") == ["李四", "王五"]


def test_dealer_bundle_identity_hygiene_and_l1_three_cards_roundtrip(
    admin_engine, as_role, seed, tmp_path: Path
) -> None:
    """端到端验真：三表 CSV -> dealer_bundle -> PG 入库 -> L1 三张决策卡 + people_supply 同源。"""
    t = seed.tenant_id

    # 构造 stores.csv：
    # - 同名异码客户 S001 & S002 ("好又多便利店")，绝不默默合并
    # - 缺码客户 ("街角小卖部") -> key_quality='name_fallback'
    # - 主档归属张业务、但实际被李业务开了 5 单的漂移店 S003 ("兴旺超市")
    # - 连锁总部 S004 ("宏达连锁总部")
    # - 供内勤集中录单跨越 3 条线路的门店 S005 / S006 / S007
    _write_csv(
        tmp_path / "stores.csv",
        ["store_id", "store_name", "area", "store_type", "salesperson"],
        [
            ["S001", "好又多便利店", "东区一线", "终端门店", "张三 13800138000"],
            ["S002", "好又多便利店", "东区一线", "终端门店", "张三"],
            ["", "街角小卖部", "东区一线", "终端门店", "张三"],
            ["S003", "兴旺超市", "西区二线", "终端门店", "张三"],
            ["S004", "宏达连锁总部", "南区三线", "连锁总部", "李四"],
            ["S005", "北区百货", "北区四线", "终端门店", "王五"],
            ["S006", "内部员工散客池", "东区一线", "散客池", "暂无"],
        ],
    )
    _write_csv(
        tmp_path / "inventory.csv",
        ["warehouse", "sku_id", "sku_name", "category", "quantity", "unit_basis", "cost_price"],
        [["主仓", "SKU01", "冰红茶500ml", "饮料", "500", "箱", "32.00"]],
    )

    sales_headers = [
        "order_id",
        "origin_order_no",
        "order_date",
        "store_id",
        "store_name",
        "area_name",
        "sku_id",
        "sku_name",
        "category",
        "quantity",
        "unit_price",
        "cost_price",
        "amount",
        "salesman_name",
        "creator_name",
        "order_status",
        "unit_basis",
    ]
    sales_rows: list[list[str]] = []
    oid_seq = 1

    # 1) S003(名义归属张三) 实际由工号 0231(后续别名映射至李四) 连开 5 单 -> 卡 3 命中归属待对齐
    for day in range(1, 6):
        sales_rows.append(
            [
                str(oid_seq),
                f"SO-DRIFT-{day}",
                f"2026-03-0{day}",
                "S003",
                "兴旺超市",
                "西区二线",
                "SKU01",
                "冰红茶500ml",
                "饮料",
                "10",
                "50.00",
                "32.00",
                "500.00",
                "0231",
                "内勤小王",
                "confirmed",
                "箱",
            ]
        )
        oid_seq += 1

    # 2) 缺码门店 "街角小卖部" 被李四开了 5 单，但因 name_fallback 必须被排除出卡 3！
    for day in range(1, 6):
        sales_rows.append(
            [
                str(oid_seq),
                f"SO-NFB-{day}",
                f"2026-03-0{day}",
                "",
                "街角小卖部",
                "东区一线",
                "SKU01",
                "冰红茶500ml",
                "饮料",
                "5",
                "50.00",
                "32.00",
                "250.00",
                "李四",
                "李四",
                "confirmed",
                "箱",
            ]
        )
        oid_seq += 1

    # 3) 未归一员工 "新人小赵" 在 S001 开了 4 单 -> 进 unmapped_reps，绝不进卡 3 误报
    for day in range(1, 5):
        sales_rows.append(
            [
                str(oid_seq),
                f"SO-UNMAP-{day}",
                f"2026-03-0{day}",
                "S001",
                "好又多便利店",
                "东区一线",
                "SKU01",
                "冰红茶500ml",
                "饮料",
                "2",
                "50.00",
                "32.00",
                "100.00",
                "新人小赵",
                "新人小赵",
                "confirmed",
                "箱",
            ]
        )
        oid_seq += 1

    # 4) S004 连锁总部大额单 + 赠品行 -> 卡 2 纯事实排序命中
    sales_rows.append(
        [
            str(oid_seq),
            "SO-BIG-1",
            "2026-03-08",
            "S004",
            "宏达连锁总部",
            "南区三线",
            "SKU01",
            "冰红茶500ml",
            "饮料",
            "200",
            "50.00",
            "32.00",
            "10000.00",
            "李四",
            "李四",
            "confirmed",
            "箱",
        ]
    )
    oid_seq += 1
    sales_rows.append(
        [
            str(oid_seq),
            "SO-GIFT-1",
            "2026-03-08",
            "S004",
            "宏达连锁总部",
            "南区三线",
            "SKU01",
            "冰红茶500ml",
            "饮料",
            "20",
            "0.00",
            "32.00",
            "0.00",
            "李四",
            "李四",
            "confirmed",
            "箱",
        ]
    )
    oid_seq += 1

    # 5) 内勤集中录单账号 "内勤小王" 跨 3 条线路录单 30 笔（> 60% 总单量）-> 自动豁免归属漂移
    clerk_targets = [
        ("S001", "好又多便利店", "东区一线"),
        ("S004", "宏达连锁总部", "南区三线"),
        ("S005", "北区百货", "北区四线"),
    ]
    for i in range(30):
        sc, sn, area = clerk_targets[i % 3]
        sales_rows.append(
            [
                str(oid_seq),
                f"SO-CLERK-{i+1}",
                f"2026-03-{(i % 20) + 1:02d}",
                sc,
                sn,
                area,
                "SKU01",
                "冰红茶500ml",
                "饮料",
                "3",
                "50.00",
                "32.00",
                "150.00",
                "内勤小王",
                "内勤小王",
                "confirmed",
                "箱",
            ]
        )
        oid_seq += 1

    _write_csv(tmp_path / "sales.csv", sales_headers, sales_rows)

    conv = build_standard_package_from_dealer_bundle(
        tmp_path, tenant_id=t, source_system="zhoupu"
    )
    pkg = conv.package

    # 验证同名异码客户未合并
    c_codes = {c["external_code"] for c in pkg.tables["customers"]}
    assert "S001" in c_codes
    assert "S002" in c_codes
    # 验证 sales.csv 里的 "内勤小王" / "新人小赵" / "0231" 绝未污染 assignments
    assign_reps = {a["rep_user_id"] for a in pkg.tables["assignments"]}
    assert "内勤小王" not in assign_reps
    assert "新人小赵" not in assign_reps
    assert "0231" not in assign_reps
    assert "张三" in assign_reps

    # 真正导入 PG
    with admin_engine.begin() as _:
        pass
    from sqlalchemy.orm import Session

    with Session(admin_engine) as s:
        s.execute(text("SELECT set_config('app.tenant_id', :t, true)"), {"t": t})
        s.execute(text("SELECT set_config('app.role', 'admin', true)"))
        import_package(s, pkg)
        s.commit()

    # 老板先建别名 0231 -> rep:李四，验证工号归一后卡 3 命中 S003，排除 name_fallback/内勤/未归一
    with as_role(t, "boss-1", "boss") as s:
        append_and_apply_event(
            s,
            OntologyEvent(
                tenant_id=t,
                event_type="UPSERT_ALIAS",
                occurred_at="2026-03-25T08:00:00+00:00",
                actor="boss-1",
                payload={
                    "entity_type": "rep",
                    "entity_key": "rep:李四",
                    "alias_text": "0231",
                },
            ),
        )
        s.commit()

    with as_role(t, "boss-1", "boss") as s:
        cards = build_l1_onboarding_cards(s, t, viewer_role="boss", as_of_date=date(2026, 3, 25))

        # 卡 1 验真：同名异码重复客户、内部散客池、未归一员工、内勤集中录单
        c1 = cards["card_1_hygiene"]
        assert c1["duplicate_customers_total"] == 1
        assert c1["duplicate_customers_top5"][0]["display_name"] == "好又多便利店"
        assert c1["name_fallback_customers_count"] == 1
        assert any("散客" in x["name"] for x in c1["internal_or_walkin_accounts"])
        assert any(u["raw_ref"] == "新人小赵" for u in c1["unmapped_reps"])
        assert any(cl["actor_ref"] == "内勤小王" for cl in c1["centralized_clerks"])

        # 卡 2 验真：纯事实排序命中赠品、大单与连锁总部
        c2 = cards["card_2_exemptions"]
        assert c2["top_gift_customers"][0]["customer_name"] == "宏达连锁总部"
        assert c2["top_single_order_customers"][0]["customer_name"] == "宏达连锁总部"
        assert c2["special_role_customers"][0]["customer_role"] == "chain_hq"

        # 卡 3 验真：仅命中 S003(兴旺超市 -> 李四)，排除 name_fallback、内勤小王、新人小赵
        c3 = cards["card_3_ownership_alignment"]
        assert c3["name_fallback_excluded_count"] == 1
        assert "name_fallback" in c3["name_fallback_notice"]
        drift_names = [item["customer_name"] for item in c3["items"]]
        assert drift_names == ["兴旺超市"]
        assert c3["items"][0]["actual_rep"] == "李四"
        assert c3["items"][0]["nominal_reps"] == ["张三"]

        s003_ck = str(
            s.execute(
                text(
                    "SELECT canonical_key FROM v_canonical_customers"
                    " WHERE tenant_id = :t AND external_code = 'S003'"
                ),
                {"t": t},
            ).scalar_one()
        )

        # 老板点击「属临时帮忙」写入拒绝指纹后，卡 3 永不再推该候选
        drift_item = c3["items"][0]
        fp = ownership_drift_fingerprint(
            drift_item["customer_natural_key"], drift_item["actual_rep"]
        )

    # 验真 people_supply_skill 与卡 3 共用同一探针（只读事务，输出 EV-PS-ACTOR-DRIFT 证据）
    with as_role(t, "boss-1", "boss") as s:
        s.execute(text("SET LOCAL transaction_read_only = on"))
        diag = diagnose_people_supply_from_db(
            s,
            tenant_id=t,
            role="boss",
            case_id="case-wave2-drift",
            store_canonical_key=s003_ck,
            as_of_date=date(2026, 3, 25),
        )
        assert any(ev.evidence_id == "EV-PS-ACTOR-DRIFT" for ev in diag.case_evidence)

    # 写入拒绝指纹后，卡 3 永不再推该候选
    with as_role(t, "boss-1", "boss") as s:
        append_and_apply_event(
            s,
            OntologyEvent(
                tenant_id=t,
                event_type="REJECT_CANDIDATE",
                occurred_at="2026-03-25T09:00:00+00:00",
                actor="boss-1",
                payload={
                    "fingerprint": fp,
                    "link_type": "OWNERSHIP_DRIFT",
                    "from_natural_key": drift_item["customer_natural_key"],
                    "to_natural_key": f"rep:{drift_item['actual_rep']}",
                    "reason": "临时帮忙代开单",
                },
            ),
        )
        c3_after = probe_ownership_alignment(s, t, as_of_date=date(2026, 3, 25))
        assert c3_after["items"] == []
        s.commit()

    # 业务员调用三本体确认卡被物理拒绝
    with as_role(t, "张三", "sales") as s, pytest.raises(PermissionError):
        build_l1_onboarding_cards(s, t, viewer_role="sales")
