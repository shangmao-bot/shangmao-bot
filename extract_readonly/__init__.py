"""extract_readonly：独立只读导出进程（物理隔离）。

红线：
- 只发 HTTP GET，且只命中白名单查询端点；任何新增/修改/审核/提交接口一律硬拦截。
- 单向落盘：结果写成脱敏 CSV/JSON 到调用方指定目录（仓库之外的 private/snapshots/）。
- src/shangmao/ 与 tests/ 严禁导入本包；本包也不导入 src/shangmao/。
- 本包不持有任何生产账号密码；凭据只以环境变量引用，dry-run 模式完全不需要凭据。
"""
