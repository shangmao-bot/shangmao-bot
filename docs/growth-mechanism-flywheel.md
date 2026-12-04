# 经销商三维增长管理思想与自优化诊断飞轮（Growth Mechanism OS）

> **致所有 AI 助手（Claude Code / WorkBuddy / Codex / Antigravity）与产品研发人员**：
> 「有货但没卖动」只是机制诊断的第一个切片，不是终点。本文件定义面向快消经销商的**完整增长管理思想、隐性业务逻辑图谱与五步自优化飞轮**——所有经营诊断技能、看板预警、回测评测与跨项目能力建设均遵循同一套契约。

---

## 一、核心管理思想：从「看表报数」升级到「抓隐性机制驱动增长」

传统 ERP 报表和普通 BI 看板只看单一维度的表象数字（例如“某门店掉单”“某业务员本月增长 30%”“某商品库存偏高”），但快消经销商的真实增长瓶颈与利润黑洞，几乎全藏在**跨表、跨环节的隐性因果机制**里：

### 1. 三大核心经营维度 × 四大隐性逻辑高矿区

| 维度 / 领域 | 表象（普通看板看到的） | 背后的隐性逻辑（必须跨表串联才看得穿） | 错误动作（没抓机制） | 正确动作（抓住机制） |
|---|---|---|---|---|
| **产品组合**（商品 × 门店） | 门店有进货、单品销量看着不差 | 进了低毛利引流品，但配套高毛利主品断档；或同组合中关键规格缺货拖垮整组复购 | 只盯总销售额点赞 | 核对同店组合配比与标杆差，定向补齐高贡献配套规格 |
| **订单与履约**（门店 × 业务 × 订单） | 活跃门店超期未下单，看似流失 | 可能是**超期欠款被锁单**、**近期大额破损退货未闭环**、或**上月底被压货尚在消化期**（假流失） | 一律让业务员降价催单 | 按门店把订单 + 应收 + 退货 + 历史单量连起来分诊，先解真阻断或先不处理 |
| **应收应付**（业务 × 门店 × 财务） | 某片区/某客户本月开单暴涨 | 可能是业务员靠**超授信/放宽账期赊销冲量**，或月底冲返利坎级压货，回款严重滞后、次月退货抬头 | 误把虚假繁荣当标杆奖励 | 串联订单增幅 + 应收跳档 + 回款率 + 退货率，先锁授信与回款条件 |
| **可卖未卖**（门店 × 商品 × 业务） | 货架有货不动销，或大仓有货但不少活跃店没进 | 两类隐性断点：① **终端转化断链**（有货但扫码菜单不可点/露出差/溢价高）；② **结构性铺货空白**（同业态标杆店热销且大仓有现货，但活跃合作店从未铺过） | 盲目清库、调价或全网乱铺 | 先查最低成本断点（入口 vs 露出/价签 vs 业态/冷柜适配与授信闸门） |

### 2. 四条不可妥协的增长杠杆与诊断铁律

1. **先定增长决定，再画最短业务链**：每一个技能都必须先回答“要改变老板哪一个具体经营决定”（增量 / 增利 / 控现金 / 增效），再把涉及的表串成 3–5 环最短机制链。
2. **可靠标识跨表对齐，严禁模糊拉郎配**：只认已核对的门店编码（`v_canonical_customers` / `ont_external_id_links`）与商品规格映射（`std_products` / `ont_product_packs` / `ont_product_source_maps` / `gtin`）；无法对应的记录单列进 `unmapped_records`，绝不凭名称或时间相近强行合并。
3. **竞争假设 + 证伪 + 单一优先动作（允许「先不处理」）**：确定性 SQL/Decimal 算清所有数字（`NULL ≠ 0`），列出 2–3 个导向不同动作的竞争解释并写明证实期待与证伪条件，每案只给老板一个成本最低的优先动作；证据不足给待核与临时判断，无改判依据允许输出「先不处理」。
4. **严格只读，零自动写回**：诊断链路强制 PostgreSQL `transaction_read_only=on` 与 `FORCE ROW LEVEL SECURITY`；严禁自动改账、停发、调价、联系客户或静默修改生产规则。

