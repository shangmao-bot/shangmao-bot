# 「按机制找连接」可复用经营诊断技能说明（首版：有货但没卖动）

> 本技能直接落地在啄客AI（商贸Bot）现有 V2 架构中，复用既有 PostgreSQL `FORCE ROW LEVEL SECURITY` 只读查询、本体跨源标识表（`ont_external_id_links` / `ont_product_source_maps` / `ont_product_packs`）、`Verifier 2.0` 与 `DataEgressGuard 2.0`；**不新建独立平台、不修改 V1.2 `configs/`、不改动生产权限、不绑定 MiniMax-M4 或任何单一模型**。

---

## 一、工程方法与论文设计转译

借鉴 *MiniMax-M4: Scaling Model Intelligence Under Compute Constraints*（第 2–3 节 MSA2 / MFlashKV、第 6.1 节 MSynth、第 6.2–6.3 节专项强化学习与多教师蒸馏）的工程设计思想，转译为确定性优先的快消经销商经营诊断流水线（不复刻模型训练，不以论文跑分充当业务验收）：

| 论文工程思想 | 经营诊断落地模块 | 核心落点 |
|---|---|---|
| MSA2（稀疏结构索引定位） | `case_retrieval.py` | 不按“大窑/汽水”等商品关键词硬匹配旧案，而是按 `MechanismSignature`（故障环节 + 四环状态向量 + 渠道模式）检索跨品类同机制参考案例 |
| MFlashKV（按需局部取证） | `chain_evidence.py` | 沿最短业务链仅读取同案 `门店 × 商品规格 × 渠道 × 时间窗` 内的 ERP 与终端记录，严禁全库堆叠，严禁按名称/时间相近强行合并 |
| MSynth（可验证多假设与证伪） | `engine.py` | 对有实际分歧的问题生成 2–3 条导向不同动作的竞争解释，逐条写清证实期待、证伪条件与最低成本单次区分检查 |
| 专项校验与多源校准 | `models.py` + `Verifier 2.0` | 金额/销量/比例全由确定性 SQL/Decimal 计算（`NULL ≠ 0`），固定五段输出；可选外接任意 OpenAI 兼容 `LLMGateway` 并必经脱敏与 `Verifier 2.0` 守门，失败自动 Fail-Closed 回落确定性模板 |

---

## 二、检索卡（Gate 1）

- **分类**：`item`
- **名称**：`stocked_not_selling`（有货但没卖动 · 按机制找连接经营诊断）
- **简介**：【item·有货但没卖动机制诊断】把同一门店、同一商品规格、同一渠道与时间窗内的陈列/库存、菜单可点状态与 POS 动销连成最短业务链（有货 → 看得到 → 点得了 → 成交），定位最值得先查的故障点并给老板唯一低成本优先动作。
- **正向触发**：有货但没卖动、冰柜有货为什么零销量、铺货不动销先查什么、点单入口没上架排查。
- **反向触发（不做，转交近邻）**：
  - 全仓滞销清库清单 → `SC-03` / `stock_health_alerts`
  - 短保临期折价清仓 → `expiry_clearance_estimator`
  - 单品毛利瀑布与价格倒挂 → `gross_margin_waterfall` / `inversion_wave2`
  - 压货与促销后亏损 → 预留二期扩展（`channel_stuffing` / `post_promo_loss`）
- **适用场景**：单店/单规格异常低销专项分诊、餐饮/即时零售/便利店动销断点定位。
- **适用行业**：快消品经销全品类通用（饮品/茶饮/酒水/调味品/休食/乳品，不绑定特定品牌）。
- **实用销售规模**：不限。

---

## 三、数据来源与字段契约（Gate 2）

| 业务环节 | 关键指标 / 状态 | 必填字段（must_have） | 可选字段（optional） | 来源对象 | 缺失时降级行为 |
|---|---|---|---|---|---|
| 四维粒度 | 门店 × 规格 × 渠道 × 时间窗 | `store_canonical_key`、`canonical_sku`、`pack_key`、`channel`、`window_start/end` | `channel_pattern` | `v_canonical_customers`、`std_products`、`ont_product_packs` | 任一缺失直接拒绝执行（422） |
| 跨表对齐 | 门店与商品规格可靠对应 | `ont_external_id_links`、`ont_product_source_maps`、`gtin` | `std_customers.platform_store_id` | 现有本体映射表 | 无法对应的记录单列至 `unmapped_records`，绝不按店名/品名或时间相近合并 |
| 有货 | 门店在库 / ERP 送货签收 | `store_on_hand_qty` 或 `erp_delivered_qty` | `warehouse_available_qty` | 终端陈列实盘 / `std_deliveries` / `std_inventory_snapshots` | 两者均缺标 `unknown_pending`，转待核 |
| 看得到 | 现场排面与露出 | — | `display_visible`、`kb_company_customer_facts` | 巡店拍照快照 / 已确认公司事实 | 缺失标 `unknown_pending`，不瞎猜排面好坏 |
| 点得了 | 点单菜单可点状态 | `menu_orderable`（`true/false/null`） | `menu_status_code`、`terminal_price_cents`、`peer_price_cents` | 终端菜单快照（当前 ERP 未自带） | 缺失或映射断链时强制标待核，严禁误判点单入口故障 |
| 成交 | 终端 POS 实销与对照 | `pos_sold_qty` | `pos_sales_cents`、`peer_baseline_qty` | 终端 POS 实销（当前 ERP 未自带） | 缺失时严禁补 0，强制标待核 |

