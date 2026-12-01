"""商贸Bot 声明式动态经营模块子系统（WO-45 / WO-46）。

架构原则（09 号方案 V0.2）：
- 数据抓取、对账口径与权限底座写死，模块层仅允许对既有已审计 query_* 做只读投影；
- 四档字段敏感度（PUBLIC / STAFF / SCM_COST / FIN_COST）+ 6 道确定性编译门禁；
- 每次数据读取与回滚操作均按当前最新目录与访问者岗位实时复核。
"""

from __future__ import annotations