---

## 二、已落盘的四项可复用机制诊断技能矩阵

全部技能配置位于 `configs_v2/diagnosis_skills/`，统一由 `src/shangmao/diagnosis/` 执行并输出固定五段报告：

| 技能 ID | 业务名称 | 覆盖维度 | 隐性逻辑矿区 | 当前数据就绪度 |
|---|---|---|---|---|
| `stocked_not_selling` | 有货但没卖动 | 门店 × 商品 | 可卖未卖 · 终端转化断链 | ERP + 终端菜单/POS 快照（当前缺终端实数，模拟已验证） |
| `sellable_not_sold_whitespace` | 同业态可卖未卖组合空白 | 门店 × 商品 × 业务 | 产品组合 × 可卖未卖 × 应收安全闸 | **直接复用现有 ERP 真实表即可运行** |
| `apparent_churn_hidden_blocker` | 门店假流失隐性阻断排查 | 客 × 人 × 财 | 订单 × 应收 × 退货 × 压货消化 | **直接复用现有 ERP 真实表即可运行** |
| `sales_org_incentive_supply_diag` | 业务员换人、拜访开单断档与高应收主动控供排查 | 人 × 客 × 财 | 归属变动 × 开单节奏 × 高应收压力 × 同业务员客户对照 | **直接复用现有 ERP 真实表即可运行（仅管理/财务/运营/供应链）** |
| `credit_fueled_growth_or_stuffing` | 赊销虚假繁荣与压货透支诊断 | 财 × 客 × 货 | 订单 × 应收应付 × 退货 × 产品组合 | **直接复用现有 ERP 真实表即可运行（仅管理/财务/运营/供应链）** |

> **四层元思考调度与老板主权双路径（`src/shangmao/diagnosis/meta_thinking.py`）**：
> - 先定性问题与对象 → 跑确定性 ERP 排噪层（一次性大单尖峰 + 同片区/租户参照门店大盘基线对照 + 统计断档，显式披露天气/节假外源盲区）→ 按定性动态调度 **1～3 个**适配技能沿 `客×货×人×财×场×外` 六维交叉取证；
> - 遇到「保现金控风险 vs 放货抢增长」重大价值冲突时（高应收诱发业务员主动控供、欠款锁单假流失、超授信可卖未卖扩品、赊销/压货冲返利坎级），绝不暗中写死保守或激进偏好，强制并列输出精炼 **防守/保现金 vs 进攻/抢增长** 双路径（动作、利、代、前提与止损红线，附当季 `business_posture` 参考）交由老板拍板权重。
> - **多入口无缝打通**：已同时接入 **啄客AI 工作台主对话框**（`POST /api/workbench/advisor/chat` 意图 `growth_meta_diagnosis`，强制纯本地只读零外发）、**只读 MCP 工具箱第 10 号工具**（`run_growth_meta_diagnosis`）、**V2 独立 API**（`POST /api/v2/diagnosis/meta-think`）与 **CLI**（`smb v2 meta-diagnose`）。
> - **双层自优化飞轮**：除既有内环五步调优外，外环 `synthesize_tool_incubation_proposals` 兼容**英文代号与中文盲区短语**聚类，高频未覆盖盲区自动生成脱敏锁审的 `ToolIncubationProposal`（`status="pending_human_promotion"`, `auto_applied=False`），须经离线回测与人工签认方可上架。

---

## 三、五步可审计「自学习 · 自迭代 · 自优化」飞轮

飞轮由 `src/shangmao/diagnosis/flywheel.py` 提供确定性工程闭环，**绝不允许 AI 跳过门禁自动修改线上规则**：

