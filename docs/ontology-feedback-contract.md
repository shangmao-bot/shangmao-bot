# 商贸Bot 本体与外部行业知识库双向脱敏回流规范（v1.3）

> **文档状态**：`v1.3`（红队闭环定稿，配套规范版本 `schema_version: "1.3.1"`、数据包协议 `wire_payload_version: "3.0.0"`）  
> **单一真源规范**：[ontology_feedback_taxonomy_v1.yaml](../configs_v2/specs/ontology_feedback_taxonomy_v1.yaml)（SHA-256 锁：[ontology_feedback_taxonomy_v1.sha256](../configs_v2/specs/ontology_feedback_taxonomy_v1.sha256)）

---

## 一、开源双模式与双向互惠授权原则（Give-to-Get）

商贸Bot 在本地为单家快消商贸企业提供免费的「数据 × 组织 × 流程」三本体与本地大模型精炼能力。在是否接入外部行业知识库池的问题上，系统严格区分两种可随时自由切换的运行模式：

| 运行模式 | 核心定位 | 本地能力（自有 ERP + 自有大模型） | 外部行业知识池权益 | 双向授权与隐私边界 |
| :--- | :--- | :--- | :--- | :--- |
| **模式 A：纯开源本地自治模式**（`standalone_local`，**默认**） | 面向只需管好本公司生意、严守物理离线保密的企业 | **100% 全功能免费开放**：支持接入自有本地大模型精炼本公司三本体与本地知识库 | **不接入动态行业知识池**（仅包含随开源版本自带的静态基础样例卡） | **零义务、零上传**：默认关闭回流开关；开启 `SMB_ZERO_EGRESS=1` 时物理阻断一切导出外发 |
| **模式 B：双向授权共创模式**（`reciprocal_industry_pool`，**Give-to-Get**） | 面向**需要并且愿意接入**动态行业知识库的企业 | **100% 全功能开放** + 按规范产出脱敏离线/回流包 | 按**服务端人工审核实际采纳数**兑换行业更新权益（不按提交次数计数） | **必须接受双向授权**：经老板签认后贡献脱敏知识包；授权条款如实明示“对运营方逻辑账户层可识别，仅对同行客户匿名隔离” |

### 自由退出与数据留存边界

1. **随时零锁死退出**：任何时刻关闭回流开关或开启 `SMB_ZERO_EGRESS=1`，即可立即退回纯本地自治模式，**本地已沉淀的本体、历史账本与自有知识库 100% 原样保留、零功能限制**。
2. **未采纳待审数据**：退出后，尚未经过行业库审核采纳的待审条目立即作废，支持按实例请求清理。
3. **已采纳抽象机理与历史快照**：退出前已通过人工审核并去身份抽象化的通用机理条目，作为公共认知留存但剥离与该实例的活跃绑定；后续聚合统计（Phase 3）中已合法并入不可逆匿名分位数的历史快照不作反向剥离（须在授权协议提前明示）。

---

## 二、五条不可妥协的工程与隐私铁律

1. **统一 Fail-Closed 出口闸与签认留痕**：
   - 出口校验统一调用唯一 Fail-Closed 闸门函数：未显式开启回流授权、处于零出网模式、或缺乏租户运行上下文时一律拒绝导出；
   - 正式导出动作须经 `boss` / `admin` 岗位通过 `POST` 请求并在本地落库 `diag_kb_export_approvals` 签认留痕（`pack_sha256`、`preview_sha256`、`approved_by`、`approved_at`），强制置 `mark_exported=True` 防止同批重复导出。
2. **端内主数据全字典扫描 + 零数字门禁**：
   - 所有出厂内容须在端内先对照本租户全量主数据字典（门店、客户、员工、SKU、品牌、单据前缀）扫描拦截，同时复用零无出处数字、数量词与货币单位检查；严禁纯正则漏网把“底价/返点/真实实体名”带出本地。
3. **防高维重识别（端内 11 维全精炼 vs Phase 1 出厂 5 维粗化核心）**：
   - 本地大模型可在本机保留全量 11 维精细分类标签（其中 `erp_family`、`scale_band_coarse`、`settlement_mode`、`order_entry_mode` 等事实字段必须由 ERP 与配置**确定性派生**，禁止大模型猜测）；
   - **Phase 1 出厂仅允许携带 5 维粗化核心**：`category_l1_code`（12 大类）、`channel_l1_code`（8 大类）、`scale_band_coarse`（3 档粗规模）、`ontology_layer`、`city_tier_3band`（3 档粗线级，禁带大区与省市）。仅当属 `data/org` 纯治理卡且不带品类与城市线级时，允许单独携带 `erp_family`。
