# 连接器底座与自助接入指南

本文面向使用经销商AI参谋的企业经办人、实施 AI 与开源社区贡献者，说明如何规范配置、校验、试跑和接入数据源。

> 仓库内置示例与模板均基于纯通用口径和合成数据。企业真实导出表、账号、令牌与本地配置必须留在企业本机受控实例目录内，严禁提交至公共仓库。

---

## 一、三种接入形态与 Manifest 契约

每个规范连接器位于 `configs/connectors/<connector_id>/`（或企业实例目录下的 `connectors/<connector_id>/`），包含一份 `manifest.yaml`：

| 路线 | `mode` | 适用场景 | 核心要求 |
|---|---|---|---|
| **路线 A** | `file_import` | 进销存/平台后台导出 CSV / XLSX | 声明同目录 `mapping.yaml`，明确元/分单位并核实 |
| **路线 E** | `local_mcp` | 经销商本机自助只读 MCP 连接器 | 本机终端带外登录、令牌落 `token_cache/`、限页限速 |
| **路线 B** | `readonly_api` | 只读接口清单声明与校验 | 必须显式声明 `allowed_hosts`（禁通配符 `*`）；实际取数须走独立只读导出进程 |

所有 Manifest 强制 `read_only: true`，禁止声明写操作能力，且禁止在 `entrypoint.command` 中出现 `--password`、`--token`、`--secret` 或 `{password}` 等明文占位符。

### 常用命令

```sh
# 列出当前实例发现的全部连接器（兼容旧式 connectors/*.yaml）
smb connectors list

# 校验单个或全部 Manifest（file_import 会同步联检关联 mapping.yaml）
smb connectors validate --all

# 试跑连接器（只读并输出标准契约报告，绝不写入数据库）
smb connectors run generic-l1-erp --tenant my-company --dir ./export_dir --dry-run

# 正式导入（配合 --quarantine-unresolved 将未确认货号/客户隔离至挂起区）
smb connectors run generic-l1-erp --tenant my-company --dir ./export_dir --quarantine-unresolved
```

> 说明：新增内置连接器模板会改变仓库的 `template_digest()`，已有企业实例在升级后首次启动会提示“模板已更新”，属正常提示，核对差异后按需使用即可。

---

## 二、标准契约报告与门禁（Fail-Closed）

每次 `smb connectors run` 或 `smb import --connector <目录式连接器>` 都会产出标准契约报告（`ContractReport`），包含：

- `contract_status`：`passed`、`passed_with_quarantine` 或 `blocked`。**任何 `blocked` 状态严禁写入标准表或进入经营结论**。
- `blocking_errors`：阻断原因列表（例如缺少必需表、必需表仅表头 0 行、金额单位未核实、孤儿明细行、编码列出现 `.0` 数值化污染）。
- `row_counts`、`missing_fields`、`field_coverage`：各表行数与必需列覆盖率。
- `amount_unit_verified` 与 `amount_units_by_table`：含金额列的表必须由经办人核实单位（元/分）。
- `header_line_relations`：单据头表与明细行表的数量对照及孤儿行检测，避免把明细行数当作订单数。
- `no_numeric_coercion_detected`：启发式检测标志，提示是否发现 `.0` 或科学计数法数值化污染；**导出源表时仍须将单号、商品编码、客户编码设为文本格式以保留前导零**。
- `quarantine_summary`：仅在非 `--dry-run` 实跑写库后回填挂起行数与原因分布（`--dry-run` 时为 `null`）。

---

## 三、路线 A：通用 L1 与 L3 文件模板

仓库在 `configs/connectors/` 下提供开箱即用的通用模板与三家厂商内置适配器（详细操作与 WorkBuddy 接入提示词见[三系统经销商接入手册](vendor-onboarding.md)）：

1. `configs/connectors/generic-l1-erp/`：通用 L1 进销存导出模板（客户、商品、仓库、销售订单头/行、库存快照，选配出库与退货）。
2. `configs/connectors/generic-l3-settlement/`：通用 L3 平台结算、费用扣减与银行回单模板（保留 `settlement_doc_no` 与 `benefit_ref` 追溯，缺银行回单时严格标记“到账待核”）。
3. `configs/connectors/zhoupu-erp/`：舟谱云管家适配器（分页去重、待财务确认分离、售后覆盖与零退货区分、库存快照）。
4. `configs/connectors/qince-sfa/`：勤策 SFA 适配器（直营订单单头订货额、发货单无 SKU 保留粒度、月报汇总、团队日报与拜访去重留痕）。
5. `configs/connectors/lakala-yunzhanggui/`：拉卡拉适配器（区分云收银库存/出库与云掌柜 B2B 分页订单/退款/分元换算/无仓交接证据）。

**安全默认**：文件导入连接器默认 `amount_unit_verified: false`。直接使用模板实跑会被契约门禁安全阻断。企业实施时应先用 `smb init` 初始化实例目录，核对原单金额单位后，通过 `smb connectors configure <连接器> --verify-unit "<核实依据>"` 在**企业实例副本**激活并填写依据。

---

## 四、路线 E：本机自助只读 MCP 连接器演练

`local-mcp-readonly-demo` 基于 `mcp` SDK（`MCPServer` / `stdio`）示范路线 E 的安全做法：

1. **密码零进聊天记录与命令行**：任何 MCP 工具均不接受密码或密钥参数；登录仅在本机终端带外执行：
   ```sh
   smb connectors login local-mcp-readonly-demo --account demo-owner
   ```
   密码仅在内存中用于换取短时令牌后即销毁，不会落盘或打印。
2. **受控令牌缓存**：令牌写入 `<instance>/token_cache/<connector_id>.json`（目录权限 `0700`、文件权限 `0600`、带 `expires_at` 有效期），且 `token_cache/` 默认被 `.gitignore` 与公开面扫描拦截。
3. **验证码只阻断不绕过**：遇到验证码或滑块挑战时立即返回阻断错误，交由经办人在本机手动完成验证。
4. **一键本地演练**：
   ```sh
   python examples/demo_local_mcp_connector.py --dry-run
   python examples/demo_local_mcp_connector.py --simulate-captcha --non-interactive
   ```
