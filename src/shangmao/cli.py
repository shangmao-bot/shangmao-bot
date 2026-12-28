"""本地经营工作台 CLI 入口（参数注册与薄分发外壳；处理器按域拆至 `shangmao.cli_cmds`）。"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from shangmao.cli_cmds import (
    _requirement_applies,
    _run_connectors_cmd,
    _run_create_shortcut_cmd,
    _run_db_cmd,
    _run_fetch_cmd,
    _run_geo_cmd,
    _run_mapping_or_import_cmd,
    _run_ontology_cmd,
    _run_open_cockpit_cmd,
    _run_serve_cmd,
    _run_setup_security_cmd,
    _run_update_cmd,
    _run_users_cmd,
    _run_v2_cmd,
    _UvicornSigRedactFilter,
    doctor,
)

__all__ = [
    "_UvicornSigRedactFilter",
    "_requirement_applies",
    "doctor",
    "main",
]


def main() -> int:
    parser = argparse.ArgumentParser(prog="smb")
    parser.add_argument("--config-dir", type=Path)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in (
        "init",
        "setup-security",
        "db",
        "doctor",
        "seed-demo",
        "serve",
        "mapping",
        "import",
        "connectors",
        "fetch",
        "ontology",
        "v2",
        "users",
        "open-cockpit",
        "create-shortcut",
        "update",
        "mcp-serve",
        "geo",
    ):
        command = sub.add_parser(name)
        command.add_argument("--config-dir", type=Path, default=argparse.SUPPRESS)
        if name == "setup-security":
            command.add_argument("--pg-host", default=None, help="数据库主机（默认 127.0.0.1）")
            command.add_argument(
                "--pg-port", type=int, default=None, help="数据库端口（默认 5433）"
            )
            command.add_argument("--db-name", default=None, help="数据库名（默认 shangmao）")
            command.add_argument(
                "--compose-project",
                default=None,
                help="Docker Compose 项目名（默认沿用已有或 shangmao-bot）",
            )
            command.add_argument(
                "--rotate",
                action="store_true",
                help="强制轮换已有强口令与签名密钥（默认幂等保留已有强凭据）",
            )
            command.add_argument(
                "--skip-db-alter",
                action="store_true",
                help="仅生成/更新 0600 实例 runtime.env，不连接数据库执行 ALTER ROLE",
            )
            command.add_argument("--json", action="store_true")
        if name == "init":
            command.add_argument(
                "--migrate",
                action="store_true",
                help="初始化配置目录后自动执行数据库迁移至最新版本（等价于 smb db upgrade）",
            )
        if name == "db":
            db_sub = command.add_subparsers(dest="db_command", required=True)
            p_ds = db_sub.add_parser("start")
            p_ds.add_argument(
                "--pg-port",
                type=int,
                default=None,
                help="数据库端口（默认读取 runtime.env 或 5433）",
            )
            p_ds.add_argument("--db-name", default=None, help="数据库名（默认 shangmao）")
            p_ds.add_argument("--json", action="store_true")
            p_dst = db_sub.add_parser("stop")
            p_dst.add_argument("--json", action="store_true")
            p_dss = db_sub.add_parser("status")
            p_dss.add_argument("--pg-port", type=int, default=None)
            p_dss.add_argument("--json", action="store_true")
            p_du = db_sub.add_parser("upgrade")
            p_du.add_argument("--revision", default="head")
            p_dc = db_sub.add_parser("current")
            p_dc.add_argument("--json", action="store_true")
        if name == "mapping":
            command.add_argument("action", choices=["check"])
            command.add_argument("path", type=Path)
            command.add_argument(
                "--dir",
                type=Path,
                dest="source_dir",
                default=None,
                help="可选：核对数据文件是否存在",
            )
        if name == "import":
            command.add_argument("directory", type=Path)
            command.add_argument("--tenant", required=True)
            sources = command.add_mutually_exclusive_group()
            sources.add_argument("--mapping", type=Path)
            sources.add_argument("--connector")
            command.add_argument("--table", action="append", default=[])
            command.add_argument("--source-system", default="default")
            command.add_argument("--quarantine-unresolved", action="store_true")
            command.add_argument("--dry-run", action="store_true")
            command.add_argument(
                "--allow-confirmed-update",
                action="store_true",
                help="允许回补更新未冻结期间已确认订单的行金额/数量并写入审计留痕（默认仅记录差异不静默覆写）",
            )
        if name == "connectors":
            conn_sub = command.add_subparsers(dest="connectors_action", required=False)
            p_clist = conn_sub.add_parser("list")
            p_clist.add_argument("--json", action="store_true")

            p_cval = conn_sub.add_parser("validate")
            p_cval.add_argument("target", nargs="?", help="连接器名称或 manifest.yaml 路径")
            p_cval.add_argument("--all", action="store_true")
            p_cval.add_argument("--json", action="store_true")

            p_crun = conn_sub.add_parser("run")
            p_crun.add_argument("target", help="连接器名称或 manifest.yaml 路径")
            p_crun.add_argument("--tenant", required=True)
            p_crun.add_argument("--dir", type=Path, dest="source_dir", default=None)
            p_crun.add_argument("--dry-run", action="store_true")
            p_crun.add_argument("--quarantine-unresolved", action="store_true")
            p_crun.add_argument("--table", action="append", default=[])
            p_crun.add_argument("--source-system", default=None)
            p_crun.add_argument("--include-unconfirmed-sku", action="store_true")
            p_crun.add_argument(
                "--allow-confirmed-update",
                action="store_true",
                help="允许回补更新未冻结期间已确认订单的行金额/数量并写入审计留痕（默认仅记录差异不静默覆写）",
            )
            p_crun.add_argument("--report-out", type=Path, default=None)
            p_crun.add_argument("--signoff-out", type=Path, default=None)
            p_crun.add_argument("--json", action="store_true")

            p_cinv = conn_sub.add_parser("inventory")
            p_cinv.add_argument(
                "target",
                help="连接器名称（如 zhoupu-erp / qince-sfa / lakala-yunzhanggui）",
            )
            p_cinv.add_argument("--dir", type=Path, dest="source_dir", required=True)
            p_cinv.add_argument("--tenant", default=None)
            p_cinv.add_argument("--json", action="store_true")

            p_clogin = conn_sub.add_parser("login")
            p_clogin.add_argument("target", help="连接器名称或 manifest.yaml 路径")
            p_clogin.add_argument("--account", default="demo-owner")
            p_clogin.add_argument("--ttl", type=int, default=3600)
            p_clogin.add_argument("--simulate-captcha", action="store_true")
            p_clogin.add_argument("--json", action="store_true")

            p_ccfg = conn_sub.add_parser("configure")
            p_ccfg.add_argument(
                "target",
                help="内置连接器名称（如 zhoupu-erp / qince-sfa / lakala-yunzhanggui）",
            )
            p_ccfg.add_argument("--verify-unit", default="", help="经办人确认后的金额单位核实依据")
            p_ccfg.add_argument("--account", default=None, help="已核实账套名称")
            p_ccfg.add_argument("--period-rule", default=None, help="统计业务日/确认日口径说明")
            p_ccfg.add_argument("--status-rule", default=None, help="单据生效状态口径说明")
            p_ccfg.add_argument("--control-total", default=None, help="财务对照控制数来源说明")
            p_ccfg.add_argument("--overwrite", action="store_true")
            p_ccfg.add_argument("--json", action="store_true")
        if name == "fetch":
            command.add_argument("--json", action="store_true")
            fetch_sub = command.add_subparsers(dest="fetch_action", required=False)

            p_flist = fetch_sub.add_parser("list")
            p_flist.add_argument("--json", action="store_true")

            p_flogin = fetch_sub.add_parser("login")
            p_flogin.add_argument(
                "system", help="ERP 系统代号或中文名（如 zhoupu / 舟谱 / lakala）"
            )
            p_flogin.add_argument(
                "--account", default=None, help="登录账号/手机号（密码经 SMB_ERP_PASSWORD 传入）"
            )
            p_flogin.add_argument("--host", default=None, help="可选：自定义系统地址")
            p_flogin.add_argument("--erp-tenant", default=None, help="可选：企业账号（勤策等需要）")
            p_flogin.add_argument("--cid", default=None, help="可选：手动指定舟谱企业 CID")
            p_flogin.add_argument("--uid", default=None, help="可选：手动指定舟谱用户 UID")
            p_flogin.add_argument(
                "--headless", action="store_true", help="优先无头模式（遇滑块自动切可见窗）"
            )
            p_flogin.add_argument(
                "--manual",
                action="store_true",
                help=(
                    "零对话密码与零 F12 模式：优先拉起独立非无痕原生 Edge/Chrome 窗口"
                    "（本机回环 CDP 自动取牌，绝不扫日常 Cookie；失败回退 WebView）由经办人亲自登录"
                ),
            )
            p_flogin.add_argument(
                "--creds-stdin",
                action="store_true",
                help="从标准输入读取 JSON 凭据（避免密码进入 shell history 或命令行参数）",
            )
            p_flogin.add_argument(
                "--token-stdin",
                action="store_true",
                help=(
                    "从标准输入导入在常用浏览器登录舟谱后复制的 14 天 authorization JWT"
                    "（支持原始 JWT / Bearer / Cookie 串 / JSON）"
                ),
            )
            p_flogin.add_argument("--timeout", type=int, default=240, help="登录等待超时秒数")
            p_flogin.add_argument("--json", action="store_true")

            p_frun = fetch_sub.add_parser("run")
            p_frun.add_argument(
                "system", help="ERP 系统代号或中文名（如 zhoupu / 舟谱 / lakala / 中科）"
            )
            p_frun.add_argument("--tenant", default="default", help="本机租户代号（默认 default）")
            p_frun.add_argument("--days", type=int, default=90, help="拉取最近多少天（默认 90 天）")
            p_frun.add_argument("--start-date", default=None, help="起始日期 YYYY-MM-DD")
            p_frun.add_argument("--end-date", default=None, help="结束日期 YYYY-MM-DD")
            p_frun.add_argument(
                "--account",
                default=None,
                help="登录账号/手机号（密码推荐交互输入或 --creds-stdin）",
            )
            p_frun.add_argument("--host", default=None, help="可选：自定义系统地址")
            p_frun.add_argument("--erp-tenant", default=None, help="可选：企业账号（勤策需要）")
            p_frun.add_argument("--cid", default=None, help="可选：舟谱企业 CID")
            p_frun.add_argument("--uid", default=None, help="可选：舟谱用户 UID")
            p_frun.add_argument("--package-path", default=None, help="管家婆 A8 本地数据包路径")
            p_frun.add_argument("--out-dir", type=Path, default=None, help="自定义三表输出目录")
            p_frun.add_argument(
                "--dry-run", action="store_true", help="仅验证连接与接口，不落盘不写库"
            )
            p_frun.add_argument(
                "--no-import", action="store_true", help="仅抓取三表落盘，暂不写入数据库"
            )
            p_frun.add_argument("--force-login", action="store_true", help="强制重新登录换取新令牌")
            p_frun.add_argument(
                "--headless", action="store_true", help="优先无头登录（遇滑块自动切可见窗）"
            )
            p_frun.add_argument(
                "--manual",
                action="store_true",
                help=(
                    "零对话密码与零 F12 模式：优先拉起独立非无痕原生 Edge/Chrome 窗口"
                    "（本机回环 CDP 自动取牌，绝不扫日常 Cookie；失败回退 WebView）由经办人亲自登录"
                ),
            )
            p_frun.add_argument(
                "--creds-stdin",
                action="store_true",
                help="从标准输入读取 JSON 凭据（避免密码进 shell history / argv）",
            )
            p_frun.add_argument(
                "--token-stdin",
                action="store_true",
                help=(
                    "从标准输入导入在常用浏览器登录舟谱后复制的 14 天 authorization JWT"
                    "（支持原始 JWT / Bearer / Cookie 串 / JSON）"
                ),
            )
            p_frun.add_argument(
                "--allow-blocked",
                action="store_true",
                help="显式放行 contract_status=blocked 的抓取产物（仅用于排障核对）",
            )
            p_frun.add_argument(
                "--allow-confirmed-update",
                action="store_true",
                help="允许回补更新未冻结期间已确认订单的行金额/数量并写入审计留痕（默认仅记录差异不静默覆写）",
            )
            p_frun.add_argument("--json", action="store_true")

            p_fimp = fetch_sub.add_parser("import-bundle")
            p_fimp.add_argument("system", help="来源 ERP 系统代号或中文名")
            p_fimp.add_argument("--tenant", default="default", help="本机租户代号")
            p_fimp.add_argument(
                "--dir", type=Path, dest="bundle_dir", required=True, help="含三表 CSV 的目录"
            )
            p_fimp.add_argument("--dry-run", action="store_true")
            p_fimp.add_argument(
                "--trial-code",
                help="仅限双汇 shys --dry-run。用本月核对时的试算码查看销退，不连接数据库。",
            )
            p_fimp.add_argument(
                "--evidence-out",
                type=Path,
                help=(
                    "仅限舟谱 --dry-run。独占新建本机补证 JSON，文件位置不可当作来源行号。"
                    "退出 0 表示预检通过（成本仍可待核），2 表示拒收或无法生成清单。"
                ),
            )
            p_fimp.add_argument("--allow-blocked", action="store_true")
            p_fimp.add_argument(
                "--allow-confirmed-update",
                action="store_true",
                help="允许回补更新未冻结期间已确认订单的行金额/数量并写入审计留痕（默认仅记录差异不静默覆写）",
            )
            p_fimp.add_argument("--json", action="store_true")
        if name == "serve":
            command.add_argument("--local-tenant")
            command.add_argument("--local-user", default="owner")
            command.add_argument(
                "--local-role", choices=["boss", "finance", "ops", "scm", "sales"], default="boss"
            )
            command.add_argument("--port", type=int, default=8000)
            command.add_argument("--host", default="127.0.0.1")
            command.add_argument(
                "--lan",
                action="store_true",
                help="局域网监听模式（等价于 --host 0.0.0.0，强制触发口令与密钥强检）",
            )
        if name == "ontology":
            ont_sub = command.add_subparsers(dest="ont_command", required=True)
            p_insp = ont_sub.add_parser("inspect")
            p_insp.add_argument("--tenant", required=True)
            p_insp.add_argument("--role", default="boss")
            p_insp.add_argument("--json", action="store_true")

            p_lint = ont_sub.add_parser("lint")
            p_lint.add_argument("--tenant", required=True)
            p_lint.add_argument("--role", default="boss")
            p_lint.add_argument("--source-system", default="default")
            p_lint.add_argument("--mapping", type=Path)

            p_imp = ont_sub.add_parser("import")
            p_imp.add_argument(
                "kind", choices=["dimensions", "packs", "aliases", "attributes", "parties"]
            )
            p_imp.add_argument("file", type=Path)
            p_imp.add_argument("--tenant", required=True)
            p_imp.add_argument("--actor", default="owner")
            p_imp.add_argument("--evidence", default="表格导入")
            p_imp.add_argument("--source-system", default="default")
            p_imp.add_argument("--dim-key", default="route")
            p_imp.add_argument("--sheet")

            p_reb = ont_sub.add_parser("rebuild")
            p_reb.add_argument("--tenant", required=True)
            p_reb.add_argument("--force", action="store_true")

            p_imp_pg = ont_sub.add_parser("import-events-to-pg")
            p_imp_pg.add_argument("--tenant", required=True)

            p_reb_pg = ont_sub.add_parser("rebuild-pg")
            p_reb_pg.add_argument("--tenant", required=True)
            p_reb_pg.add_argument("--force-empty-rebuild", action="store_true")

            p_exp_ev = ont_sub.add_parser("export-events")
            p_exp_ev.add_argument("out_file", type=Path)
            p_exp_ev.add_argument("--tenant", required=True)
            p_exp_ev.add_argument("--role", default="boss")
            p_exp_ev.add_argument("--overwrite", action="store_true")

            p_prev_ab = ont_sub.add_parser("preview-assignment-backfill")
            p_prev_ab.add_argument("--tenant", required=True)
            p_prev_ab.add_argument("--role", default="boss")

            p_sync_r = ont_sub.add_parser("sync-roles")
            p_sync_r.add_argument("--tenant", required=True)
            p_sync_r.add_argument("--role", default="boss")
            p_sync_r.add_argument("--actor", default="owner")

            p_rep = ont_sub.add_parser("replay-quarantine")
            p_rep.add_argument("--tenant", required=True)
            p_rep.add_argument("--on-frozen", choices=["disclose", "raise"], default="disclose")

            p_exp = ont_sub.add_parser("export")
            p_exp.add_argument("out_dir", type=Path)
            p_exp.add_argument("--tenant", required=True)

            p_mig = ont_sub.add_parser("migrate-catalog")
            p_mig.add_argument("mapping_path", type=Path)
            p_mig.add_argument("--tenant", required=True)
            p_mig.add_argument("--source-system", default="default")
            p_mig.add_argument("--actor", default="owner")

            p_con = ont_sub.add_parser("concept")
            con_sub = p_con.add_subparsers(dest="concept_action", required=True)
            p_cset = con_sub.add_parser("set")
            p_cset.add_argument("concept_key")
            p_cset.add_argument("param_key")
            p_cset.add_argument("json_value")
            p_cset.add_argument("--tenant", required=True)
            p_cset.add_argument("--actor", default="owner")
            p_cset.add_argument("--evidence", default="概念参数确认")
            p_cset.add_argument("--scope", default="ALL")

            p_sc = ont_sub.add_parser("scenario")
            sc_sub = p_sc.add_subparsers(dest="scenario_action", required=True)
            for act in ("enable", "disable"):
                ps = sc_sub.add_parser(act)
                ps.add_argument("template_id")
                ps.add_argument("--tenant", required=True)
                ps.add_argument("--title")
                ps.add_argument("--params", default="{}")
                ps.add_argument("--actor", default="owner")

            p_disc = ont_sub.add_parser("discover")
            p_disc.add_argument("--tenant", required=True)
            p_disc.add_argument("--role", default="boss")
            p_disc.add_argument("--focus", choices=["quarantine", "merges", "links", "parties"])
            p_disc.add_argument("--limit", type=int, default=10)
            p_disc.add_argument("--json", action="store_true")

            p_pv = ont_sub.add_parser("preview-rule")
            p_pv.add_argument("rule_spec")
            p_pv.add_argument("--tenant", required=True)
            p_pv.add_argument("--role", default="boss")
            p_pv.add_argument("--sample-size", type=int, default=10)
            p_pv.add_argument("--json", action="store_true")

            p_cr = ont_sub.add_parser("confirm-rule")
            p_cr.add_argument("rule_id_or_spec")
            p_cr.add_argument("rule_spec", nargs="?", default=None)
            p_cr.add_argument("--rule-id", dest="explicit_rule_id", default=None)
            p_cr.add_argument("--tenant", required=True)
            p_cr.add_argument("--role", default="boss")
            p_cr.add_argument("--by", default="owner")
            p_cr.add_argument("--evidence", required=True, help="必填：经办人确认依据")

            p_rr = ont_sub.add_parser("revoke-rule")
            p_rr.add_argument("rule_id")
            p_rr.add_argument("--tenant", required=True)
            p_rr.add_argument("--role", default="boss")
            p_rr.add_argument("--rule-version", type=int)
            p_rr.add_argument("--by", default="owner")
            p_rr.add_argument("--reason", default="规则误判撤销")

            p_cf = ont_sub.add_parser("confirm")
            p_cf.add_argument("link_type")
            p_cf.add_argument("payload_json")
            p_cf.add_argument("--tenant", required=True)
            p_cf.add_argument("--role", default="boss")
            p_cf.add_argument("--by", default="owner")
            p_cf.add_argument("--evidence", default="人工实例确认")

            p_rj = ont_sub.add_parser("reject")
            p_rj.add_argument("link_type")
            p_rj.add_argument("from_key")
            p_rj.add_argument("to_key")
            p_rj.add_argument("--basis", default="")
            p_rj.add_argument("--tenant", required=True)
            p_rj.add_argument("--role", default="boss")
            p_rj.add_argument("--by", default="owner")
            p_rj.add_argument("--reason", default="人工确认非同一实体")

            p_att = ont_sub.add_parser("attribute")
            p_att.add_argument("--tenant", required=True)
            p_att.add_argument("--current", required=True, help="START:END")
            p_att.add_argument("--baseline", required=True, help="START:END")
            p_att.add_argument("--sku")
            p_att.add_argument("--dim-key")
            p_att.add_argument("--node")
            p_att.add_argument("--role", default="boss")
            p_att.add_argument("--user", default="owner")
            p_att.add_argument("--json", action="store_true")

            p_tf = ont_sub.add_parser("tag-fact")
            p_tf.add_argument("fact_id", type=int)
            p_tf.add_argument("skus", nargs="+")
            p_tf.add_argument("--tenant", required=True)
            p_tf.add_argument("--role", default="boss")
        if name == "v2":
            v2_sub = command.add_subparsers(dest="v2_command", required=True)

            p_cc = v2_sub.add_parser("compile-config")
            p_cc.add_argument("--tenant", required=True)
            p_cc.add_argument("--answers", required=True)
            p_cc.add_argument("--out", required=True)
            p_cc.add_argument("--probe", default=None)
            p_cc.add_argument("--as-of", default=None)
            p_cc.add_argument("--evidence-ref", action="append", default=[])
            p_cc.add_argument("--signoff-owner", action="append", default=[])

            p_ex = v2_sub.add_parser("explain-config")
            p_ex.add_argument("--tenant-dir", required=True)
            p_ex.add_argument("--role", required=True)
            p_ex.add_argument("--allowed-root", default=None)

            p_cd = v2_sub.add_parser("check-dirty")
            p_cd.add_argument("--tenant", required=True)
            p_cd.add_argument("--as-of", default=None)
            p_cd.add_argument("--role", default="ops")
            p_cd.add_argument("--user", default="cli-ops")
            p_cd.add_argument("--json", action="store_true")

            p_sf = v2_sub.add_parser("safety-floor")
            p_sf.add_argument("--tenant", required=True)
            p_sf.add_argument("--as-of", default=None)
            p_sf.add_argument("--role", default="finance")
            p_sf.add_argument("--user", default="cli-fin")
            p_sf.add_argument("--json", action="store_true")

            p_ta = v2_sub.add_parser("today-actions")
            p_ta.add_argument("--tenant", required=True)
            p_ta.add_argument("--role", required=True)
            p_ta.add_argument("--user", required=True)
            p_ta.add_argument("--as-of", default=None)
            p_ta.add_argument("--cap", type=int, default=3)
            p_ta.add_argument("--json", action="store_true")

            p_wf = v2_sub.add_parser("waterfall")
            p_wf.add_argument("--tenant", required=True)
            p_wf.add_argument("--baseline", required=True)
            p_wf.add_argument("--current", required=True)
            p_wf.add_argument("--split", default="brand_x_channel")
            p_wf.add_argument("--role", default="finance")
            p_wf.add_argument("--user", default="cli-fin")
            p_wf.add_argument("--json", action="store_true")

            p_ev = v2_sub.add_parser("eval")
            p_ev.add_argument("--seed", type=int, default=2026)
            p_ev.add_argument("--json", action="store_true")

            p_vc = v2_sub.add_parser("validate-cards")
            p_vc.add_argument("--strategy-file", default=None)
            p_vc.add_argument("--insight-file", default=None)
            p_vc.add_argument("--as-of", default=None)

            p_ec = v2_sub.add_parser("expiry-clearance")
            p_ec.add_argument("--tenant", required=True)
            p_ec.add_argument("--as-of", default=None)
            p_ec.add_argument("--role", default="finance")
            p_ec.add_argument("--user", default="cli-fin")
            p_ec.add_argument("--json", action="store_true")

            p_wi = v2_sub.add_parser("whatif-sandbox")
            p_wi.add_argument("--tenant", required=True)
            p_wi.add_argument("--period", required=True)
            p_wi.add_argument("--price-bps", type=int, default=0)
            p_wi.add_argument("--gift-ratio", default="0")
            p_wi.add_argument("--promo-cents", type=int, default=0)
            p_wi.add_argument("--commission-bps", type=int, default=0)
            p_wi.add_argument("--category", default=None)
            p_wi.add_argument("--role", default="boss")
            p_wi.add_argument("--user", default="cli-boss")
            p_wi.add_argument("--json", action="store_true")

            p_sr = v2_sub.add_parser("shadow-report")
            p_sr.add_argument("--tenant", required=True)
            p_sr.add_argument("--period", required=True)
            p_sr.add_argument("--role", default="finance")
            p_sr.add_argument("--user", default="cli-fin")
            p_sr.add_argument("--json", action="store_true")

            p_ab = v2_sub.add_parser("blind-ab")
            p_ab.add_argument("--pack-id", required=True)
            p_ab.add_argument("--pairs-file", required=True)
            p_ab.add_argument("--ratings-file", default=None)
            p_ab.add_argument("--created-date", default=None)
            p_ab.add_argument("--expected-manifest-sha256", default=None)
            p_ab.add_argument("--seed", type=int, default=2026)
            p_ab.add_argument("--json", action="store_true")

            p_dm = v2_sub.add_parser("diagnose-mechanism")
            p_dm.add_argument("--case-id", default=None)
            p_dm.add_argument("--cases-file", default=None)
            p_dm.add_argument("--tenant", default=None)
            p_dm.add_argument("--store", default=None)
            p_dm.add_argument("--sku", default=None)
            p_dm.add_argument("--pack-key", default=None)
            p_dm.add_argument("--channel", default="catering_qr_menu")
            p_dm.add_argument("--start", default=None)
            p_dm.add_argument("--end", default=None)
            p_dm.add_argument("--terminal-file", default=None)
            p_dm.add_argument("--label", default=None)
            p_dm.add_argument("--role", default="boss")
            p_dm.add_argument("--user", default="cli-boss")
            p_dm.add_argument("--json", action="store_true")

            p_db = v2_sub.add_parser("diagnose-benchmark")
            p_db.add_argument("--cases-file", default=None)
            p_db.add_argument("--mechanism-cases-file", default=None)
            p_db.add_argument("--json", action="store_true")

            p_gs = v2_sub.add_parser("growth-skills")
            p_gs.add_argument("--json", action="store_true")

            p_dg = v2_sub.add_parser("diagnose-growth")
            p_dg.add_argument(
                "--skill",
                required=True,
                choices=[
                    "whitespace",
                    "hidden-churn",
                    "credit-stuffing",
                    "people-supply",
                    "sellable_not_sold_whitespace",
                    "apparent_churn_hidden_blocker",
                    "credit_fueled_growth_or_stuffing",
                    "sales_org_incentive_supply_diag",
                ],
            )
            p_dg.add_argument("--tenant", required=True)
            p_dg.add_argument("--store", required=True)
            p_dg.add_argument("--sku", default=None)
            p_dg.add_argument("--start", default=None)
            p_dg.add_argument("--end", default=None)
            p_dg.add_argument("--as-of", default=None)
            p_dg.add_argument("--lookback-days", type=int, default=180)
            p_dg.add_argument("--baseline-start", default=None)
            p_dg.add_argument("--baseline-end", default=None)
            p_dg.add_argument("--credit-limit-cents", type=int, default=None)
            p_dg.add_argument(
                "--posture",
                default="unspecified",
                choices=["unspecified", "balanced", "defensive", "offensive"],
            )
            p_dg.add_argument("--label", default=None)
            p_dg.add_argument("--role", default="boss")
            p_dg.add_argument("--user", default="cli-boss")
            p_dg.add_argument("--json", action="store_true")

            p_md = v2_sub.add_parser("meta-diagnose")
            p_md.add_argument("--query", required=True)
            p_md.add_argument("--tenant", required=True)
            p_md.add_argument("--store", required=True)
            p_md.add_argument("--sku", default=None)
            p_md.add_argument("--start", default=None)
            p_md.add_argument("--end", default=None)
            p_md.add_argument("--as-of", default=None)
            p_md.add_argument("--lookback-days", type=int, default=180)
            p_md.add_argument("--baseline-start", default=None)
            p_md.add_argument("--baseline-end", default=None)
            p_md.add_argument("--credit-limit-cents", type=int, default=None)
            p_md.add_argument(
                "--posture",
                default="unspecified",
                choices=["unspecified", "balanced", "defensive", "offensive"],
            )
            p_md.add_argument("--label", default=None)
            p_md.add_argument("--role", default="boss")
            p_md.add_argument("--user", default="cli-boss")
            p_md.add_argument("--json", action="store_true")

            p_fd = v2_sub.add_parser("flywheel-demo")
            p_fd.add_argument("--json", action="store_true")

            p_fr = v2_sub.add_parser("flywheel-run")
            p_fr.add_argument("--tenant", required=True)
            p_fr.add_argument("--as-of", default=None)
            p_fr.add_argument("--min-samples", type=int, default=3)
            p_fr.add_argument("--min-stores", type=int, default=4)
            p_fr.add_argument("--role", default="boss")
            p_fr.add_argument("--user", default="cli-boss")
            p_fr.add_argument("--json", action="store_true")

            p_ec = v2_sub.add_parser("evolution-card")
            p_ec.add_argument("--tenant", required=True)
            p_ec.add_argument("--role", default="boss")
            p_ec.add_argument("--user", default="cli-boss")
            p_ec.add_argument("--json", action="store_true")

            p_pa = v2_sub.add_parser("proposal-approve")
            p_pa.add_argument("--tenant", required=True)
            p_pa.add_argument("--proposal", required=True)
            p_pa.add_argument("--approved-by", default=None)
            p_pa.add_argument("--note", default="")
            p_pa.add_argument("--role", default="boss")
            p_pa.add_argument("--user", default="cli-boss")
            p_pa.add_argument("--json", action="store_true")

            p_pr = v2_sub.add_parser("policy-rollback")
            p_pr.add_argument("--tenant", required=True)
            p_pr.add_argument("--skill", required=True)
            p_pr.add_argument("--reason", default="")
            p_pr.add_argument("--role", default="boss")
            p_pr.add_argument("--user", default="cli-boss")
            p_pr.add_argument("--json", action="store_true")

            p_kb = v2_sub.add_parser("kb-sync-pack")
            p_kb.add_argument("--tenant", required=True)
            p_kb.add_argument("--role", default="boss")
            p_kb.add_argument("--user", default="cli-boss")

            p_kbf = v2_sub.add_parser("kb-feedback-pack")
            p_kbf.add_argument("--tenant", required=True)
            p_kbf.add_argument("--role", default="boss")
            p_kbf.add_argument("--user", default="cli-boss")
            p_kbf.add_argument("--config-dir", default=None)
            p_kbf.add_argument("--export", action="store_true")
            p_kbf.add_argument("--preview-sha256", default="")

            p_cp = v2_sub.add_parser("candidate-proposals")
            p_cp.add_argument("--json", action="store_true")

            p_rb = v2_sub.add_parser("rolling-backtest")
            p_rb.add_argument("--tenant", required=True)
            p_rb.add_argument("--start", default=None)
            p_rb.add_argument("--end", default=None)
            p_rb.add_argument("--train-days", type=int, default=28)
            p_rb.add_argument("--horizon-days", type=int, default=7)
            p_rb.add_argument("--embargo-days", type=int, default=0)
            p_rb.add_argument("--top-k", type=int, default=20)
            p_rb.add_argument("--min-folds", type=int, default=2)
            p_rb.add_argument("--min-samples", type=int, default=5)
            p_rb.add_argument("--scope", default="item", choices=["item", "portfolio"])
            p_rb.add_argument("--max-missing-cost-ratio", default="0.10")
            p_rb.add_argument("--require-returns", action="store_true")
            p_rb.add_argument("--candidate-strategy", default=None)
            p_rb.add_argument("--role", default="boss")
            p_rb.add_argument("--user", default="cli-boss")
            p_rb.add_argument("--json", action="store_true")

            p_gc = v2_sub.add_parser("gtin-catalog")
            p_gc.add_argument("--gtin", default=None, help="按 69 码精确查询标品主数据")
            p_gc.add_argument("--search", default=None, help="按标准品名、别名或品牌检索标品")
            p_gc.add_argument("--limit", type=int, default=10)
            p_gc.add_argument("--catalog-path", default=None)
            p_gc.add_argument("--json", action="store_true")
        if name == "users":
            u_sub = command.add_subparsers(dest="users_command", required=True)

            p_ul = u_sub.add_parser("list")
            p_ul.add_argument(
                "--tenant", default=None, help="可选：缺省自动列出单租户或全部租户账号"
            )
            p_ul.add_argument("--json", action="store_true")

            p_uc = u_sub.add_parser("create")
            p_uc.add_argument("--tenant", required=True)
            p_uc.add_argument("--username", required=True)
            p_uc.add_argument("--display-name", required=True)
            p_uc.add_argument(
                "--role",
                required=True,
                choices=["boss", "admin", "finance", "ops", "scm", "sales"],
            )
            p_uc.add_argument("--sales-rep-id", default=None)
            p_uc.add_argument("--password", default=None)
            p_uc.add_argument("--password-env", default=None)
            p_uc.add_argument("--must-change", action="store_true")
            p_uc.add_argument("--json", action="store_true")

            p_ur = u_sub.add_parser("reset-password")
            p_ur.add_argument("--tenant", required=True)
            p_ur.add_argument("--username", required=True)
            p_ur.add_argument("--password", default=None)
            p_ur.add_argument("--password-env", default=None)
            p_ur.add_argument("--no-must-change", action="store_true")
            p_ur.add_argument("--json", action="store_true")

            for act in ("disable", "enable", "revoke-sessions"):
                p_ua = u_sub.add_parser(act)
                p_ua.add_argument("--tenant", required=True)
                p_ua.add_argument("--username", required=True)
                p_ua.add_argument("--json", action="store_true")

            p_ut = u_sub.add_parser("create-token")
            p_ut.add_argument("--tenant", required=True)
            p_ut.add_argument("--username", required=True)
            p_ut.add_argument("--label", default="readonly_mcp")
            p_ut.add_argument("--ttl-days", type=int, default=90)
            p_ut.add_argument("--json", action="store_true")

            p_uunlock = u_sub.add_parser("unlock")
            p_uunlock.add_argument("--username", default="", help="解除指定员工账号防爆破锁定")
            p_uunlock.add_argument("--ip", default="", help="解除指定客户端 IP 防爆破锁定")
            p_uunlock.add_argument("--all", action="store_true", help="解除全量登录防爆破锁定")
            p_uunlock.add_argument("--json", action="store_true")
        if name == "update":
            upd_sub = command.add_subparsers(dest="update_command", required=True)

            p_uchk = upd_sub.add_parser("check")
            p_uchk.add_argument("--manifest-url", default=None)
            p_uchk.add_argument("--mirror-url", default=None)
            p_uchk.add_argument("--json", action="store_true")

            p_uapp = upd_sub.add_parser("apply")
            p_uapp.add_argument("--manifest-url", default=None)
            p_uapp.add_argument("--mirror-url", default=None)
            p_uapp.add_argument("--backup-dir", type=Path, default=None)
            p_uapp.add_argument("--dry-run", action="store_true")
            p_uapp.add_argument("--json", action="store_true")
        if name == "mcp-serve":
            command.add_argument(
                "--transport",
                choices=["stdio", "streamable-http"],
                default="stdio",
                help=(
                    "MCP 传输方式：本机 WorkBuddy 零网络直选用 stdio，"
                    "局域网/隧道用 streamable-http"
                ),
            )
            command.add_argument("--host", default="127.0.0.1")
            command.add_argument("--port", type=int, default=8100)
            command.add_argument("--web-base-url", default="http://127.0.0.1:8000")
        if name == "geo":
            geo_sub = command.add_subparsers(dest="geo_command", required=True)
            p_gd = geo_sub.add_parser("doctor")
            p_gd.add_argument("--json", action="store_true")

            p_gs = geo_sub.add_parser("scan-area")
            p_gs.add_argument("--tenant", required=True)
            p_gs.add_argument(
                "--bbox",
                required=True,
                help="经纬度范围 lng_min,lat_min,lng_max,lat_max",
            )
            p_gs.add_argument("--apply", action="store_true")
            p_gs.add_argument("--dry-run", action="store_true")
            p_gs.add_argument("--json", action="store_true")

            p_gb = geo_sub.add_parser("build-lists")
            p_gb.add_argument("--tenant", required=True)
            p_gb.add_argument("--as-of", default=None, help="截止日期 YYYY-MM-DD（默认今日）")
            p_gb.add_argument("--json", action="store_true")
        if name == "open-cockpit":
            command.add_argument(
                "--tenant", default="default", help="企业账套标识（默认自动探测或 default）"
            )
            command.add_argument(
                "--host", default="127.0.0.1", help="仅限本机回环地址（默认 127.0.0.1）"
            )
            command.add_argument(
                "--port", type=int, default=8000, help="本地看板服务端口（默认 8000）"
            )
            command.add_argument(
                "--ttl", type=int, default=60, help="一次性直达票据有效期秒数（15~120，默认 60）"
            )
            command.add_argument(
                "--no-open", action="store_true", help="仅生成一次性直达链接，不自动拉起浏览器"
            )
            command.add_argument(
                "--no-shortcut",
                action="store_true",
                help="跳过自动在桌面生成带啄客 Logo 的本地看板网页快捷方式",
            )
            command.add_argument(
                "--shortcut-dir",
                type=Path,
                default=None,
                help="可选：覆盖桌面快捷方式保存目录（默认自动定位系统桌面）",
            )
            command.add_argument(
                "--shortcut-name",
                default="啄客AI看板",
                help="可选：桌面快捷方式名称（默认 啄客AI看板）",
            )
            command.add_argument(
                "--skip-health-check",
                action="store_true",
                help="跳过本地 /readyz 就绪检查直接生成直达链接（仅限脚本测试使用）",
            )
            command.add_argument("--json", action="store_true")
        if name == "create-shortcut":
            command.add_argument(
                "--host",
                default="127.0.0.1",
                help="本地看板主机地址（默认 127.0.0.1，局域网协同可填局域网 IP）",
            )
            command.add_argument(
                "--port", type=int, default=8000, help="本地看板服务端口（默认 8000）"
            )
            command.add_argument(
                "--path", default="/cockpit", help="看板入口路径（默认 /cockpit，可选 /v2、/m）"
            )
            command.add_argument(
                "--url",
                default=None,
                help="可选：直接指定完整 http(s) 看板地址（覆盖 --host/--port/--path）",
            )
            command.add_argument(
                "--name", default="啄客AI看板", help="桌面快捷方式名称（默认 啄客AI看板）"
            )
            command.add_argument(
                "--output-dir",
                type=Path,
                default=None,
                help="可选：指定保存目录（默认自动定位本机系统桌面）",
            )
            command.add_argument(
                "--format",
                choices=("auto", "html", "url", "desktop"),
                default="auto",
                help=(
                    "快捷方式格式（默认 auto：macOS/Linux 生成 .html，"
                    "Windows 生成带啄客图标的 .url）"
                ),
            )
            command.add_argument(
                "--no-icon",
                action="store_true",
                help="不写入系统桌面自定义图标（仅保留网页标签页啄客 Logo）",
            )
            command.add_argument("--json", action="store_true")

    args = parser.parse_args()
    if args.command == "fetch" and args.fetch_action == "import-bundle":
        # 离线文件在实例配置加载之前处理。双汇没有登录、抓取或正式入库注册。
        if args.system.strip().lower() in {"shys", "shuanghui", "双汇", "双汇云商"}:
            from shangmao.connectors.shys_preview import run_preview

            return run_preview(args)
        if args.trial_code is not None:
            parser.exit(2, "--trial-code 仅供双汇离线预检。\n")
    if args.command == "setup-security":
        return _run_setup_security_cmd(args, parser)
    if args.command == "create-shortcut":
        return _run_create_shortcut_cmd(args, parser)

    from shangmao.instance_env import (
        RuntimeEnvError,
        load_instance_runtime_env,
        should_autoload_runtime_env,
    )

    if should_autoload_runtime_env():
        try:
            load_instance_runtime_env(explicit_config_dir=args.config_dir)
        except RuntimeEnvError as exc:
            parser.exit(2, f"加载实例运行时配置失败：{exc}\n")

    if args.command == "doctor":
        return doctor(args.config_dir)

    from sqlalchemy.exc import OperationalError, SQLAlchemyError

    try:
        if args.command == "geo":
            return _run_geo_cmd(args, parser)
        if args.command == "db":
            return _run_db_cmd(args, parser)
        if args.command == "users":
            return _run_users_cmd(args, parser)
        if args.command == "open-cockpit":
            return _run_open_cockpit_cmd(args, parser)

        from shangmao.config import config_directory, template_dir
        from shangmao.instance import init_instance, template_digest

        folder = config_directory(args.config_dir)
        if args.command == "update":
            return _run_update_cmd(args, folder, parser)
        if args.command == "fetch":
            return _run_fetch_cmd(args, folder, parser)
        if args.command == "mcp-serve":
            from shangmao.mcp_server.server import run_mcp_server

            return run_mcp_server(
                transport=args.transport,
                host=args.host,
                port=args.port,
                web_base_url=args.web_base_url,
                config_dir=folder,
            )
        if args.command == "init":
            if (
                folder == template_dir()
                and args.config_dir is None
                and not os.getenv("SHANGMAO_HOME")
            ):
                folder = Path.home() / ".shangmao"
            init_instance(folder)
            if getattr(args, "migrate", False):
                from shangmao.db.migrations import upgrade_database

                try:
                    head = upgrade_database("head")
                    print(f"数据库迁移已完成（head={head}）", flush=True)
                except Exception as exc:
                    parser.exit(2, f"数据库迁移失败：{exc}\n")
        if not getattr(args, "json", False):
            print(f"配置目录 {folder}", flush=True)
        manifest = folder / "manifest.json"
        if (
            manifest.is_file()
            and json.loads(manifest.read_text(encoding="utf-8"))["template_hash"]
            != template_digest()
        ):
            print(
                "模板已更新。请核对实例与模板的差异；直接修改包内模板会在升级时被覆盖。",
                file=sys.stderr,
            )
        if args.command == "ontology":
            return _run_ontology_cmd(args, folder, parser)
        if args.command == "connectors":
            return _run_connectors_cmd(args, folder, parser)
        if args.command == "v2":
            return _run_v2_cmd(args, folder, parser)
        if args.command in {"mapping", "import"}:
            return _run_mapping_or_import_cmd(args, folder, parser)
        if args.command == "seed-demo":
            from sqlalchemy.orm import Session

            from shangmao.db.engine import owner_engine
            from shangmao.demo import seed_demo

            with Session(owner_engine()) as session, session.begin():
                print(f"合成演示批次 {seed_demo(session)}")
        if args.command == "serve":
            return _run_serve_cmd(args, folder, parser)
    except PermissionError as exc:
        print(f"权限拒绝：{exc}", file=sys.stderr)
        return 2
    except SQLAlchemyError as exc:
        orig = getattr(exc, "orig", None)
        sqlstate = str(getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None) or "")
        orig_text = str(orig or exc)
        is_conn_or_schema = (
            (isinstance(exc, OperationalError) and not sqlstate)
            or sqlstate.startswith("08")
            or sqlstate in ("57P01", "57P02", "57P03", "42P01")
            or (sqlstate == "42883" and "fn_" in orig_text.lower())
        )
        if is_conn_or_schema:
            print(
                f"数据库连接或结构异常：{exc.__class__.__name__}。"
                "请先确认已启动数据库（`uv run smb db start`）"
                "并完成迁移（`uv run smb db upgrade`），"
                "或运行 `uv run smb doctor` 排查环境。",
                file=sys.stderr,
            )
        else:
            first_line = orig_text.splitlines()[0] if orig_text else exc.__class__.__name__
            print(
                f"数据库执行失败（{exc.__class__.__name__}）：{first_line}。"
                "（设 SMB_DEBUG=1 可查看完整堆栈）",
                file=sys.stderr,
            )
        if os.getenv("SMB_DEBUG") == "1":
            import traceback

            traceback.print_exc()
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