### 结论边界
- `supported`：可靠标识齐全且业务链关键状态明确，命中「点得了」入口故障、`visible_price_demand` 下游转化问题或上游实盘缺货；
- `provisional_insufficient_data`：菜单状态缺失、POS 缺失或存在阻断归因的 `unmapped_records`，仅给临时判断与补核动作；
- `hold_no_action`：有货、菜单可点且动销处于正常基线区间，无证据改变经营决策时明确输出 **「先不处理」**。

---

## 四、固定五段输出与只读安全边界

每案报告固定输出五段结构（JSON 键与纯文本摘要一致）：
1. `current_judgment`（当前判断：状态、故障落点、是否临时判断）
2. `case_evidence`（同案证据及来源：每条含 `source_table`、`record_id`、`business_date`、`raw_material_ref`，并单列 `unmapped_records` 与 `hypothesis_only` 相似机制案例）
3. `strongest_alternative`（最强另一种解释，附带完整 2–3 条 `competing_hypotheses` 及各自证实期待与证伪条件）
4. `priority_action`（老板唯一优先动作，或「先不处理」）
5. `next_verification_and_flip_conditions`（最低成本单次验证与明确改判条件）

**严格只读边界**：
- 数据库访问强制 `rls_session(..., read_only=True)` + `SET TRANSACTION READ ONLY`（非只读事务直接 Fail-Closed 抛 `PermissionError`）；
- `read_only=true`、`auto_writeback_allowed=false`，绝不自动写回 ERP、停发、调价或联系客户；
- 业务员角色（`sales`）受片区 RLS 限制且剥离全部成本/毛利/财务敏感键。

---

## 五、现有框架调用入口

### 1. CLI（复用 `smb v2`）
```bash
# 运行模拟回归样例单案诊断
uv run smb v2 diagnose-mechanism --case-id SIM-SNS-01
uv run smb v2 diagnose-mechanism --case-id SIM-SNS-04 --json

# 复用本地 PostgreSQL 账套执行只读诊断（可叠加终端观测 YAML/JSON）
uv run smb v2 diagnose-mechanism \
  --tenant demo --store cust:erp:ST-1001 --sku SKU-DY-520G \
  --channel catering_qr_menu --start 2026-11-10 --end 2026-11-17 \
  --terminal-file terminal_obs.yaml --json

# 运行同批样例三方对照评测（机制诊断 vs 现有滞销规则 vs 普通关键词检索）
uv run smb v2 diagnose-benchmark
```

### 2. REST API（复用 `/api/v2/*`）
- `GET /api/v2/diagnosis/skills`：列出已注册诊断技能与扩展蓝图；
- `POST /api/v2/diagnosis/mechanism`：在登录用户 `rls_session(..., read_only=True)` 内执行单案只读诊断；
- `GET /api/v2/diagnosis/benchmark`：管理岗查看同批模拟样例对照评测结果。

---

## 六、当前真实数据缺口与二期扩展路线

1. **当前尚缺的真实业务数据（未补齐前绝不称作真实业务验收）**：
   - 终端门店冰柜/货架陈列与在库实盘快照（现有 ERP 仅有经销商仓库存和 B2B 送货单）；
   - 餐饮扫码点单 / 外卖 / 小程序菜单可点状态快照；
   - 终端 C 端按门店 × 规格 × 渠道 × 日期聚合的 POS 实销与同店同品类基线；
   - 真实门店外部编码与商品条码/规格映射在 `ont_external_id_links` / `ont_product_source_maps` 中的现场登记；
   - 留出真实结论的脱敏历史旧案盲测集（当前回归测试使用明确标明为 `simulated` 的模拟数据）。
2. **首版通过后的扩展路径（复用同一引擎与五段输出契约）**：
   - `channel_stuffing`（压货诊断）：串联促销/返利冲量 → B2B 订单突增 → 终端库存积压 → 复购中断或退货激增；
   - `post_promo_loss`（促销后亏损诊断）：串联自费投入 → 真实增量 vs 前置囤货透支 → 凭证守恒与补贴防重复抵扣 → 活动后净毛利。
