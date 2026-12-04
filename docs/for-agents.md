# 企业 AI 接入与贡献说明

从仓库根目录的 [START_HERE.md](../START_HERE.md) 接手。先确定使用者想回答的一个经营问题，再列出该企业已授权使用的来源、能覆盖的业务日期和可以回查的明细依据。涉及 ERP 只读拉数、扩展缺失财务/采购/效期板块或现场适配未知新系统时，**优先阅读 [ERP 只读数据拉取、8 表标准契约与 AI 自主适配完全手册](erp-fetch-playbook.md)**（汇总 10 套快消/财务系统 6 大实战范式、4 问分流决策树与 8 表标准字典）及 [舟谱 11 接口规范](../fetchers/zhoupu/API_SPEC.md)。

用合成订单确认程序和映射的行为。企业实际数据由本地取数程序处理。对接新来源时，保留原货号、单号、包装单位、业务状态及原单引用。金额性质或箱规有歧义时，请列出具体候选和需核对的一张原单，由经办人确认对应关系。页面应区分已知、缺失和待核数据；没有银行凭据时，平台已结算的款项仍应显示到账待核。

调用现有查询时，由本地绑定的身份决定可见数据。财务口径和金额计算遵循项目已登记的定义，AI 可以根据工具返回的事实说明变化，并列出仍待核实的原因。

使用连接器底座时：优先运行 `smb connectors list` 与 `smb connectors validate --all` 核对模板（路线 A 通用模板默认 `amount_unit_verified: false`，须经办人核对原单后在实例副本中改为 `true` 并填写 `amount_unit_evidence`），先用 `--dry-run` 检查 `ContractReport` 非 `blocked` 再正式导入；若使用路线 E 本机自助连接器，严禁在对话或命令行中传入密码，应引导经办人在本机终端运行 `smb connectors login <id>`。

使用本体基座时：优先运行 `smb mapping check <映射> --dir <数据目录>` 与 `smb ontology inspect` 判断当前阶段（管理岗可在驾驶舱 `/cockpit` 的「数据接入与本体」标签或 `/?page=_ontology` 查看覆盖度地图），通过 `smb ontology import` 接收 2–4 列管理表格并配合 `replay-quarantine` 解挂，通过 `discover`（含挂起逐行样本与建议规则 ID）/ `preview-rule` / `confirm-rule --evidence <依据>` / `revoke-rule` 做规则级跨源确认，并用 `smb ontology scenario enable` 启用预置场景；严禁绕过模板自行编写自由 SQL 或手写复杂多表 YAML。波动归因必须严格区分已确认事实（`verified_facts`）与待核原因（`unverified_causes`），缺依据时停判并说明缺口。

使用自定义经营模块与 V2.0 工作台时：自定义模块通过 `/api/workbench/modules/*` 声明式投影与 6 门禁编译执行，AI 对话定制经本地 Fail-Closed 脱敏后调用模型且零占数据库连接；V2.0 指标与行动闭环统一走 `configs_v2/` 与 `smb v2` / `/v2`（绝不修改 V1.2 `configs/`），6 项资金安全带与 8 类主数据脏点体检不可静默降级，What-If 沙盘仅限 `boss`/`finance` 并在数据库事务层强锁只读，缺数据或空证一律返回 `insufficient_data` / 待核。交付工作台时可按需给出 `/cockpit`（PC 驾驶舱）、`/cockpit/m`（移动端）、`/v2`（V2.0 决策与核验工作台）与经典 `/` 入口。

执行经营增长机制诊断与自优化回测时：优先阅读 [增长机制与自优化飞轮规范](growth-mechanism-flywheel.md) 与 [机制诊断技能说明](mechanism-diagnosis-skill.md)，围绕门店 × 商品 × 业务三大维度与产品组合、订单、应收应付、可卖未卖四大隐性逻辑域调用 `smb v2 growth-skills` / `diagnose-growth` / `diagnose-mechanism` / `flywheel-demo` 与 `/api/v2/diagnosis/*` 只读接口，严禁模型自行算账、严禁模糊合并未对应记录、严禁未经回测门禁与人工签认自动修改线上规则。

客户进场盘点与自动校正流程，见[进场安装问卷](进场安装问卷_WorkBuddy自动校正版.md)与[自动校正执行手册](WorkBuddy进场自动校正执行手册.md)。

使用高德售点采集与远端云端智脑时（V2.2）：先确认企业是否已完成高德企业开发者认证与商用授权，绝不承诺个人免费 Key 商用；配置见[经销商自助接入高德企业版指南](amap-onboarding-guide.md)（仅通过 `SMB_AMAP_KEY` 环境变量注入，始终先执行 `smb geo doctor` 与 `--dry-run` 预估调用量）。未配置高德或处于离线模式（`pure_on_premise_template_only` / `SMB_ZERO_EGRESS=1`）时，自动降级至纯 ERP 或纯本地确定性清单。

需要共享改进时，使用合成输入说明软件版本、问题、预期结果和实际结果。补丁随附可复验的合成样例，企业原表、凭据、业务单号和内部日志都留在本地。贡献流程见 [CONTRIBUTING.md](../CONTRIBUTING.md)。