```text
  [1] 机制诊断 & 留痕快照 (DiagnosisSnapshot)
        │  记录当时机制签名、确定性证据指纹、故障点与唯一优先动作
        ▼
  [2] 行动执行 & 一线三态反馈 (FeedbackRecord)
        │  采纳执行(adopted) / 人工改判纠偏(reclassified) / 忽略填因(dismissed)
        │  + T+7 / T+14 / T+30 实绩结果回填 (improved / no_change / false_positive)
        ▼
  [3] 严格时间切分历史回测 (run_time_split_backtest / eval_v2.rolling_backtest)
        │  统一防泄露内核：observation_date <= cutoff_date < outcome_date + embargo + 不重叠折
        │  支持单品/门店双口径、三态成本门禁、结构断点(regime_break)熔断与 ERP 历史滚动对照
        ▼
  [4] 候选学习包提炼 (synthesize_candidate_learning / load_candidate_algorithm_proposals)
        │  从误判反例、实绩真案或脱敏多店候选提案生成待审学习包（hypothesis_only，零自动改生产）
        ▼
  [5] 四道硬门禁 & 人工签认晋级 (evaluate_promotion_gate)
        │  门禁1: 回测样本达标且指标不退化（缺样本或结构断点一律返回 insufficient_data）
        │  门禁2: 既有回归样例 100% 零破坏
        │  门禁3: 只读 / 防覆写 / Verifier 2.0 / 零废话 / 岗位隔离零违规
        │  门禁4: 老板或负责人显式签认(approved_by)，写入版本与回滚锚点
        └───▶ 晋级生效，反哺下一轮 [1] 机制诊断
```

---

## 四、跨项目落盘与复用约定

1. **在啄客AI（商贸Bot）内**：
   - 命令行：`uv run smb v2 growth-skills`、`uv run smb v2 diagnose-growth`（含 `people-supply` 与 `--posture`）、`uv run smb v2 meta-diagnose`、`uv run smb v2 flywheel-run`、`uv run smb v2 evolution-card`、`uv run smb v2 proposal-approve`、`uv run smb v2 policy-rollback`、`uv run smb v2 kb-sync-pack`、`uv run smb v2 diagnose-mechanism`、`uv run smb v2 diagnose-benchmark`、`uv run smb v2 flywheel-demo`、`uv run smb v2 candidate-proposals`、`uv run smb v2 rolling-backtest`。
   - API 与对话/MCP 入口：`POST /api/workbench/advisor/chat`（工作台主对话框意图 `growth_meta_diagnosis`）、MCP 只读工具 `run_growth_meta_diagnosis`、`GET /api/v2/diagnosis/skills`、`POST /api/v2/diagnosis/mechanism`、`POST /api/v2/diagnosis/growth`（支持 `record_snapshot=true` 落盘快照）、`POST /api/v2/diagnosis/meta-think`、`POST /api/v2/diagnosis/feedback`（一线三态反馈）、`POST /api/v2/diagnosis/flywheel/run-cycle`（T+7/14/30 实绩回填 + 时间切分回测赛马）、`GET /api/v2/diagnosis/evolution-card`（老板每周进化签认卡）、`POST /api/v2/diagnosis/proposals/{id}/{approve,reject}`、`POST /api/v2/diagnosis/policies/{skill_id}/rollback`（一键回滚）、`GET /api/v2/diagnosis/kb-sync-pack`（脱敏回流知识库母库同步包）与 `POST /api/v2/eval/rolling-backtest`。
   - 定时持续进化调度（`src/shangmao/scheduler/jobs.py` + `runtime.py`，迁移 `0024_diag_flywheel`）：每周一 07:30（Asia/Shanghai）由 `v2_weekly_flywheel` 经 `fn_scheduler_list_flywheel_tenants()` 在 FORCE RLS 隔离下自动跑实绩回填、历史阈值赛马与提案起草，数据库级 `CHECK (auto_applied = FALSE)` 锁死零自动改生产，所有晋级均须老板显式签认且保留一键回滚锚点。
2. **跨项目 / 多 AI 协同落盘原则**：
   - 所有新增行业/经销商分析技能必须先按上述「三维 × 四域」归类，复用同一套五段输出契约与飞轮反馈格式；
   - 跨项目共享的是**方法论、机制签名与脱敏反例框架**，严禁把任一客户的原始账套、真实门店名、价格成本或个人联系方式跨项目传播。
