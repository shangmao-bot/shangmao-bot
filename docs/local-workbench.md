# 将一家公司的来源接入本机工作台

在仓库根目录完成 START_HERE 的启动步骤后，用一个全新临时目录生成虚构的业务文件。以下命令适用于 macOS 或 Linux 终端，默认保留本公司的实例配置。

```sh
DEMO_EXPORT=$(mktemp -d)
python examples/make_demo_source.py "$DEMO_EXPORT/甲" --source csv
python examples/make_demo_source.py "$DEMO_EXPORT/乙" --source xlsx
cp "$DEMO_EXPORT/甲/mapping.yaml" "$SHANGMAO_HOME/connectors/erp-a.yaml"
cp "$DEMO_EXPORT/乙/mapping.yaml" "$SHANGMAO_HOME/connectors/erp-b.yaml"
smb connectors
smb mapping check "$SHANGMAO_HOME/connectors/erp-a.yaml"
smb import "$DEMO_EXPORT/甲" --connector erp-a --tenant sample-a
smb import "$DEMO_EXPORT/乙" --connector erp-b --tenant sample-b
smb import "$DEMO_EXPORT/甲" --connector erp-a --tenant sample-a
```

最后一条会报告「重导」与原批次编号。甲是人民币元的 GB18030 CSV，乙是人民币分、多工作表及二行表头的 XLSX。两套来源分开导入各自的租户。核对原单号、交易单位、基础数量和银行回单后，再接入本公司获准使用的数据副本。模板的 `file` 相对于来源目录；`--table sales_orders` 可要求必须提供某表。每批只覆盖实际导入的表，须对照业务时段确认退货、取消和截止时间是否齐全。

## 企业的本机身份

从终端启动服务的管理员指定租户、账号和岗位。下例只监听本机。密码由管理员输入；浏览器首次点击「登录本机工作台」时输入相同账号和密码。企业单据经数据库行级权限查询。业务员角色由管理员配置客户归属后才能看到对应单据。

```sh
export SMB_LINK_SECRET="$(python -c 'import secrets; print(secrets.token_urlsafe(48))')"
printf '设置本机工作台密码：'
stty -echo; IFS= read -r SMB_LOCAL_PASSWORD; stty echo; printf '\n'
export SMB_LOCAL_PASSWORD
smb serve --local-tenant sample-a --local-user owner --local-role finance --port 8000
```

两个演练租户各自启动一次服务。订单区可按来源中已确认的线路名称筛选（示例为城东线）。库存页筛选商品 `0007`，依据采购实收、出库和可售退回核对净发 75、应存 25、实盘 24；流水单保留调拨与采购退回的原始引用。结算页筛选 `PAYOUT1`，打开页面中的业务、费用及回单编号与来源文件核对。只发布了结算依据时，到账显示待核。缺成本和未分配费用需要分别处理，全部金额以分展示。

企业多用户或企微部署须提供经过真实身份提供方验证的 ASGI 认证中间件，将已认证的外部 UserId 写入 `scope["user"]`，并在 `im_user_bindings` 中维护对应关系。应用数据连接使用 `SMB_DATABASE_URL` 的 `smb_app`，迁移及离线导入使用 `SMB_MIGRATION_DATABASE_URL`。明细链接需要 `SMB_LINK_SECRET`。演示入口只在显式设置 `SMB_DEMO_MODE=1` 且链接带 `demo=1` 时使用固定的合成租户。

## 企业配置怎样跨版本保留

配置优先级为 `--config-dir`、`SHANGMAO_HOME`、当前目录的 `shangmao-instance/`、包内只读模板。在未指定路径且项目内无实例时，`smb init` 默认创建 `~/.shangmao`；以后会在回落到模板前复用这个已初始化的实例。终端会显示具体路径。用 `smb init --config-dir PATH` 选择不同公司目录。

