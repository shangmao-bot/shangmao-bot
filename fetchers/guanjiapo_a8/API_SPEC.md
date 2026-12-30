# 管家婆 A8 数据包导入规范（`API_SPEC.md`）

> 本文档面向啄客AI（商贸Bot）开发者与接入 AI，依据 `fetchers/guanjiapo_a8/import_guanjia_a8_feed.py` 源码整理。**管家婆 A8 接入没有任何在线 HTTP 接口**：数据由客户内网侧导出为离线数据包（`.zip` 或已解压目录），本脚本只做安全校验与归一化导入。本文不含任何真实客户名称、密钥或内网地址。

## 一、总体流程

| 步骤 | 函数 | 源码事实 |
|---|---|---|
| 1. 定位输入 | `main` / `import_feed` | `--file` 必填；文件不存在直接失败（退出码 1） |
| 2. 解压 | `safe_extract_zip` | 仅当后缀为 `.zip` 时解压到临时目录 `guanjia_a8_feed_*`；目录输入直接使用；其他类型报"只支持 .zip 数据包或已解压目录" |
| 3. 定位数据根 | `find_feed_root` | 在输入根及其全部子目录中，找同时含 `sales.csv`、`inventory.csv`、`stores.csv` 的目录；多个候选时优先含 `manifest.json` 者 |
| 4. 校验清单 | `manifest.json` | 可选；非法 JSON 失败；`package_type` 非空时须为 `guanjia_a8_lobster_feed` 或 `guanjia_a8_feed` |
| 5. 校验 CSV | `validate_csv` | 三表以 `utf-8-sig` 读取，须有表头，并统计行数 |
| 6. 预检或落盘 | `import_feed` | `--dry-run` 只打印三表行数；否则备份旧文件后复制并归档原始包 |

## 二、输入数据包约定

| 项目 | 约定 |
|---|---|
| 必需文件 | `sales.csv`、`inventory.csv`、`stores.csv`（常量 `REQUIRED_FILES`） |
| 可选文件 | `manifest.json`；`raw/` 子目录（原样归档） |
| `manifest.json` 读取字段 | `package_type`、`account_name`、`account_code`、`date_range`、`version` |
| 编码 | CSV 以 `utf-8-sig`（带 BOM）读取 |
| 支持类型 | `.zip` 文件或已解压目录 |

## 三、安全校验规则（`safe_extract_zip`）

| 规则 | 阈值 / 判定 | 失败提示 |
|---|---|---|
| 文件数上限 | `MAX_ZIP_FILES = 5000` | zip 内文件数超过上限 |
| 单文件解压体积 | `MAX_ZIP_UNCOMPRESSED_BYTES = 500 MB` | zip 单文件解压体积超限 |
| 解压总体积 | 流式按 64 KiB 块累计，超过 500 MB | zip 解压总大小超过上限 |
| 符号链接 | `external_attr >> 16` 满足 `S_ISLNK` | zip 内包含不允许的符号链接 |
| 路径穿越 | 解析后目标不在临时目录内 | zip 内路径不安全 |
| 损坏包 | `zipfile.BadZipFile` | zip 损坏或格式不对 |

任一规则触发均 `fail()`，退出码 1，临时目录由 `TemporaryDirectory` 自动清理。

## 四、落盘行为

| 目标路径 | 行为 |
|---|---|
| `<DATA_DIR>/sales.csv`、`inventory.csv`、`stores.csv` | 已存在时先复制为 `<名称>.bak.<YYYYMMDD_HHMMSS>`，再用数据包内文件覆盖 |
| `<DATA_DIR>/raw/guanjia_a8/<stamp>/` | 归档原始输入：`.zip` 复制原文件；目录输入复制为 `feed/`；数据根含 `raw/` 时复制为 `raw/`；`manifest.json` 存在时一并复制 |
| `<DATA_DIR>/config.json` | 合并写入 `data_source="file"`、`guanjia_a8_last_imported_at`；有清单时追加 `guanjia_a8.{account_name, account_code, date_range, feed_version}`，经 `write_secure_json` 原子 `0600` 写入；`SMB_SKIP_CONFIG_WRITE=1` 时跳过 |

`DATA_DIR` 默认取环境变量 `DEALER_DATA_DIR`（缺省 `~/.dealer-data`），可被 `--out-dir` 覆盖。

## 五、命令行

| 参数 | 必填 | 说明 |
|---|---|---|
| `--file` | 是 | 管家婆 A8 数据包 `.zip` 或已解压目录 |
| `--out-dir` | 否 | 输出目录，默认读 `DEALER_DATA_DIR` |
| `--dry-run` | 否 | 仅校验结构与安全规则，不写入任何目录 |

退出码：成功 0；任何校验失败 1。

## 六、与共享层的依赖及边界

- 仅依赖 `fetchers/_shared/readonly_guard.write_secure_json`，不发起任何网络请求，不使用 `assert_readonly_request`。
- 本脚本**不做字段映射、去重、契约检查或 PII 脱敏**，三表内容原样进入 `DATA_DIR`；字段口径由数据包生成侧（客户内网导出工具）负责，下游以标准 `sales/inventory/stores` 契约解读。
- 标准 CSV 中的客户名、联系人等敏感列是否脱敏，取决于数据包本身；导入前应确认数据包来源合规。

## 七、避坑速查

1. 数据包嵌套多层的，只要某一层目录同时含三表即可被识别；若多个目录都满足，以含 `manifest.json` 的为准。
2. `manifest.json` 的 `package_type` 留空时跳过类型校验，非空且不在白名单内才失败。
3. 旧标准表不会删除，只生成带时间戳的 `.bak.*`；回滚时手动改回文件名。
4. `--dry-run` 同样会完整解压并执行全部安全校验，但不触碰 `DATA_DIR`。
5. 空表（仅表头）视为合法，行数计 0；是否阻断由下游契约检查决定。
