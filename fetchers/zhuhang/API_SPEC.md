# 助航 ERP 只读接口与取数规范（`API_SPEC.md`）

> 本文档面向啄客AI（商贸Bot）开发者与接入 AI，依据 `fetchers/zhuhang/zhuhang_auto_refresh.py` 源码整理，记录登录会话协议、ASP.NET WebForm 回传式查询接口、分页规则、标准表字段映射与踩坑速查。助航为独立部署 ERP，地址由客户配置提供；本文不含任何真实客户地址、账号或业务明细。

## 一、登录与会话协议（`ZhuhangClient`）

1. **基址**：配置 `zhuhang_erp.base_url`（必填，源码默认空串；经 `--host` 或 `SMB_ERP_HOST` 指定），运行前经 `validate_http_url(base_url, allow_http=True)` 校验。
2. **会话载体**：`http.cookiejar.CookieJar` + `urllib` opener，全程复用同一 Cookie 会话；响应按 `utf-8` → `gb18030` 顺序解码。
3. **登录接口**：`POST <base_url>/checklogin.aspx?ajl=1`
   - `Content-Type: application/x-www-form-urlencoded; charset=UTF-8`，`Referer: <base_url>/mainc.aspx`
   - 表单字段：

   | 字段 | 取值 |
   |---|---|
   | `txtUserName` | 配置 `zhuhang_erp.username` |
   | `txtPwd` | 配置 `zhuhang_erp.password` |
   | `txtisIE` / `txtSN` / `txtsoftsn` | 固定空串 |
   | `ispwdcheck` | 固定 `0` |

   - 登录后 CookieJar 为空 → 抛"登录失败：没有拿到登录会话"
4. **主页面确认**：`GET <base_url>/mainc.aspx?lg=<urlencode(username)>`，响应中须包含"退出"或"单位:"，否则抛"登录后未进入主页面（需确认账号密码或是否需要验证码）"。

## 二、响应格式与分页规则

助航查询接口为 WebForm 回传，响应体为「∏ 分隔的元数据前缀 + XML 行集」：

| 项目 | 源码事实 |
|---|---|
| 元数据前缀（`parse_prefix`） | 取 `<?xml` 之前按 `∏` 切分的前 4 段：`page`、`total`、`page_size`、`page_rows`，无法解析记 0 |
| 行集提取（`extract_xml_rows`） | 从 `<?xml` 起截取，还原 `\"`，去掉尾部 `∏...`，用 `ElementTree` 解析，取所有 `.//row` 的属性字典 |
| 分页参数 | 表单字段 `hid_curpage` 从 1 递增，每页间隔 `sleep(0.1)`，上限 `max_pages=500` |
| 终止条件 | 本页无行；或 `len(all_rows) >= total`；或 `page >= ceil(total / page_size)` |
| 重复页熔断 | `page_fingerprint_sha256(rows)` 与前页相同 → 停止并记 `_PAGINATION_WARNINGS` |
| 翻页上限告警 | 达到 500 页仍未抓全 → 记录"可能未抓全（已抓/总数）" |

## 三、只读查询接口清单

| 产出 | 接口路径 | 方法 | 关键表单字段（固定项） | 查询条件字段 |
|---|---|---|---|---|
| `sales.csv`（毛利明细表） | `/WebForm/xxzx/zdycx_ck.aspx?reportid=530005` | `POST` | `ajaxflag=2`、`isf=2`、`selectPX=0`、`SEbtxtmc_KHSDM=""`、`SEsddl_CARGOTYPEID=""`、`MCsddl_CARGOTYPEID="--请选择--"`、`SEbtxtmc_HPBM=""` | `SEtdt_KDRQ_From` / `SEtdt_KDRQ_To`（开单日期范围） |
| `inventory.csv`（商品库存查询） | `/WebForm/CKGL/KCCX.aspx` | `POST` | `ajaxflag=2`、`isf=2`、`seddl_ck=""`、`seddl_lb=""`、`seddl_kgkcsl="0"`、`seddl_cppp=""`、`seddl_ltfs=""`、`sebtxt_hpbm=""`、`sebtxt_gysdm=""`、`serad_SLGS="0"`、`sechk_XSZFCP="1"`、`sebtxt_hpmc=""`、`sebtxtmc_gysdm=""` | 无日期条件，实时账面库存 |
| `stores.csv`（客户商资料） | `/webform/public/searchbill.aspx?mbmc=WLDWZL006` | `POST` | `ajaxflag=2`、`isf=1`、`SEtxt_WLDWBH=""`、`SEbtxtmc_ZDDM=""`、`SEbddl_DWXZ=""`、`MCbddl_DWXZ="--全部--"`、`SEtxt_DWQC=""`、`SEbddl_YWYDM=""`、`MCbddl_YWYDM="--全部--"`、`SEbddl_JGZ=""`、`MCbddl_JGZ="--全部--"`、`SEbddl_YFJSBZ=""`、`MCbddl_YFJSBZ="--全部--"`、`SEbddl_CXYDM=""`、`MCbddl_CXYDM="--全部--"`、`hid_filterlist=""` | `SEtxt_LXR`、`SEtxt_SHDH` 传空（不按联系人/电话查） |

