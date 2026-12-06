# 商贸Bot ⇄ 新经销行业本体：Phase 1 封存与 Phase 2/3 新窗口开发路线图（Option B）

> 本文档面向新窗口接手开发的 AI 与研发同学。请先阅读 `AGENTS.md`、`docs/ontology-feedback-contract.md` 与锁定分类规范 `configs_v2/specs/ontology_feedback_taxonomy_v1.yaml`（SHA-256: `18461df5b692dcfcb83defe346bcea7ee974cb091b6d9414ad9ba4a18e40718d`）。

---

## 一、Phase 1 已完成并封存的基线

1. **双端同源锁定字典**：本地 11 维精炼字典（42 个精细字段）与 Phase 1 唯一允许出厂的 5 维粗化核心（加 `data/org` 分 ERP 治理特例）已锁定在 `configs_v2/specs/ontology_feedback_taxonomy_v1.yaml` 与 `.sha256`。
2. **默认零外传自治闸（Fail-Closed）**：`SMB_ZERO_EGRESS=1`、`SMB_KB_FEEDBACK_ENABLED=0`（默认关闭）、缺失配置目录、缺失或锁定 `effective_config.lock.yaml`（`pure_on_premise_template_only`）、或字典哈希失配时，新旧导出入口一律 `403` 阻断。
3. **端内主档脱敏与签认账本**：
   - `src/shangmao/diagnosis/kb_feedback_v3.py` 扫描租户客户/门店、SKU/商品、仓库、员工、协同方（`ont_parties`）、采购供应商、结算往来方与环境变量补充主体名录，严禁任何数字（含全角/中文大数）、货币、PII、路径或自编 `T-cand-*`。
   - 迁移 `0030_kb_feedback_export_audit` 建立只追加、强行级安全（`FORCE RLS`、`REVOKE ALL FROM PUBLIC, smb_app, smb_staff, smb_sales` + 仅 `smb_staff` `SELECT, INSERT` + `ck_kbexp_id_shape` / `ck_kbexp_preview_eq_pack`）账本 `diag_kb_export_approvals`，支持老板预览哈希确认、幂等重试重放与提案 `kb_exported_at` 原子打标。

---

## 二、Option B：下一阶段待开发工作包（新窗口接手清单）

### 工作包 1：商贸Bot 侧接收「行业更新包」与权益校验（对应知识库 v0.30.1 / v0.31）
1. **Ed25519 验签下载与本地安全消费**：
   - 仅当租户签署双向授权（`SMB_KB_FEEDBACK_ENABLED=1` 且非 `pure_on_premise_template_only`）时，允许消费服务端签发的行业经验更新包；
   - 本地导入前必须用官方 Ed25519 公钥验签（复用 `src/shangmao/security/` 现有验签机制），校验失败 Fail-Closed 拒载；
   - 导入的行业经验卡以只读参考层进入诊断检索/先验提示，**绝不覆写租户本地账本事实、确定性指标口径或老板自建判断规则**。
2. **权益门槛对接**：
   - 按 `reciprocal_license_modes` 契约，权益严格绑定服务端返回的人工采纳数 `server_human_adopted_count`，商贸Bot 本地不得自行按 raw 提交数解锁行业池权益。

### 工作包 2：Phase 2「多维相似性跨区域交叉抽卡」端到端对接（`v1.3.1` YAML 已冻结规则）
1. **商贸Bot 请求侧构造标准化查询特征向量**（绝不携带租户真名或精细 11 维准标识符）：
   - L1–L3 商业与物理卡：携带 `category_l1_code`、`channel_l1_code`、`scale_band_coarse`、`ontology_layer`、`city_tier_3band`、`market_traits` 及物理属性（保质期带 / 温层 / 物流货重比 / 购买决策类型），地域大区 `region_macro` 仅作软加权（最高 `+5` 分），**严禁把同城或同省设为硬过滤门槛**。
   - L4 数据与组织治理卡：按 `erp_family` + `data_completeness_flags` + `order_entry_mode` + `fulfillment_mode` + 五岗位冲突轴进行跨行业高优先匹配（如同样用某一 ERP 出现的“内勤集中代录单”经验可直接跨城跨品类复用）。
2. **接收与展示服务端返回的「7 项抽卡可解释字段」**：
   - 必须完整校验并展示：`match_level`、`normalized_similarity_score`、`matched_dimensions`、`diff_dimensions`、`adaptation_needed`、`forbidden_transfer`、`transfer_status`；
   - 遇到服务端标注温层互斥（如 `frozen_cold_chain` vs `ambient`）、超短保 vs 长保互斥、电商与线下默认禁止静默交叉、或 `forbidden_transfer=true` 时，参谋对话与诊断界面必须显式向老板提示“禁止直套/需人工改造条件”。
3. **强制去来源回显**：服务端与端侧均严守 `forbid_inbound_source_trace_echo=true`，抽卡界面禁止展示知识卡来自哪一家经销商。

### 工作包 3：Claude 二轮复审留存 P2 体验打磨（低风险可顺手做）
1. **中文数字正则误杀控制**：目前 `_RE_SELF_CN_NUM` / `_RE_CARD_CN_NUMERIC` 会拦截日常口语词（如“十分配合”“一家经销商”）。可在不放行任何金额/数量指标前提下，在正则前做常见非量化成语/副词白名单剥离测试并补充单测。
2. **断网幂等重试取回原始脱敏包**：目前同 `preview_sha256` 重试返回 `idempotent_replay=True` 且 `pack=None`。可在 `diag_kb_export_approvals`（新增只读可选列或本地加密导出目录）保存当次确定性脱敏快照，使首次响应丢失后重试可直接拿回相同 JSON 包，或提供 `kb-feedback-pack --export-id <id>` 复读导出文件。
3. **双端 `pack_sha256` 规范字段完全对齐**：商贸Bot 与知识库侧计算 canonical pack 哈希时统一是否纳入 `target_kb_endpoint`，使两库对同一脱敏包的主哈希完全一致便于跨端对账。

### 工作包 4：Phase 3 远期行业基准分位数边界（未达门槛严禁编码上线）
- 严格遵循 `phase_3_benchmark_draft_rules`：同一分桶内独立实控主体 UBO 数量 `<5` 严禁输出；`5–10` 家仅允许输出带噪声 `p50`；`>=11` 家独立 UBO 且年度冻结样本成员后方可开放 `p25 / p50 / p75`，且严禁暴露 `min`、`max`、单店值、金额分及精确份额，且所有门禁检验仅返回布尔通过标志。

---

## 三、公开面安全提醒

- 本文档及 `docs/ontology-feedback-contract.md` 均会进入开源公开树检查（`scripts/check_public_surface.py --strict-clean`），严禁写入任何真实客户名称、个人名字、本机绝对路径、服务器地址或非公开脚本路径。