4. **命名空间与候选工具隔离**：
   - 顶层携带实例伪锚点 `instance_pseudo_id`（`^smb_inst_[0-9a-f]{16}$`），机理证据使用实例密钥加盐计算的 HMAC 前缀：`smb:mech:<hmac12>`；工具提案引用仅发送 `smb:tool:<hmac12>`，**客户端严禁自行编排 `T-cand-*` 编号**（审核通过后由服务端统一分配 `T-cand-8000..8999`）；
   - 严禁占用行业库保留前缀：`wx_`、`nc_`、`gn_`、`ar_`、`fact_`、`law_`、`ext_`、`bt_`、`channel_public:`。
5. **Phase 1 仅做离线文件流转**：
   - Phase 1 不向外部行业库直连写库，仅生成脱敏离线包供授权导出并经行业库内部审核通道落入隔离待审池；在线中继授权（复用激活码与 Ed25519 实例身份）归入后续阶段。

---

## 三、Phase 1 Track A 离线回流包 `v3.0.0` 精细 YAML 样张

```yaml
wire_payload_version: "3.0.0"
instance_pseudo_id: "smb_inst_7c2e901a4b5d8812"
taxonomy_sha256: "18461df5b692dcfcb83defe346bcea7ee974cb091b6d9414ad9ba4a18e40718d"
record_id: "smb:mech:8a4f19c2e011"
track: "track_a_mechanism"
auto_applied: false
reciprocal_mode: "reciprocal_industry_pool"

export_core:
  category_l1_code: "soft_drinks"
  channel_l1_code: "traditional_trade_network"
  scale_band_coarse: "large"
  ontology_layer: "org"
  city_tier_3band: "tier_1_and_new1"
  erp_family: null

ontology_meta:
  strategy_domain: "org_incentive"
  knowledge_form: "pathology_case"
  mechanism_chain_tags:
    - "clerk_centralized_entry"
    - "nominal_vs_actor_drift"
    - "rebate_bracket_stuffing"
  primary_roles: ["dealer_boss", "sales_rep"]
  observed_quarter: "2026-Q4"
  source_month: "2026-12"

payload:
  title: "多品牌综合商内勤集中代录单导致组织归属误报排雷"
  symptom: "开单人字段高度集中在少数后台制单账号并跨多条配送线，直接比对主档归属会触发大面积虚假漂移告警。"
  mechanism: "外勤口头报单、内勤在后台集中制单属正常分工；先识别豁免集中制单账号，再对外勤开单人做归属对齐。"
  condition_valid: "适用：存在后台集中制单角色且未强制外勤移动端直开单的流通商。"
  condition_counter: "反例：全员强制车销端本人现场开单的扁平团队，跨线高频开单仍属真实串区风险。"
  tool_proposal_ref: "smb:tool:41c9a02e7f12"
```

---

## 四、后续阶段演进规范（【草案 · Phase 1 严禁写代码触碰】）

1. **【Phase 2 草案】多维相似度交叉抽卡与 Track C 安全下发**：
   - 打破大区/省市孤岛，采用「Stage 1 必要条件（品类匹配或非 `channel_domain` 物理属性交集 `>=2`；治理卡走独立规则）+ Stage 2 有效维度归一化得分」两段式；前置条件须补齐细分品类物理覆盖表与 `>=30` 对金标测试，补全温层（冷冻/冷藏/冷柜依赖 vs 常温）、保质期、礼赠 vs 冲动、长账期 vs 现结、独家 vs 平台、净价 vs 坎级返利全部互斥；
   - 下发卡不走开源代码目录 `configs_v2/`，而是通过已有 **Ed25519 签名更新包**写入运行库，且永不回显贡献方 `source_record_id` 与来源坐标，严格服从五级消费优先级（安全带 > 公司硬规矩 > 老板特例 > 本公司流程基线 > 授权行业参考卡）。
2. **【Phase 3 草案】Track B 跨主体硬数据聚合（`k >= 11` 硬门禁）**：
   - 经书面授权与实际控制人（UBO）核验去重后，`5..10` 家独立主体仅出带噪 `p50` 中位数；**`>= 11` 家方解锁 `p25 / p50 / p75`**；固定 `cohort_key`、同期同桶指标样本集一致、年度冻结成员、`privacy_proof` 仅出布尔门禁标记；品牌维度不对品牌方角色暴露。