所有请求均为只读查询；抓取顺序固定为 库存 → 销售 → 客户。

## 四、标准表字段映射

| 标准列 | 销售（毛利明细 XML 属性） | 库存（库存查询 XML 属性） | 客户（客户商资料 XML 属性） |
|---|---|---|---|
| `order_id` / `store_id` / `sku_id` | `a_CKDH1` / `wldwbh_a_KHSDM2` / `hpzlhpbh_HPBM3` | `hpbh`（回落 `k_hpbm`）→ `sku_id` | `WLDWBH2`（回落 `WLDWDM1`）→ `store_id` |
| `order_date` | `a_KDRQ0`（`to_ymd` 取前 10 位，`/` 转 `-`） | — | — |
| `store_name` / `sku_name` | `a_KHSDM2` / `b_HPBM3` | `hpmc` | `DWQC5` |
| `category` / `brand` | `h_CARGOTYPEID4` / 由库存按 `hpbh`→`cppp` 建索引回填 | `cargotype`（回落 `cargotypedl`）/ `cppp` | — |
| `quantity` / `unit_price` / `cost_price` | `b_CKSL7` / `b_HSDJ8` / `b_CBDJ10` | `kcsl` → `quantity`、`hscksj2` → `unit_cost` | — |
| `amount` / `cost_amount` / `gross_profit` | `b_HSJE9` / `b_CBJE11` / `x_ZDY_ML2`（保留 2 位） | `hscksj2kcje` → `total_value`（2 位） | — |
| `store_type` / `tier` / `salesperson` | — | `warehouse` | `DWXZ4` / `JGZ9` / `YWYDM6` |
| 固定值 | `bill_from="助航ERP-毛利明细表"`、`origin_order_no=a_CKDH1`；`contact_name`/`contact_tel`、`salesman_*`、`area_*`、`return_*` 等留空 | `expiry_date`、`last_sale_date`、`avg_daily_sales`、`days_of_stock` 留空 | `area`、`monthly_target` 留空 |

- **三态数字**（`_opt_num`）：缺值或不可解析返回空串（待核），显式 `0` 保留为 `"0"`，严禁把缺失成本捏造为 0。
- **库存金额回落**：`hscksj2kcje` 缺失且数量、成本均存在时，`total_value = kcsl × hscksj2`。
- **客户去重**：按 `(store_id, store_name)` 去重，两者皆空的行丢弃。

## 五、契约检查与隐私

1. **契约状态**：标准表为空、关键字段全空或任一原始表 0 行 → `blocked`（仅 `data_governance_only`）；关键字段覆盖不完整或有翻页告警 → `warn_limited`；否则 `pass`（`sales_analysis`、`inventory_analysis`、`store_analysis`、`confidence_labeled_advice`）。
2. **口径声明**（`counting_basis`）：销售额与毛利沿用毛利明细表口径，缺退货/红冲口径时不得称为完整净销售；库存为系统账面库存，未确认盘点前不得声称库存平衡准确。
3. **PII 脱敏**（`redact_store_raw`）：客户资料原始响应落 raw 前，把键名含 `SHDZ`、`DWDZ`、`LXR`、`SHDH`、`PHONE`、`TEL`、`LXDH`、`SJHM` 的字段值清空。
4. **产物**：`sales.csv`、`inventory.csv`、`stores.csv`（`utf-8-sig`）；`raw/zhuhang_sales_raw.json`、`raw/zhuhang_inventory_raw.json`、`raw/zhuhang_stores_raw.json`（已脱敏）；`reports/zhuhang_refresh_summary.json`、`reports/zhuhang_contract_check.json`、`reports/zhuhang_refresh.log`、`.last_refresh`。

## 六、命令行与避坑速查

| 参数 | 说明 |
|---|---|
| `--config` | 配置文件路径，默认 `<DEALER_DATA_DIR>/config.json` |
| `--out-dir` | 输出目录，覆盖 `DEALER_DATA_DIR` |
| `--days` | 回推天数，默认取配置 `fetch_days`（缺省 30） |
| `--start` / `--end` | 日期范围（`YYYY-MM-DD`），优先于 `--days` |
| `--dry-run` | 只验证抓取与契约，不写 CSV 与 raw，退出码 0 |

1. `data_source` 必须为 `zhuhang_erp`，且配置须含 `zhuhang_erp.username`/`password`。
2. 任一环节异常时记录"刷新失败"日志后原样抛出，不会写出半截标准表。
3. `extract_xml_rows` 支持 `last_detailsplit` 参数取最后一个 `detailsplit∏` 段，当前三个查询均未启用。
4. 日期字段统一经 `to_ymd` 规范化为 `YYYY-MM-DD`。