将已确认的映射保存为实例根目录的 `erp_mapping.yaml`，或保存在 `connectors/来源名.yaml`（旧式单文件），或采用规范目录式连接器 `connectors/<连接器ID>/manifest.yaml`（配合 `smb connectors validate` 与 `smb connectors run --dry-run`，详见[连接器底座与自助接入指南](connectors-guide.md)）。默认映射与模板覆盖采购、销退、出入库、盘点、费用及银行回单。只需要把将要导入的表改成自己的文件名及列名。实例的 `pages/*.yaml` 可选 `view: inventory` 或 `view: settlements` 并自定标题；管理岗登录后可通过顶部「本体覆盖度地图」（`/?page=_ontology`）查看动态就绪矩阵、待解挂样本及已启用预置场景。`smb mapping check <映射> --dir <数据目录>` 可同步核对映射列与目录实际存在的文件行数。刷新页面即加载。升级代码后重新运行安装、迁移及 `smb doctor`。再次运行 `smb init` 只补充缺少的文件。manifest 记录初始化模板摘要；发现模板变化时，启动命令提示核对差异。

## 本地货号、箱规及追溯

每个来源映射可添加一段人工已确认的 `catalog`。货号与条码均加引号，保留前导零。相同货号在不同系统中可有不同含义。示例的交易单位是箱，基础单位是瓶。

```yaml
catalog:
  - source_sku: "0001"
    sku: "TEA-01"
    unit: 箱
    base_unit: 瓶
    units_per_trade: 12
    barcode: "0000001"
    evidence: 合成包装单 PACK-01
```

启用该来源的目录后，未确认货号、同码箱规矛盾或数量换算冲突会指出待核的商品。导入同时保留来源货号与确认后的本地 SKU。跨企业公共目录的匹配、别名审核和历史有效期管理见[商品识别方案](../商品识别与业务术语共建方案.md)。

同一笔厂家支持先确认、后抵货款时，在两份来源的费用行映射相同的 `benefit_ref`（已确认的返利凭据行标识）。相同归属金额只计一次，金额冲突需财务核对。原始来源行均保存在各自批次中。

## 经营驾驶舱工作台（`/cockpit`）

在启动本地服务后，可通过 `/cockpit`（或演示模式 `/cockpit?demo=1`）进入面向快消经销商「终端门店 × 业务线路 / 仓库」的 10 视角经营驾驶舱，并与经典工作台（`/`）及 8 个预置场景保持双向入口与完全兼容：

- **L1 核心视角（导入销存店三表即点亮）**：总览（`overview`）、周度看板（`weekly`）、运营（门店&线路 `operations`）、商品（铺货&动销 `products`）、业务员人效（`efficiency`，需 `std_assignments` 且对共管门店严格去重）、数据接入与本体（`data-ontology`，含轻交互挂起回放、规则预演/确认/撤销与 SKU 波动归因）。
- **L2 / L3 进阶视角（按数据就绪度渐进解锁，缺表呈「等待数据接入」降级卡）**：采购与库存健康（`procurement`）、仓配履约与盘点（`fulfillment`）、财务（毛利一/二、冻结差异与应收 `finance`）、费用与投产（`expenses-roi`）。
- **岗位权限与数据库层隔离**：全部 `/api/workbench/*` 请求均在调用者 PostgreSQL `rls_session`（`FORCE ROW LEVEL SECURITY`）内执行；`finance` 与 `expenses-roi` 仅 `boss / finance / admin` 可见；`sales`（业务员）仅可见本人片区内的总览、周度、运营、商品与本人人效，绝不暴露任何成本、毛利、全公司挂起金额或他人业绩；所有单据下钻均走 `/d` 短时单次签名鉴权链接。
- **结构化脱敏密钥持久化与独立备份**：含手机号/证件号样式的业务键经库外 256-bit 密钥（`<SHANGMAO_HOME>/pii_redaction_secret.key`，权限 `0600`，或通过环境变量 `SMB_PII_REDACTION_SECRET` 注入）做不可逆 HMAC 替换。容器或跨机部署时务必持久化挂载 `<SHANGMAO_HOME>`（或固定注入该环境变量），并将该密钥文件与 PostgreSQL 数据库**分开备份**——丢失或更换密钥会导致重导含脱敏业务键的历史单据无法匹配原单号。
