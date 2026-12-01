# 商贸Bot

商贸公司可以将本项目下载到本机，用自己的 AI 接入获授权的数据，构建经营工作台。第一次打开项目请读 [START_HERE.md](START_HERE.md)，选择一笔能回查到原单的收货、销售或库存业务开始核对。

项目使用 Python 和 PostgreSQL。经营事实按来源单号、商品、包装单位和业务日期核对。订单、销售实发、销退、费用核销和银行到账有各自的凭据；某项证据缺失时，保留该项待核状态。企业资料由本地实例保管，公开问题单和代码贡献只使用合成样例。

商品和包装的对应方法见[商品识别与业务术语](商品识别与业务术语共建方案.md)，经营定义见[取数口径](经营事实与取数口径_V0.1.md)。提交问题或合并请求前请阅读[贡献约定](CONTRIBUTING.md)。

## 六大核心能力（V2.1 开源自装完整首发版）

- **单机多账号分权、局域网与外网手机扫码**：开箱 `/setup` 建老板账号，后台按 `boss`/`admin`/`finance`/`ops`/`scm`/`sales` 六岗开号并由 PostgreSQL `FORCE RLS` 强制隔离（业务员仅见本人门店且零成本/毛利列权限，离职停用秒踢下线）；支持 `smb serve --lan` 受保护局域网模式、离线 SVG 二维码与 60 秒一次性免输密手机扫码，配套 [3 分钟外网穿透指南](docs/remote-access-guide.md)。
- **签名看板包免重启热更新与核心安全升级**：内置 Ed25519 数字签名校验与 6 道安全门禁编译，后台「📦 看板更新」一键在线/离线热安装官方行业看板包并支持任意版本原子回滚；核心主程序提供 `smb update check/apply`（验签 + 自动 `pg_dump` 备份 + 迁移自检 + 失败回滚指引）。
- **WorkBuddy / AI 工作台只读 MCP 直连 & 三平台群早晚报**：内置 `smb mcp-serve`（`stdio` 与 `streamable-http` Bearer 鉴权）暴露 9 个确定性只读经营工具，员工在「🤖 AI工作台」自助发钥并复制 3 行配置即可直连查数（模型永不算账，详见 [WorkBuddy MCP 指南](docs/workbuddy-mcp-guide.md)）；支持零公网门槛的企微/飞书/钉钉群机器人早晚报定时推送（严格官方域名防 SSRF + 业务群二次防泄密扫雷）。
- **连接器底座与自助接入层**：提供统一连接器清单契约、标准契约报告（`ContractReport`）、《财务批次对账签收单》与 `--dry-run` 门禁，内置通用 L1/L3 与舟谱/勤策/拉卡拉离线只读适配器（路线 A），以及基于 `mcp` SDK 的本机自助只读 MCP 参考样板（路线 E，密码仅驻内存、令牌写入受控 `token_cache/`、验证码只阻断不绕过），详见 [连接器接入指南](docs/connectors-guide.md) 与 [三系统接入手册](docs/vendor-onboarding.md)。
- **商贸本体基座（L1–L3 渐进接入）**：
  - 只接“销售、库存、门店”三张表即可起步；未确认货号或箱规的行级记录进入待归属挂起区，不污染已确认指标。
  - 用 `python examples/make_ontology_trial.py <目录>` 生成纯合成试装数据包，并通过 `smb mapping check`、`smb import --quarantine-unresolved`、`smb ontology inspect / import / replay-quarantine / discover / confirm-rule / lint` 跑通跨源关联与波动归因。
- **多端统一经营驾驶舱与 V2.0 业财闭环**：打通 `/`、`/cockpit`（PC 十视角 + 积木/AI 自定义模块）、`/m`（单手手机版，手机登录自动分流）与 `/v2`（今日要办 A/B/C 核验、L1 三因子毛利瀑布、凭证守恒与自担 ROI、三级倒挂与返利三本账、临期分级清库、6 项资金安全带、8 类主数据脏点、只读历史 What-If 沙盘）四套零外链工作台，离线 Apache ECharts 6.1.0，全链路维持 `NULL ≠ 0` 三态口径，详见 [V2.1 发布说明](docs/RELEASE_NOTES_v2.1.md)。

## 开源许可证（AGPL-3.0-only）

本项目源代码采用 **GNU Affero General Public License v3.0 only（AGPL-3.0-only）** 开源发布，完整条款见 [LICENSE](LICENSE)，版权与第三方开源组件归属见 [NOTICE](NOTICE)。

- **自用与商用**：企业可自由下载、部署到自有服务器、按需定制并在内部经营中免费使用。
- **网络交互源码义务（AGPL v3 第 13 条）**：若您修改本项目并向用户提供网络交互访问，须向所有交互用户显著提供免费获取该修改版对应源码的途径。四套工作台页脚默认展示 AGPL-3.0 源码链接，可通过环境变量 `SMB_SOURCE_URL` 配置为您维护的源码仓库地址。
- **安全与社区规范**：安全漏洞请按 [SECURITY.md](SECURITY.md) 私密上报；社区协作请遵守 [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md) 与 [CONTRIBUTING.md](CONTRIBUTING.md)；版本变更见 [CHANGELOG.md](CHANGELOG.md)。
