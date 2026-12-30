"""统一 11 大 ERP 自动抓取编排引擎（自动登录换令牌 → 分页拉数 → 无损转译 → 一键入库）。

安全与架构不变量：
- 支持中英文别名识别（如「舟谱」→ `zhoupu`、「拉卡拉」→ `lakala`）；
- 明确按成熟度分级（`verified_ready` / `session_capture` / `experimental`），绝不夸大未验证路径；
- 严格校验 `tenant_id` 与输出目录防路径穿越，校验 `--host` 防 SSRF（禁 file:// 与元数据 IP）；
- 凭据经 `--creds-stdin` JSON、终端无回显或临时环境变量传入，向登录子进程传递时走 stdin 管道，
  绝不进命令行参数（argv）、绝不写入代码仓或日志；落盘令牌使用原子 `0600` + `O_NOFOLLOW`；
- 支持 `--manual` 零对话密码模式（直接弹出本机可见浏览器由经办人亲自输密码并完成验证）；
- 数据库事务仅在抓取完成后（Step 3 入库阶段）打开，异常强制回滚，杜绝长时间空挂 PG 连接；
- 实时库存快照日期默认取抓取当日（`date.today()`），绝不用历史查询截止日冒充当日库存。
"""

from __future__ import annotations

import base64
import contextlib
import importlib.util
import ipaddress
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal
from urllib.parse import unquote, urlparse

from sqlalchemy.orm import Session

from shangmao.config import config_directory
from shangmao.connectors.adapters.dealer_bundle import (
    BundleConvertResult,
    build_standard_package_from_dealer_bundle,
)
from shangmao.connectors.adapters.lakala import load_lakala_package
from shangmao.connectors.manifest import ConnectorManifest, load_manifest
from shangmao.ingest.tabular_importer import ImportSummary, import_package, precheck_package

AuthKind = Literal["jwt_browser", "direct_password", "session_capture", "local_package"]
MaturityLevel = Literal["verified_ready", "session_capture", "experimental"]
_CN_TZ = timezone(timedelta(hours=8))


def _beijing_today() -> date:
    """统一返回中国北京时间（UTC+8）营业日，防止非东八区主机（如美西 Windows）抓取截数差一天。"""
    return datetime.now(_CN_TZ).date()

_TENANT_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._:@-]{0,63}$")
_METADATA_HOSTS = frozenset(
    {
        "169.254.169.254",
        "169.254.170.2",
        "100.100.100.200",
        "metadata.google.internal",
        "metadata",
    }
)


@dataclass(frozen=True)
class FetcherSpec:
    """单个 ERP 自动抓取器的完整规格声明。"""

    system_id: str
    display_name: str
    aliases: tuple[str, ...]
    auth_kind: AuthKind
    maturity: MaturityLevel
    script_rel: str
    login_script_rel: str | None = None
    default_host: str = ""
    allowed_host_suffixes: tuple[str, ...] = ()
    allow_http_host: bool = False
    required_fields: tuple[str, ...] = ("account", "password")
    optional_fields: tuple[str, ...] = ()
    notes: str = ""


FETCHER_SPECS: tuple[FetcherSpec, ...] = (
    FetcherSpec(
        system_id="zhoupu",
        display_name="舟谱云管家 / 舟谱 ERP",
        aliases=("zhoupu", "zhoupu-erp", "舟谱", "舟谱云管家", "舟谱erp"),
        auth_kind="jwt_browser",
        maturity="verified_ready",
        script_rel="fetchers/zhoupu/plugin_entry.py",
        login_script_rel="fetchers/zhoupu/login_grab_jwt.py",
        default_host="https://portal.zhoupudata.com",
        allowed_host_suffixes=("zhoupudata.com",),
        required_fields=("account", "password"),
        optional_fields=("host", "token", "cid", "uid"),
        notes=(
            "首选 `--manual` 拉起独立非无痕系统原生浏览器窗口（Edge/Chrome 专用配置目录，"
            "绝不扫描日常浏览器 Cookie 库，本机回环 CDP 零 F12 自动取牌；失败时自动熔断回退"
            "非无痕系统 WebView 或原生正常浏览器 + `--token-stdin`）。"
            "严禁无痕模式/AI 内置浏览器过滑块。"
        ),
    ),
    FetcherSpec(
        system_id="lakala",
        display_name="拉卡拉云掌柜",
        aliases=("lakala", "lakala-yunzhanggui", "拉卡拉", "拉卡拉云掌柜", "云掌柜"),
        auth_kind="direct_password",
        maturity="verified_ready",
        script_rel="fetchers/lakala/lakala_auto_refresh.py",
        default_host="https://xls.lakala.com",
        allowed_host_suffixes=("lakala.com",),
        required_fields=("account", "password"),
        optional_fields=("host", "token"),
        notes="纯 Python 标准库直连认证换令牌，自动翻页拉取订单、库存、客户与官方汇总",
    ),
    FetcherSpec(
        system_id="zhongke-b2b",
        display_name="中科 B2B（zksr）",
        aliases=("zhongke-b2b", "zhongke", "zksr", "zksr_b2b", "中科", "中科b2b", "龙虾"),
        auth_kind="direct_password",
        maturity="verified_ready",
        script_rel="fetchers/zhongke_b2b/zksr_auto_refresh.py",
        default_host="https://b2badmin.zksr.cn/prod-api",
        allowed_host_suffixes=("zksr.cn",),
        required_fields=("account", "password"),
        optional_fields=("host",),
        notes="纯 Python 标准库直连换 12 小时令牌，自动拉取订单、售后、商品、门店与欠款",
    ),
    FetcherSpec(
        system_id="zhuhang",
        display_name="助航 ERP",
        aliases=("zhuhang", "zhuhang_erp", "助航", "助航erp"),
        auth_kind="direct_password",
        maturity="verified_ready",
        script_rel="fetchers/zhuhang/zhuhang_auto_refresh.py",
        default_host="",
        allowed_host_suffixes=(),
        allow_http_host=True,
        required_fields=("host", "account", "password"),
        optional_fields=(),
        notes="纯 Python 标准库直连企业专属地址 XML 只读接口，拉取毛利明细、分仓库存与客户资料",
    ),
    FetcherSpec(
        system_id="haobangni",
        display_name="好帮你 D 系列（奋德 ERP）",
        aliases=(
            "haobangni",
            "haobangni-d",
            "haobangni_erp",
            "hbn",
            "fende",
            "好帮你",
            "好帮你d",
            "好帮你d系列",
            "奋德",
            "奋德好帮你",
        ),
        auth_kind="direct_password",
        maturity="verified_ready",
        script_rel="fetchers/haobangni/haobangni_auto_refresh.py",
        default_host="",
        allowed_host_suffixes=(),
        allow_http_host=True,
        required_fields=("host", "account", "password"),
        optional_fields=(),
        notes=(
            "纯 Python 标准库直连好帮你 D 系列 REST 只读接口（SHA-1 登录 + MD5 防重放签名），"
            "自动自适应二分切段与断点续拉，产出销售明细/退货/折扣、实时分仓库存、客户档案及"
            "应收（含可选原生账龄/逾期）、应付（含可选到期节奏）、回款、采购、费用、盘盈盘亏 9 表"
        ),
    ),
    FetcherSpec(
        system_id="guanjiapo-a8",
        display_name="管家婆 A8（内网数据包）",
        aliases=("guanjiapo-a8", "guanjiapo_a8", "a8", "管家婆", "管家婆a8"),
        auth_kind="local_package",
        maturity="verified_ready",
        script_rel="fetchers/guanjiapo_a8/import_guanjia_a8_feed.py",
        default_host="",
        required_fields=("package_path",),
        optional_fields=(),
        notes="接收内网 Windows 抓取数据包（.zip 或目录），安全校验解压并归一化导入本地看板",
    ),
    FetcherSpec(
        system_id="yifenxiao",
        display_name="益分销（经销商版）",
        aliases=("yifenxiao", "益分销"),
        auth_kind="session_capture",
        maturity="session_capture",
        script_rel="fetchers/yifenxiao/yifenxiao_auto_refresh.py",
        login_script_rel="fetchers/yifenxiao/capture_session.py",
        default_host="https://kdsa1.wilmar.cn/",
        allowed_host_suffixes=("wilmar.cn",),
        required_fields=("account", "password"),
        optional_fields=("host",),
        notes="首次本机自助捕获登录态后，自动分页拉取只读销售、库存与门店",
    ),
    FetcherSpec(
        system_id="yonyou-tplus",
        display_name="用友 T+ / T+Cloud",
        aliases=("yonyou-tplus", "chanjet_tplus", "tplus", "用友", "用友t+", "畅捷通t+"),
        auth_kind="session_capture",
        maturity="session_capture",
        script_rel="fetchers/yonyou_tplus/chanjet_tplus_auto_refresh.py",
        login_script_rel="fetchers/yonyou_tplus/capture_session.py",
        default_host="",
        allowed_host_suffixes=(),
        allow_http_host=True,
        required_fields=("host", "account", "password"),
        optional_fields=(),
        notes="首次本机自助捕获登录态与只读报表接口后，纯标准库重放拉取三表",
    ),
    FetcherSpec(
        system_id="yongyou-haoyecai",
        display_name="用友好业财 / 畅捷通",
        aliases=("yongyou-haoyecai", "chanjet_hyc", "haoyecai", "好业财", "用友好业财", "畅捷通"),
        auth_kind="session_capture",
        maturity="session_capture",
        script_rel="fetchers/yongyou_haoyecai/chanjet_hyc_auto_refresh.py",
        login_script_rel="fetchers/yongyou_haoyecai/capture_session.py",
        default_host="https://hyclogin.chanjet.com/?source=hycgw",
        allowed_host_suffixes=("chanjet.com",),
        required_fields=("account", "password"),
        optional_fields=("host",),
        notes="首次本机自助登录并点开销售/库存/客户菜单捕获只读接口后自动拉取",
    ),
    FetcherSpec(
        system_id="qince",
        display_name="勤策 SFA（实验性）",
        aliases=("qince", "qince-sfa", "qince_sfa", "勤策", "勤策sfa"),
        auth_kind="direct_password",
        maturity="experimental",
        script_rel="fetchers/qince/qince_refresh.py",
        default_host="https://cloud.qince.com/",
        allowed_host_suffixes=("qince.com",),
        required_fields=("erp_tenant", "account", "password"),
        optional_fields=("host",),
        notes=(
            "实验性抓取器：需额外安装 playwright/openpyxl/xlrd/requests 且仅含月度发货汇总"
            "（无库存/退货/成本）；稳定场景建议走 `smb connectors run qince-sfa` 导表导入"
        ),
    ),
    FetcherSpec(
        system_id="laiken-fengchi",
        display_name="来肯蜂翅（实验性）",
        aliases=("laiken-fengchi", "fengchi", "laiken", "来肯", "蜂翅", "来肯蜂翅"),
        auth_kind="session_capture",
        maturity="experimental",
        script_rel="fetchers/laiken_fengchi/fengchi_auto_refresh.py",
        login_script_rel="fetchers/laiken_fengchi/capture_session.py",
        default_host="https://stable.fengchi360.com",
        allowed_host_suffixes=("fengchi360.com",),
        required_fields=("account", "password"),
        optional_fields=("host",),
        notes=(
            "实验性抓取器：直登仅捕获会话令牌，业务报表接口需补录只读 api_samples 后才可导出三表"
        ),
    ),
)

_SPEC_BY_ID: dict[str, FetcherSpec] = {spec.system_id: spec for spec in FETCHER_SPECS}


@dataclass
class AutoFetchCredentials:
    """运行时凭据载体（仅驻内存，绝不写日志或代码仓）。"""

    account: str = ""
    password: str = ""
    host: str = ""
    erp_tenant: str = ""
    token: str = ""
    cid: str = ""
    uid: str = ""
    package_path: str = ""

    @classmethod
    def from_env(cls) -> AutoFetchCredentials:
        return cls(
            account=(os.environ.get("SMB_ERP_ACCOUNT") or "").strip(),
            password=os.environ.get("SMB_ERP_PASSWORD") or "",
            host=(os.environ.get("SMB_ERP_HOST") or "").strip(),
            erp_tenant=(os.environ.get("SMB_ERP_TENANT") or "").strip(),
            token=(os.environ.get("SMB_ERP_TOKEN") or "").strip(),
            cid=(os.environ.get("SMB_ERP_CID") or "").strip(),
            uid=(os.environ.get("SMB_ERP_UID") or "").strip(),
            package_path=(os.environ.get("SMB_ERP_PACKAGE_PATH") or "").strip(),
        )

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AutoFetchCredentials:
        return cls(
            account=str(data.get("account") or data.get("phone") or "").strip(),
            password=str(data.get("password") or ""),
            host=str(data.get("host") or "").strip(),
            erp_tenant=str(data.get("erp_tenant") or data.get("tenant") or "").strip(),
            token=str(data.get("token") or data.get("jwt") or "").strip(),
            cid=str(data.get("cid") or "").strip(),
            uid=str(data.get("uid") or "").strip(),
            package_path=str(data.get("package_path") or "").strip(),
        )

    def secret_values(self) -> tuple[str, ...]:
        vals: list[str] = []
        for raw in (self.password, self.token, _normalize_jwt_token(self.token)):
            if raw and len(raw) >= 3 and raw not in vals:
                vals.append(raw)
        return tuple(vals)


@dataclass
class AutoFetchResult:
    """一次 `smb fetch run` 的完整结果摘要。"""

    ok: bool
    system_id: str
    display_name: str
    tenant_id: str
    out_dir: str
    dry_run: bool
    stage: str
    message: str
    login_reused: bool = False
    files_read: list[str] = field(default_factory=list)
    source_rows: dict[str, int] = field(default_factory=dict)
    date_range: tuple[str | None, str | None] = (None, None)
    disclosures: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    batch_id: int | None = None
    skipped_as_duplicate: bool = False
    db_rows_per_table: dict[str, int] = field(default_factory=dict)
    updated_rows_per_table: dict[str, int] = field(default_factory=dict)
    skipped_existing_rows_per_table: dict[str, int] = field(default_factory=dict)
    backfill_diffs: list[str] = field(default_factory=list)
    applied_status_changes: list[str] = field(default_factory=list)
    fetcher_stdout_tail: str = ""
    fetcher_stderr_tail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "system_id": self.system_id,
            "display_name": self.display_name,
            "tenant_id": self.tenant_id,
            "out_dir": self.out_dir,
            "dry_run": self.dry_run,
            "stage": self.stage,
            "message": self.message,
            "login_reused": self.login_reused,
            "files_read": self.files_read,
            "source_rows": self.source_rows,
            "date_range": {"start": self.date_range[0], "end": self.date_range[1]},
            "disclosures": self.disclosures,
            "warnings": self.warnings,
            "batch_id": self.batch_id,
            "skipped_as_duplicate": self.skipped_as_duplicate,
            "db_rows_per_table": self.db_rows_per_table,
            "updated_rows_per_table": self.updated_rows_per_table,
            "skipped_existing_rows_per_table": self.skipped_existing_rows_per_table,
            "backfill_diffs": self.backfill_diffs,
            "applied_status_changes": self.applied_status_changes,
        }


def validate_tenant_id(tenant_id: str) -> str:
    """严格校验租户代号，拦截 `..`、`/`、`\\` 等路径穿越字符。"""
    cleaned = (tenant_id or "").strip()
    if not cleaned or ".." in cleaned or "/" in cleaned or "\\" in cleaned:
        raise ValueError(f"非法租户代号 {tenant_id!r}：禁止包含路径分隔符或 '..'")
    if not _TENANT_ID_RE.match(cleaned):
        raise ValueError(
            f"非法租户代号 {tenant_id!r}：仅允许字母/数字开头及 . _ : @ -（最长 64 位）"
        )
    return cleaned


def validate_erp_host(spec: FetcherSpec, host: str) -> str:
    """校验用户传入的 ERP 地址，阻断 file://、javascript:、云元数据 IP 与非白名单 SaaS 域名。"""
    raw = (host or "").strip()
    if not raw:
        return ""
    parsed = urlparse(raw)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("https", "http"):
        raise ValueError(f"非法 ERP 地址协议 {scheme!r}（仅允许 https/http）")
    if scheme == "http" and not spec.allow_http_host:
        raise ValueError(f"{spec.display_name} 仅允许 HTTPS 地址，已拒绝：{raw}")
    hostname = (parsed.hostname or "").strip().lower()
    if not hostname:
        raise ValueError(f"ERP 地址缺少有效主机名：{raw}")
    if hostname in _METADATA_HOSTS:
        raise ValueError(f"安全拦截：禁止访问云元数据地址 {hostname}")
    try:
        ip = ipaddress.ip_address(hostname)
        if ip.is_link_local or ip.is_multicast or ip.is_unspecified:
            raise ValueError(f"安全拦截：禁止访问受限网段地址 {hostname}")
    except ValueError:
        pass
    if spec.allowed_host_suffixes:
        matched = any(
            hostname == suffix or hostname.endswith(f".{suffix}")
            for suffix in spec.allowed_host_suffixes
        )
        if not matched:
            allowed_txt = ", ".join(spec.allowed_host_suffixes)
            raise ValueError(
                f"安全拦截：{spec.display_name} 仅允许官方域名（{allowed_txt}），已拒绝 {hostname}"
            )
    return raw.rstrip("/")


def _redact_text(text: str, creds: AutoFetchCredentials | None = None) -> str:
    out = str(text or "")
    if creds is not None:
        for secret in creds.secret_values():
            out = out.replace(secret, "***REDACTED***")
    out = re.sub(
        r"Bearer\s+[A-Za-z0-9._\-]{16,}",
        "Bearer ***REDACTED***",
        out,
        flags=re.IGNORECASE,
    )
    out = re.sub(
        r"eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}",
        "***JWT_REDACTED***",
        out,
    )
    out = re.sub(
        r"(?i)\b[\w-]*(?:authorization|cookie|password|passwd|secret|token)[\w-]*\b"
        r"([\"']?\s*[:=]\s*[\"']?)([^\s\"',;}\]]{3,})",
        r"***KEY_REDACTED***\1***REDACTED***",
        out,
    )
    return out


def _normalize_jwt_token(token: str) -> str:
    raw = (token or "").strip()
    if not raw:
        return ""
    if "%" in raw:
        raw = unquote(raw).strip()
    raw = raw.strip().strip('"').strip("'").strip()
    if raw.lower().startswith("bearer "):
        raw = raw[7:].strip()
    return raw


def _decode_jwt_payload(token: str) -> dict[str, Any]:
    raw = _normalize_jwt_token(token)
    parts = raw.split(".")
    if len(parts) < 2:
        return {}
    payload = parts[1] + "=" * (-len(parts[1]) % 4)
    try:
        obj = json.loads(base64.urlsafe_b64decode(payload.encode("utf-8")).decode("utf-8"))
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def _decode_jwt_exp_iso(token: str) -> str:
    obj = _decode_jwt_payload(token)
    if not obj:
        return ""
    exp = obj.get("exp")
    if not exp and isinstance(obj.get("u"), dict):
        exp = obj["u"].get("exp")
    if isinstance(exp, str) and exp.isdigit():
        exp = int(exp)
    if isinstance(exp, (int, float)) and exp > 10_000_000_000:
        exp = exp / 1000
    if isinstance(exp, (int, float)) and exp > 0:
        return datetime.fromtimestamp(exp, tz=UTC).isoformat()
    return ""


_SAFE_ERP_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _clean_erp_id(val: Any) -> str:
    if isinstance(val, bool) or not isinstance(val, (str, int)):
        return ""
    s = str(val).strip()
    return s if _SAFE_ERP_ID_RE.fullmatch(s) else ""


def _decode_jwt_ids(token: str, *, cid_hint: str = "", uid_hint: str = "") -> tuple[str, str]:
    obj = _decode_jwt_payload(token)

    def _pick(paths: tuple[str, ...], default: str = "") -> str:
        for path in paths:
            cur: Any = obj
            ok = True
            for key in path.split("."):
                if not isinstance(cur, dict) or key not in cur or cur[key] in (None, ""):
                    ok = False
                    break
                cur = cur[key]
            if ok:
                cleaned = _clean_erp_id(cur)
                if cleaned:
                    return cleaned
        return default

    cid = _clean_erp_id(cid_hint) or _pick(
        (
            "cid",
            "saasCid",
            "companyId",
            "tenantId",
            "orgId",
            "u.cid",
            "u.saasCid",
            "u.companyId",
            "u.tenantId",
            "u.orgId",
        ),
        "",
    )
    uid = _clean_erp_id(uid_hint) or _pick(
        ("uid", "userId", "id", "u.uid", "u.userId", "u.id"), "1"
    )
    return cid, uid


@lru_cache(maxsize=1)
def _load_shared_token_parser() -> Callable[[str], dict[str, str]]:
    """Load the single shared multi-format token parser from `fetchers/_shared/token_parser.py`."""
    fetchers_root = find_repo_fetchers_root()
    mod_path = fetchers_root / "_shared" / "token_parser.py"
    spec = importlib.util.spec_from_file_location("_smb_shared_token_parser", mod_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"无法加载共享令牌解析模块: {mod_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    parser_fn = module.parse_zhoupu_token_input
    if not callable(parser_fn):
        raise ImportError(f"共享令牌解析函数不可调用: {mod_path}")

    def _wrapped(raw: str) -> dict[str, str]:
        res = parser_fn(raw)
        return dict(res) if isinstance(res, dict) else {}

    return _wrapped


def parse_token_stdin_payload(raw_text: str) -> dict[str, str]:
    """解析 `--token-stdin` 传入的令牌载荷（支持 cURL / PowerShell / fetch / Cookie / JWT）。"""
    parsed = _load_shared_token_parser()(raw_text)
    if not parsed:
        return {}
    return {
        "token": str(parsed.get("token") or parsed.get("jwt") or ""),
        "cid": str(parsed.get("cid") or ""),
        "uid": str(parsed.get("uid") or ""),
        "host": str(parsed.get("host") or ""),
    }


def find_repo_fetchers_root(start: Path | None = None) -> Path:
    """定位内置 `fetchers/` 目录（同时兼容源码仓库与 wheel 安装包布局）。"""
    candidates: list[Path] = []
    if start is not None:
        candidates.append(start / "fetchers")
    here = Path(__file__).resolve()
    # wheel 打包布局：shangmao/fetchers
    candidates.append(here.parents[1] / "fetchers")
    for parent in here.parents:
        candidates.append(parent / "fetchers")
    candidates.append(Path.cwd() / "fetchers")
    for cand in candidates:
        if cand.is_dir() and (cand / "_shared").is_dir():
            return cand
    raise FileNotFoundError(
        "未找到内置 ERP 抓取器目录 `fetchers/`，请确认在完整的啄客AI 仓库或正式安装环境内运行"
    )


def _resolve_fetcher_script(fetchers_root: Path, script_rel: str) -> Path:
    rel = script_rel.removeprefix("fetchers/")
    return fetchers_root / rel


def resolve_fetcher_spec(name: str) -> FetcherSpec:
    """按系统代号或中文别名解析抓取器规格。"""
    key = name.strip().lower().replace("_", "-").replace(" ", "")
    if key in _SPEC_BY_ID:
        return _SPEC_BY_ID[key]
    for spec in FETCHER_SPECS:
        for alias in spec.aliases:
            norm = alias.lower().replace("_", "-").replace(" ", "")
            if key == norm:
                return spec
    available = ", ".join(f"{s.system_id}({s.display_name})" for s in FETCHER_SPECS)
    raise ValueError(
        f"未识别的 ERP 系统「{name}」。当前已内置 {len(FETCHER_SPECS)} 个抓取器：{available}"
    )


def token_config_path(home_dir: Path, system_id: str) -> Path:
    return home_dir / "token_cache" / f"{system_id}_session.json"


def _parse_expiry_dt(raw: str) -> datetime | None:
    text = (raw or "").strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(text[:19], fmt).replace(tzinfo=UTC)
        except ValueError:
            continue
    return None


def _read_session_status(home_dir: Path, spec: FetcherSpec) -> dict[str, Any]:
    """Fail-closed 会话有效性判定：无有效过期时间或解析失败一律视为过期需重登。"""
    path = token_config_path(home_dir, spec.system_id)
    if not path.is_file():
        return {"has_session": False, "valid": False, "expires_at": None, "remaining_days": None}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {"has_session": True, "valid": False, "expires_at": None, "remaining_days": None}
    if not isinstance(data, dict):
        return {"has_session": True, "valid": False, "expires_at": None, "remaining_days": None}

    expires_at_raw: str | None = None
    if spec.system_id == "zhoupu":
        node = data.get("zhoupu")
        if not isinstance(node, dict):
            return {"has_session": True, "valid": False, "expires_at": None, "remaining_days": None}
        jwt_val = str(node.get("jwt") or "").strip()
        cid_val = str(node.get("cid") or "").strip()
        if not jwt_val or not cid_val:
            return {"has_session": True, "valid": False, "expires_at": None, "remaining_days": None}
        expires_at_raw = (
            str(node.get("expires_at") or "").strip()
            or _decode_jwt_exp_iso(jwt_val)
            or None
        )
    else:
        meta = data.get("_meta")
        if isinstance(meta, dict):
            for key in ("jwt_expiry", "expires_at", "jwt_expiry_cst", "expire_estimate"):
                val = str(meta.get(key) or "").strip()
                if val:
                    expires_at_raw = val
                    break

    if expires_at_raw:
        exp_dt = _parse_expiry_dt(expires_at_raw)
        if exp_dt is not None:
            delta = exp_dt - datetime.now(UTC)
            rem_days = round(delta.total_seconds() / 86400.0, 1)
            return {
                "has_session": True,
                "valid": delta.total_seconds() > 300,
                "expires_at": exp_dt.isoformat(),
                "remaining_days": max(0.0, rem_days),
            }

    # 无可解析过期时间时 fail-closed，避免骗老板「已登录」或复用僵尸会话
    return {
        "has_session": True,
        "valid": False,
        "expires_at": expires_at_raw,
        "remaining_days": None,
    }


def list_fetchers_status(home_dir: Path, repo_root: Path | None = None) -> list[dict[str, Any]]:
    """列出全部内置 ERP 抓取器及其成熟度分级与本地登录态。"""
    try:
        fetchers_root = find_repo_fetchers_root(repo_root)
    except FileNotFoundError:
        fetchers_root = None

    items: list[dict[str, Any]] = []
    for spec in FETCHER_SPECS:
        script_ok = bool(
            fetchers_root is not None
            and _resolve_fetcher_script(fetchers_root, spec.script_rel).is_file()
        )
        session_info = _read_session_status(home_dir, spec)
        items.append(
            {
                "system_id": spec.system_id,
                "display_name": spec.display_name,
                "aliases": list(spec.aliases),
                "auth_kind": spec.auth_kind,
                "maturity": spec.maturity,
                "default_host": spec.default_host,
                "required_fields": list(spec.required_fields),
                "script_ready": script_ok,
                "session": session_info,
                "notes": spec.notes,
            }
        )
    return items


def _ensure_secure_parent(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(path.parent, 0o700)


def _write_secure_json(path: Path, payload: dict[str, Any]) -> None:
    """原子 0600 + O_NOFOLLOW 安全写入（零 0644 竞争窗口，拒绝符号链接）。"""
    _ensure_secure_parent(path)
    if path.is_symlink():
        raise ValueError(f"安全拦截：拒绝写入符号链接目标 {path}")
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(6)}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    data = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    fd = os.open(str(tmp), flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            with contextlib.suppress(OSError):
                os.fsync(handle.fileno())
        with contextlib.suppress(OSError):
            os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except Exception:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise


def login_fetcher(
    system: str,
    *,
    home_dir: Path,
    creds: AutoFetchCredentials,
    headed: bool = True,
    manual: bool = False,
    timeout_sec: int = 240,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """为需要登录态/令牌的 ERP 执行本机自助登录并原子写入 0600 令牌缓存（明文密码绝不落盘）。"""
    spec = resolve_fetcher_spec(system)
    fetchers_root = find_repo_fetchers_root(repo_root)
    out_cfg = token_config_path(home_dir, spec.system_id)
    validated_host = validate_erp_host(spec, creds.host) if creds.host else ""

    if spec.system_id == "zhoupu":
        if creds.token and not manual:
            clean_jwt = _normalize_jwt_token(creds.token)
            exp_iso = _decode_jwt_exp_iso(clean_jwt)
            if not exp_iso:
                return {
                    "ok": False,
                    "system_id": spec.system_id,
                    "message": (
                        "令牌无效或缺少过期时间（exp），已拒绝落盘；"
                        "请确认在常用浏览器登录舟谱后复制的是 authorization Cookie 值"
                    ),
                }
            exp_dt = _parse_expiry_dt(exp_iso)
            if exp_dt is None or exp_dt <= datetime.now(UTC):
                return {
                    "ok": False,
                    "system_id": spec.system_id,
                    "expires_at": exp_iso,
                    "message": f"该舟谱令牌已过期（{exp_iso}），请重新登录获取新令牌",
                }
            cid_val, uid_val = _decode_jwt_ids(
                clean_jwt, cid_hint=creds.cid, uid_hint=creds.uid
            )
            if not cid_val:
                return {
                    "ok": False,
                    "system_id": spec.system_id,
                    "message": "已识别 JWT 但未能自动解出企业 CID，请补充 --cid 后重试",
                }
            payload = {
                "_meta": {
                    "software": "舟谱云管家",
                    "jwt_expiry": exp_iso,
                    "captured_at": datetime.now(UTC).isoformat(),
                    "login_mode": "token-supplied",
                },
                "data_source": "zhoupu",
                "zhoupu": {
                    "host": (validated_host or spec.default_host).rstrip("/"),
                    "cid": cid_val,
                    "uid": uid_val or "1",
                    "jwt": clean_jwt,
                    "expires_at": exp_iso,
                    "captured_at": datetime.now(UTC).isoformat(),
                    "login_mode": "token-supplied",
                },
            }
            _write_secure_json(out_cfg, payload)
            cid_masked = (
                f"{cid_val[:2]}***{cid_val[-2:]}" if len(cid_val) > 4 else "***"
            )
            return {
                "ok": True,
                "system_id": spec.system_id,
                "cid_masked": cid_masked,
                "uid": uid_val or "1",
                "expires_at": exp_iso,
                "config_path": str(out_cfg),
                "message": "舟谱 14 天只读令牌已校验并原子写入本机 0600 缓存",
            }
        assert spec.login_script_rel is not None
        login_script = _resolve_fetcher_script(fetchers_root, spec.login_script_rel)
        cmd = [
            sys.executable,
            str(login_script),
            "--out",
            str(out_cfg),
            "--timeout",
            str(timeout_sec),
            "--stdin-json",
        ]
        if validated_host:
            cmd += ["--host", validated_host]
        if creds.cid:
            cmd += ["--cid", creds.cid]
        if creds.uid:
            cmd += ["--uid", creds.uid]
        if manual:
            cmd.append("--manual")
        else:
            cmd.append("--headed" if headed else "--headless")

        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env.pop("SMB_ERP_PASSWORD", None)
        env.pop("SMB_ERP_ACCOUNT", None)
        stdin_payload = json.dumps(
            {
                "host": validated_host or spec.default_host,
                "account": "" if manual else creds.account,
                "password": "" if manual else creds.password,
            },
            ensure_ascii=False,
        )

        try:
            proc = subprocess.run(
                cmd,
                input=stdin_payload,
                env=env,
                stdout=subprocess.PIPE,
                stderr=None,  # 实时透传滑块验证提示至终端/AI 日志
                text=True,
                timeout=max(timeout_sec + 120, 300),
                check=False,
            )
        except subprocess.TimeoutExpired:
            return {
                "ok": False,
                "system_id": spec.system_id,
                "message": f"舟谱登录等待超过 {timeout_sec} 秒已超时，请重试并及时完成浏览器验证",
            }

        parsed: dict[str, Any] = {}
        for line in (proc.stdout or "").splitlines():
            if line.startswith("RESULT:"):
                with contextlib.suppress(json.JSONDecodeError):
                    parsed = json.loads(line.removeprefix("RESULT:"))
        if proc.returncode == 0 and parsed.get("ok"):
            return {
                "ok": True,
                "system_id": spec.system_id,
                "cid": parsed.get("cid") or parsed.get("cid_masked") or "",
                "uid": parsed.get("uid", ""),
                "expires_at": parsed.get("expires_at", ""),
                "config_path": str(out_cfg),
                "message": _redact_text(str(parsed.get("message") or "舟谱登录成功"), creds),
            }
        err_msg = _redact_text(
            str(
                parsed.get("message")
                or (proc.stdout or "").strip()[-400:]
                or "舟谱登录失败"
            ),
            creds,
        )
        return {
            "ok": False,
            "system_id": spec.system_id,
            "captcha_detected": bool(parsed.get("captcha_detected")),
            "error_code": str(parsed.get("error_code") or ""),
            "fallback_hint": str(parsed.get("fallback_hint") or ""),
            "message": err_msg,
        }

    if spec.auth_kind == "session_capture" and spec.login_script_rel:
        if not creds.account or not creds.password:
            return {
                "ok": False,
                "system_id": spec.system_id,
                "config_path": str(out_cfg),
                "message": (
                    f"{spec.display_name} 需要登录账号和密码"
                    "（建议在本地终端无回显交互输入或经 stdin 传入）"
                ),
            }
        if spec.system_id == "yonyou-tplus" and not validated_host:
            return {
                "ok": False,
                "system_id": spec.system_id,
                "config_path": str(out_cfg),
                "message": "用友 T+ 需要指定您的专属系统地址（--host 或 SMB_ERP_HOST）",
            }
        login_script = _resolve_fetcher_script(fetchers_root, spec.login_script_rel)
        _ensure_secure_parent(out_cfg)
        cmd = [
            sys.executable,
            str(login_script),
            "--company",
            "local-dealer",
            "--out",
            str(out_cfg),
        ]
        use_stdin_json = False
        if spec.system_id == "yifenxiao":
            cmd += ["--account", creds.account, "--stdin-json"]
            if validated_host:
                cmd += ["--login-url", validated_host]
            if headed:
                cmd.append("--headed")
            use_stdin_json = True
        elif spec.system_id == "yonyou-tplus":
            cmd += ["--phone", creds.account, "--app-home", validated_host]
            if headed:
                cmd.append("--headed")
        elif spec.system_id == "yongyou-haoyecai":
            cmd += ["--phone", creds.account, "--stdin-json"]
            if validated_host:
                cmd += ["--login-url", validated_host]
            if headed:
                cmd.append("--headed")
            use_stdin_json = True
        elif spec.system_id == "laiken-fengchi":
            cmd += ["--phone", creds.account]

        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        if use_stdin_json:
            env.pop("SMB_ERP_PASSWORD", None)
            stdin_data: str | None = json.dumps({"password": creds.password}, ensure_ascii=False)
        else:
            env["SMB_ERP_PASSWORD"] = creds.password
            stdin_data = None

        try:
            proc = subprocess.run(
                cmd,
                input=stdin_data,
                stdin=None if use_stdin_json else subprocess.DEVNULL,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=max(timeout_sec + 120, 300),
                check=False,
            )
        except subprocess.TimeoutExpired:
            return {
                "ok": False,
                "system_id": spec.system_id,
                "config_path": str(out_cfg),
                "message": f"{spec.display_name} 登录态捕获超时",
            }
        if proc.returncode == 0 and out_cfg.is_file():
            with contextlib.suppress(OSError):
                os.chmod(out_cfg, 0o600)
            return {
                "ok": True,
                "system_id": spec.system_id,
                "config_path": str(out_cfg),
                "message": f"{spec.display_name} 登录态捕获成功，已原子写入本机 0600 缓存",
            }
        err_msg = _redact_text(
            (proc.stderr or proc.stdout or "").strip()[-400:] or "会话捕获未完成",
            creds,
        )
        return {
            "ok": False,
            "system_id": spec.system_id,
            "config_path": str(out_cfg),
            "message": f"{spec.display_name} 会话捕获失败：{err_msg}",
        }

    return {
        "ok": True,
        "system_id": spec.system_id,
        "message": (
            f"{spec.display_name} 无需单独预抓会话，可直接执行 `smb fetch run {spec.system_id}`"
        ),
    }


def _build_ephemeral_config(
    spec: FetcherSpec, creds: AutoFetchCredentials, *, fetch_days: int
) -> dict[str, Any]:
    validated_host = validate_erp_host(spec, creds.host) if creds.host else ""
    if spec.system_id == "lakala":
        if not creds.account and not creds.token:
            raise ValueError("拉卡拉云掌柜需要账号密码或访问令牌")
        return {
            "data_source": "lakala",
            "fetch_days": fetch_days,
            "lakala": {
                "portal_url": (validated_host or spec.default_host).rstrip("/"),
                "username": creds.account,
                "password": creds.password,
                "access_token": creds.token,
                "fetch_days": fetch_days,
            },
        }
    if spec.system_id == "zhongke-b2b":
        if not creds.account or not creds.password:
            raise ValueError("中科 B2B 需要账号和密码")
        return {
            "data_source": "zksr_b2b",
            "fetch_days": fetch_days,
            "zksr_b2b": {
                "base_url": (validated_host or spec.default_host).rstrip("/"),
                "username": creds.account,
                "password": creds.password,
            },
        }
    if spec.system_id == "zhuhang":
        if not validated_host or not creds.account or not creds.password:
            raise ValueError("助航 ERP 需要系统地址、账号和密码")
        return {
            "data_source": "zhuhang_erp",
            "fetch_days": fetch_days,
            "zhuhang_erp": {
                "base_url": validated_host.rstrip("/"),
                "username": creds.account,
                "password": creds.password,
            },
        }
    if spec.system_id == "haobangni":
        if not validated_host or not creds.account or not creds.password:
            raise ValueError("好帮你 D 系列需要系统地址、账号和密码")
        return {
            "data_source": "haobangni",
            "fetch_days": fetch_days,
            "haobangni": {
                "base_url": validated_host.rstrip("/"),
                "username": creds.account,
                "password": creds.password,
            },
        }
    if spec.system_id == "qince":
        if not creds.erp_tenant or not creds.account or not creds.password:
            raise ValueError("勤策 SFA 需要企业账号、用户名和密码")
        return {
            "data_source": "qince_sfa",
            "fetch_days": fetch_days,
            "qince_sfa": {
                "base_url": validated_host or spec.default_host,
                "tenant": creds.erp_tenant,
                "username": creds.account,
                "password": creds.password,
                "department_prefix": "",
            },
        }
    raise ValueError(f"系统 {spec.system_id} 不使用临时密码配置")


def _run_fetcher_with_progress(
    cmd: list[str],
    *,
    env: dict[str, str],
    timeout_sec: int,
    creds: AutoFetchCredentials | None,
) -> tuple[int, str, str]:
    """运行抓取子进程并实时透传脱敏后的 stderr 进度，同时保留末尾诊断缓冲。"""
    proc = subprocess.Popen(
        cmd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
    )
    stdout_chunks: list[str] = []
    stderr_chunks: list[str] = []
    max_buf = 16_384

    def _drain(stream: Any, target: list[str], *, mirror_stderr: bool) -> None:
        if stream is None:
            return
        total_len = 0
        try:
            for line in stream:
                try:
                    safe_line = _redact_text(line, creds)
                except Exception:
                    safe_line = "[redaction-error]\n"
                if mirror_stderr:
                    with contextlib.suppress(Exception):
                        err_stream = sys.stderr
                        if err_stream is not None:
                            if hasattr(err_stream, "buffer") and err_stream.buffer is not None:
                                err_stream.buffer.write(
                                    safe_line.encode("utf-8", errors="replace")
                                )
                                err_stream.buffer.flush()
                            else:
                                err_stream.write(safe_line)
                                err_stream.flush()
                if len(safe_line) > max_buf:
                    safe_line = safe_line[-max_buf:]
                target.append(safe_line)
                total_len += len(safe_line)
                while total_len > max_buf and len(target) > 1:
                    dropped = target.pop(0)
                    total_len -= len(dropped)
        except Exception:
            pass
        finally:
            with contextlib.suppress(Exception):
                stream.close()

    t_out = threading.Thread(
        target=_drain,
        args=(proc.stdout, stdout_chunks),
        kwargs={"mirror_stderr": False},
        daemon=True,
    )
    t_err = threading.Thread(
        target=_drain,
        args=(proc.stderr, stderr_chunks),
        kwargs={"mirror_stderr": True},
        daemon=True,
    )
    t_out.start()
    t_err.start()
    try:
        rc = proc.wait(timeout=timeout_sec)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(OSError):
            proc.kill()
        with contextlib.suppress(Exception):
            proc.wait(timeout=5)
        t_out.join(timeout=2)
        t_err.join(timeout=2)
        raise
    t_out.join(timeout=5)
    t_err.join(timeout=5)
    return int(rc), "".join(stdout_chunks), "".join(stderr_chunks)


def run_auto_fetch(
    system: str,
    *,
    tenant_id: str,
    home_dir: Path,
    creds: AutoFetchCredentials,
    session: Session | None = None,
    session_factory: Callable[[], AbstractContextManager[Session]] | None = None,
    days: int = 90,
    start_date: str | None = None,
    end_date: str | None = None,
    out_dir: Path | None = None,
    dry_run: bool = False,
    import_to_db: bool = True,
    headed: bool = True,
    manual: bool = False,
    force_login: bool = False,
    allow_blocked: bool = False,
    allow_confirmed_update: bool = False,
    fetch_timeout_sec: int = 1800,
    repo_root: Path | None = None,
) -> AutoFetchResult:
    """一键执行：自动登录换令牌 → 只读抓取器拉三表 → 无损转译 → 后置短事务入库 PostgreSQL。"""
    spec = resolve_fetcher_spec(system)
    safe_tenant = validate_tenant_id(tenant_id)

    eff_end = end_date or _beijing_today().isoformat()
    default_start = (date.fromisoformat(eff_end) - timedelta(days=max(1, days))).isoformat()
    eff_start = start_date or default_start

    if out_dir is not None:
        target_dir = out_dir.expanduser().resolve()
    else:
        fetched_root = (home_dir / "fetched").resolve()
        target_dir = (fetched_root / spec.system_id / safe_tenant).resolve()
        if not target_dir.is_relative_to(fetched_root):
            raise ValueError("安全拦截：抓取输出路径超出受控目录范围")

    target_dir.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(target_dir, 0o700)

    lock_fd: int | None = None
    lock_path = target_dir / ".fetch.lock"
    try:
        import fcntl

        lock_fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(lock_fd)
            lock_fd = None
            return AutoFetchResult(
                ok=False,
                system_id=spec.system_id,
                display_name=spec.display_name,
                tenant_id=safe_tenant,
                out_dir=str(target_dir),
                dry_run=dry_run,
                stage="lock",
                message=f"目标目录 {target_dir} 正在被另一抓取任务占用，请等待完成后重试",
            )
    except ImportError:
        lock_fd = None

    login_reused = False
    tmp_cfg_dir: Path | None = None
    cfg_path_for_run: Path | None = None
    committed = False
    imported_summary: ImportSummary | None = None

    try:
        fetchers_root = find_repo_fetchers_root(repo_root)
        script_path = _resolve_fetcher_script(fetchers_root, spec.script_rel)
        if not script_path.is_file():
            return AutoFetchResult(
                ok=False,
                system_id=spec.system_id,
                display_name=spec.display_name,
                tenant_id=safe_tenant,
                out_dir=str(target_dir),
                dry_run=dry_run,
                stage="preflight",
                message=f"缺少内置抓取脚本：{spec.script_rel}",
            )

        if creds.host:
            validate_erp_host(spec, creds.host)

        # Step 1: 准备会话/临时凭据配置
        if spec.auth_kind == "jwt_browser":
            sess_status = _read_session_status(home_dir, spec)
            if (
                not force_login
                and not manual
                and sess_status["valid"]
                and not creds.token
            ):
                login_reused = True
                cfg_path_for_run = token_config_path(home_dir, spec.system_id)
            else:
                login_res = login_fetcher(
                    spec.system_id,
                    home_dir=home_dir,
                    creds=creds,
                    headed=headed,
                    manual=manual,
                    repo_root=repo_root,
                )
                if not login_res.get("ok"):
                    jwt_err_code = str(login_res.get("error_code") or "").strip()
                    jwt_fallback_hint = str(login_res.get("fallback_hint") or "").strip()
                    jwt_raw_msg = str(login_res.get("message") or "登录换取令牌失败")
                    if jwt_err_code and jwt_err_code not in jwt_raw_msg:
                        jwt_raw_msg = f"[{jwt_err_code}] {jwt_raw_msg}"
                    jwt_warns: list[str] = []
                    if jwt_fallback_hint:
                        jwt_warns.append(
                            f"建议降级动作({jwt_err_code or 'LOGIN_FAILED'}): {jwt_fallback_hint}"
                        )
                    return AutoFetchResult(
                        ok=False,
                        system_id=spec.system_id,
                        display_name=spec.display_name,
                        tenant_id=safe_tenant,
                        out_dir=str(target_dir),
                        dry_run=dry_run,
                        stage="login",
                        warnings=jwt_warns,
                        message=_redact_text(jwt_raw_msg, creds),
                    )
                cfg_path_for_run = token_config_path(home_dir, spec.system_id)
        elif spec.auth_kind == "direct_password":
            cfg_obj = _build_ephemeral_config(spec, creds, fetch_days=days)
            tmp_cfg_dir = Path(tempfile.mkdtemp(prefix=f"smb_fetch_{spec.system_id}_"))
            os.chmod(tmp_cfg_dir, 0o700)
            cfg_path_for_run = tmp_cfg_dir / "config.json"
            _write_secure_json(cfg_path_for_run, cfg_obj)
        elif spec.auth_kind == "session_capture":
            sess_path = token_config_path(home_dir, spec.system_id)
            sess_status = _read_session_status(home_dir, spec)
            if not force_login and sess_status["valid"] and sess_path.is_file():
                login_reused = True
                cfg_path_for_run = sess_path
            else:
                login_res = login_fetcher(
                    spec.system_id,
                    home_dir=home_dir,
                    creds=creds,
                    headed=headed,
                    manual=manual,
                    repo_root=repo_root,
                )
                if not login_res.get("ok"):
                    err_code = str(login_res.get("error_code") or "").strip()
                    fallback_hint = str(login_res.get("fallback_hint") or "").strip()
                    raw_msg = str(login_res.get("message") or "登录态捕获失败")
                    if err_code and err_code not in raw_msg:
                        raw_msg = f"[{err_code}] {raw_msg}"
                    warns: list[str] = []
                    if fallback_hint:
                        warns.append(f"建议降级动作({err_code or 'LOGIN_FAILED'}): {fallback_hint}")
                    return AutoFetchResult(
                        ok=False,
                        system_id=spec.system_id,
                        display_name=spec.display_name,
                        tenant_id=safe_tenant,
                        out_dir=str(target_dir),
                        dry_run=dry_run,
                        stage="login",
                        warnings=warns,
                        message=_redact_text(raw_msg, creds),
                    )
                cfg_path_for_run = sess_path
        elif spec.auth_kind == "local_package" and not creds.package_path:
            return AutoFetchResult(
                ok=False,
                system_id=spec.system_id,
                display_name=spec.display_name,
                tenant_id=safe_tenant,
                out_dir=str(target_dir),
                dry_run=dry_run,
                stage="preflight",
                message="管家婆 A8 需要传入数据包路径（--package-path 或 SMB_ERP_PACKAGE_PATH）",
            )

        # Step 2: 组装抓取命令并隔离运行（DEALER_DATA_DIR + --out-dir 双重隔离）
        date_range_note = ""
        explicit_range = start_date is not None or end_date is not None
        cmd: list[str]
        if spec.system_id == "zhoupu":
            assert cfg_path_for_run is not None
            cmd = [
                sys.executable,
                str(script_path),
                "--config",
                str(cfg_path_for_run),
                "--out-dir",
                str(target_dir),
                "--start-date",
                eff_start,
                "--end-date",
                eff_end,
            ]
            if dry_run:
                cmd.append("--dry-run")
        elif spec.system_id == "lakala":
            assert cfg_path_for_run is not None
            cmd = [
                sys.executable,
                str(script_path),
                "--config",
                str(cfg_path_for_run),
                "--data-dir",
                str(target_dir),
                "--start-date",
                eff_start,
                "--end-date",
                eff_end,
            ]
            if dry_run:
                cmd.append("--dry-run")
        elif spec.system_id == "zhongke-b2b":
            assert cfg_path_for_run is not None
            cmd = [
                sys.executable,
                str(script_path),
                "--config",
                str(cfg_path_for_run),
                "--out-dir",
                str(target_dir),
                "--start-date",
                eff_start,
                "--end-date",
                eff_end,
            ]
            if dry_run:
                cmd.append("--dry-run")
        elif spec.system_id == "zhuhang":
            assert cfg_path_for_run is not None
            cmd = [
                sys.executable,
                str(script_path),
                "--config",
                str(cfg_path_for_run),
                "--out-dir",
                str(target_dir),
                "--start",
                eff_start,
                "--end",
                eff_end,
            ]
            if dry_run:
                cmd.append("--dry-run")
        elif spec.system_id == "haobangni":
            assert cfg_path_for_run is not None
            cmd = [
                sys.executable,
                str(script_path),
                "--config",
                str(cfg_path_for_run),
                "--out-dir",
                str(target_dir),
                "--start-date",
                eff_start,
                "--end-date",
                eff_end,
            ]
            if dry_run:
                cmd.append("--dry-run")
            else:
                cmd.append("--resume")
        elif spec.system_id == "qince":
            assert cfg_path_for_run is not None
            if explicit_range:
                date_range_note = f"（提示：勤策按自然月 {eff_end[:7]} 抓取，不按自定义起止日切片）"
            if dry_run:
                cmd = [
                    sys.executable,
                    str(script_path),
                    "doctor",
                    "--config",
                    str(cfg_path_for_run),
                ]
            else:
                cmd = [
                    sys.executable,
                    str(script_path),
                    "refresh",
                    "--config",
                    str(cfg_path_for_run),
                    "--data-root",
                    str(target_dir),
                    "--task",
                    "monthly-customer-product",
                    "--month",
                    eff_end[:7],
                ]
        elif spec.system_id in {"yonyou-tplus", "yongyou-haoyecai"}:
            assert cfg_path_for_run is not None
            if explicit_range:
                date_range_note = (
                    f"（提示：{spec.display_name} 脚本当前按内置窗口抓取，"
                    "暂不支持自定义起止日过滤）"
                )
            cmd = [
                sys.executable,
                str(script_path),
                "--config",
                str(cfg_path_for_run),
                "--out-dir",
                str(target_dir),
            ]
            if dry_run:
                cmd.append("--dry-run")
        elif spec.system_id == "yifenxiao":
            assert cfg_path_for_run is not None
            cmd = [
                sys.executable,
                str(script_path),
                "--config",
                str(cfg_path_for_run),
                "--start-date",
                eff_start,
                "--end-date",
                eff_end,
            ]
            if dry_run:
                cmd.append("--dry-run")
        elif spec.system_id == "laiken-fengchi":
            assert cfg_path_for_run is not None
            if explicit_range:
                date_range_note = (
                    "（提示：来肯风驰脚本当前按内置窗口抓取，暂不支持自定义起止日过滤）"
                )
            cmd = [
                sys.executable,
                str(script_path),
                "--config",
                str(cfg_path_for_run),
                "--out-dir",
                str(target_dir),
            ]
            if dry_run:
                cmd.append("--dry-run")
        elif spec.system_id == "guanjiapo-a8":
            cmd = [
                sys.executable,
                str(script_path),
                "--file",
                creds.package_path,
                "--out-dir",
                str(target_dir),
            ]
            if dry_run:
                cmd.append("--dry-run")
        else:
            raise ValueError(f"未实现的抓取器运行分支: {spec.system_id}")

        env = os.environ.copy()
        env["DEALER_DATA_DIR"] = str(target_dir)
        env["SMB_SKIP_CONFIG_WRITE"] = "1"
        env["PYTHONUTF8"] = "1"
        env.pop("SMB_ERP_PASSWORD", None)
        env.pop("SMB_ERP_TOKEN", None)

        try:
            rc, raw_stdout, raw_stderr = _run_fetcher_with_progress(
                cmd,
                env=env,
                timeout_sec=fetch_timeout_sec,
                creds=creds,
            )
        except subprocess.TimeoutExpired:
            return AutoFetchResult(
                ok=False,
                system_id=spec.system_id,
                display_name=spec.display_name,
                tenant_id=safe_tenant,
                out_dir=str(target_dir),
                dry_run=dry_run,
                stage="fetch",
                login_reused=login_reused,
                message=(
                    f"{spec.display_name} 抓取超过 {fetch_timeout_sec} 秒已中止，"
                    "建议缩短 --days 分段拉取"
                ),
            )

        stdout_tail = _redact_text(raw_stdout.strip()[-1200:], creds)
        stderr_tail = _redact_text(raw_stderr.strip()[-1200:], creds)
        ok_exit = rc == 0 or (spec.system_id == "qince" and rc == 2)
        if not ok_exit:
            return AutoFetchResult(
                ok=False,
                system_id=spec.system_id,
                display_name=spec.display_name,
                tenant_id=safe_tenant,
                out_dir=str(target_dir),
                dry_run=dry_run,
                stage="fetch",
                login_reused=login_reused,
                message=(
                    f"{spec.display_name} 抓取返回非零退出码 {rc}。"
                    f"详情：{(stderr_tail or stdout_tail)[-300:]}"
                ),
                fetcher_stdout_tail=stdout_tail,
                fetcher_stderr_tail=stderr_tail,
            )

        if dry_run:
            return AutoFetchResult(
                ok=True,
                system_id=spec.system_id,
                display_name=spec.display_name,
                tenant_id=safe_tenant,
                out_dir=str(target_dir),
                dry_run=True,
                stage="dry_run",
                login_reused=login_reused,
                message=(
                    f"{spec.display_name} 连通与只读预检通过（dry-run 未写库）{date_range_note}"
                ),
                fetcher_stdout_tail=stdout_tail,
                fetcher_stderr_tail=stderr_tail,
            )

        # Step 3: 无损转译（实时库存快照日期默认取今日，绝不用历史 --end-date）
        live_export_range = (
            (eff_start, eff_end)
            if spec.system_id in {"zhoupu", "zhongke-b2b", "zhuhang", "haobangni", "yifenxiao"}
            else None
        )
        converted = _convert_bundle_for_spec(
            target_dir,
            spec=spec,
            tenant_id=safe_tenant,
            snapshot_date_fallback=_beijing_today().isoformat(),
            allow_blocked=allow_blocked,
            export_date_range=live_export_range,
        )
        if import_to_db:
            if session is not None:
                try:
                    imported_summary = import_package(
                        session,
                        converted.package,
                        allow_confirmed_update=allow_confirmed_update,
                    )
                    session.commit()
                    committed = True
                except Exception:
                    with contextlib.suppress(Exception):
                        session.rollback()
                    raise
            elif session_factory is not None:
                with session_factory() as db_sess:
                    try:
                        imported_summary = import_package(
                            db_sess,
                            converted.package,
                            allow_confirmed_update=allow_confirmed_update,
                        )
                        db_sess.commit()
                        committed = True
                    except Exception:
                        with contextlib.suppress(Exception):
                            db_sess.rollback()
                        raise
            else:
                raise RuntimeError("import_to_db=True 时必须传入数据库 Session 或 session_factory")

        success_res = _build_success_result(
            spec=spec,
            tenant_id=safe_tenant,
            target_dir=target_dir,
            login_reused=login_reused,
            converted=converted,
            summary=imported_summary,
            stdout_tail=stdout_tail,
            stderr_tail=stderr_tail,
        )
        if date_range_note:
            success_res.message = f"{success_res.message}{date_range_note}"
        return success_res
    except Exception as exc:
        err_stage = "imported_summary_error" if committed else "error"
        return AutoFetchResult(
            ok=False,
            system_id=spec.system_id,
            display_name=spec.display_name,
            tenant_id=safe_tenant,
            out_dir=str(target_dir),
            dry_run=dry_run,
            stage=err_stage,
            login_reused=login_reused,
            batch_id=imported_summary.batch_id if imported_summary is not None else None,
            message=_redact_text(str(exc), creds),
        )
    finally:
        if tmp_cfg_dir is not None and tmp_cfg_dir.exists():
            shutil.rmtree(tmp_cfg_dir, ignore_errors=True)
        if lock_fd is not None:
            with contextlib.suppress(OSError):
                import fcntl

                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            with contextlib.suppress(OSError):
                os.close(lock_fd)


def _convert_bundle_for_spec(
    bundle_dir: Path,
    *,
    spec: FetcherSpec,
    tenant_id: str,
    snapshot_date_fallback: str,
    allow_blocked: bool,
    export_date_range: tuple[str, str] | None = None,
) -> BundleConvertResult:
    """按系统路由到最精准的无损转译器：拉卡拉直走专用适配器（防取消单/退货双扣/WMS效期误判）。"""
    if spec.system_id == "lakala":
        from shangmao.connectors.adapters.dealer_bundle import _load_contract_summaries

        loaded_contracts, _ = _load_contract_summaries(
            bundle_dir, allow_corrupt=allow_blocked
        )
        if not allow_blocked:
            for src_name, summary_obj in loaded_contracts:
                if str(summary_obj.get("contract_status") or "").strip().lower() == "blocked":
                    blockers = summary_obj.get("blocking_errors") or []
                    detail = "；".join(str(x) for x in blockers[:5]) or "contract_status=blocked"
                    raise ValueError(
                        f"拉卡拉抓取产物契约校验未通过（{src_name} blocked）：{detail}；"
                        "请先修复后再导，或显式传入 --allow-blocked 排障"
                    )
        manifest: ConnectorManifest | None = None
        for cand_base in (
            config_directory(),
            Path.cwd() / "configs",
            Path(__file__).resolve().parents[3] / "configs",
        ):
            cand = cand_base / "connectors" / "lakala-yunzhanggui" / "manifest.yaml"
            if cand.is_file():
                manifest = load_manifest(cand)
                break
        if manifest is None:
            manifest = ConnectorManifest.model_validate(
                {
                    "schema_version": "1.0",
                    "connector_id": "lakala-yunzhanggui",
                    "system_code": "lakala-yunzhanggui",
                    "display_name": "拉卡拉云掌柜",
                    "version": "1.1.0",
                    "route": "A",
                    "mode": "file_import",
                    "read_only": True,
                    "capabilities": ["connector.file.import"],
                    "entrypoint": {"adapter": "lakala"},
                    "outputs": [
                        {"table": "customers", "stage": "L1", "grain": "master"},
                        {"table": "products", "stage": "L1", "grain": "master"},
                        {"table": "sales_orders", "stage": "L1", "grain": "header"},
                        {
                            "table": "sales_order_lines",
                            "stage": "L1",
                            "grain": "line",
                            "amount_unit": "yuan",
                        },
                    ],
                }
            )
        contract_snap_date: str | None = None
        for _src_name, summary_obj in loaded_contracts:
            for key in ("inventory_snapshot_date", "snapshot_date", "generated_at", "exported_at"):
                raw_d = str(summary_obj.get(key) or "").strip()
                if len(raw_d) >= 10 and raw_d[4:5] == "-" and raw_d[7:8] == "-":
                    contract_snap_date = raw_d[:10]
                    break
            if contract_snap_date:
                break
        res = load_lakala_package(
            bundle_dir,
            tenant_id=tenant_id,
            manifest=manifest,
            snapshot_date_fallback=contract_snap_date or snapshot_date_fallback,
        )
        if res.package is None:
            err_detail = "；".join(res.pre_errors) or "拉卡拉标准包转译失败"
            raise ValueError(err_detail)
        pkg = res.package
        receipt = res.reconciliation_receipt or {}
        files_meta = receipt.get("files_read") or []
        files_read = [
            str(item.get("file"))
            for item in files_meta
            if isinstance(item, dict) and item.get("file")
        ]
        source_rows = {tbl: len(rows) for tbl, rows in pkg.tables.items()}
        bdates = sorted(
            {
                str(r.get("business_date") or "")[:10]
                for tbl in ("sales_orders", "returns")
                for r in pkg.tables.get(tbl, [])
                if str(r.get("business_date") or "").strip()
            }
        )
        date_range = (bdates[0], bdates[-1]) if bdates else (None, None)
        has_cost = any(
            r.get("unit_cost") not in (None, "") for r in pkg.tables.get("sales_order_lines", [])
        )
        has_ret = bool(pkg.tables.get("return_lines")) or any(
            c.get("domain") == "returns" and c.get("status") == "complete" for c in pkg.coverage
        )
        return BundleConvertResult(
            package=pkg,
            files_read=files_read,
            source_rows=source_rows,
            date_range=date_range,
            disclosures=list(res.capability_disclosure),
            warnings=list(res.warnings),
            has_cost_data=has_cost,
            has_return_data=has_ret,
        )

    return build_standard_package_from_dealer_bundle(
        bundle_dir,
        tenant_id=tenant_id,
        source_system=spec.system_id,
        snapshot_date_fallback=snapshot_date_fallback,
        allow_blocked=allow_blocked,
        export_date_range=export_date_range,
    )


def read_existing_bundle(
    bundle_dir: Path, *, spec: FetcherSpec, tenant_id: str, allow_blocked: bool = False
) -> BundleConvertResult:
    """标准包导入与本机预检共用转译入口，保持采集日与批次摘要一致。"""
    # 旧版未写盘点日的库存文件重放时沿用文件采集时间，不补写为本次导入日。
    snapshot_file = bundle_dir / "inventory.csv"
    if not snapshot_file.is_file():
        snapshot_file = bundle_dir / "receivables.csv"
    fallback = (
        datetime.fromtimestamp(snapshot_file.stat().st_mtime, _CN_TZ).date()
        if snapshot_file.is_file() else _beijing_today()
    )
    return _convert_bundle_for_spec(
        bundle_dir,
        spec=spec,
        tenant_id=tenant_id,
        snapshot_date_fallback=fallback.isoformat(),
        allow_blocked=allow_blocked,
    )


def import_existing_bundle(
    bundle_dir: Path,
    *,
    system: str,
    tenant_id: str,
    session: Session | None,
    dry_run: bool = False,
    allow_blocked: bool = False,
    allow_confirmed_update: bool = False,
) -> AutoFetchResult:
    """将已有标准三表目录直接无损转译并导入本地 PostgreSQL 数据库。"""
    spec = resolve_fetcher_spec(system)
    safe_tenant = validate_tenant_id(tenant_id)
    converted = read_existing_bundle(
        bundle_dir, spec=spec, tenant_id=safe_tenant, allow_blocked=allow_blocked
    )
    if dry_run:
        precheck_package(converted.package)
        return AutoFetchResult(
            ok=True,
            system_id=spec.system_id,
            display_name=spec.display_name,
            tenant_id=safe_tenant,
            out_dir=str(bundle_dir),
            dry_run=True,
            stage="dry_run",
            message="标准三表字段预检通过（dry-run 未写库，未检查冻结期和重复批次）",
            files_read=converted.files_read,
            source_rows=converted.source_rows,
            date_range=converted.date_range,
            disclosures=converted.disclosures,
            warnings=converted.warnings,
        )
    if session is None:
        raise RuntimeError("正式导入时必须提供数据库 Session")
    try:
        summary = import_package(
            session,
            converted.package,
            allow_confirmed_update=allow_confirmed_update,
        )
        session.commit()
    except Exception:
        with contextlib.suppress(Exception):
            session.rollback()
        raise
    return _build_success_result(
        spec=spec,
        tenant_id=safe_tenant,
        target_dir=bundle_dir,
        login_reused=False,
        converted=converted,
        summary=summary,
        stdout_tail="",
        stderr_tail="",
    )


def _build_success_result(
    *,
    spec: FetcherSpec,
    tenant_id: str,
    target_dir: Path,
    login_reused: bool,
    converted: BundleConvertResult,
    summary: ImportSummary | None,
    stdout_tail: str,
    stderr_tail: str,
) -> AutoFetchResult:
    out_warnings = list(converted.warnings)
    backfill_diffs = list(summary.backfill_diffs) if summary is not None else []
    applied_status_changes = (
        list(summary.applied_status_changes) if summary is not None else []
    )
    updated_rows = dict(summary.updated_rows_per_table) if summary is not None else {}
    skipped_rows = dict(summary.skipped_existing_rows_per_table) if summary is not None else {}
    if summary is None:
        msg = f"{spec.display_name} 抓取成功，三表已落盘至 {target_dir}（跳过入库）"
    elif summary.skipped_as_duplicate:
        msg = (
            f"{spec.display_name} 标准包与批次 #{summary.batch_id} 重复，已跳过。"
            "本次未写库，也未重算旧账。"
        )
        if spec.system_id == "zhoupu":
            msg += "旧版可能混用档案进价，历史毛利仍需核对原单成本。"
    else:
        upd_lines = updated_rows.get("sales_order_lines", 0)
        upd_orders = updated_rows.get("sales_orders", 0)
        kept_lines = skipped_rows.get("sales_order_lines", 0)
        kept_orders = skipped_rows.get("sales_orders", 0)
        msg = (
            f"{spec.display_name} 一键拉取并入库成功（批次 #{summary.batch_id}）："
            f"销售单新增 {summary.rows_per_table.get('sales_orders', 0)} 单 / "
            f"明细新增 {summary.rows_per_table.get('sales_order_lines', 0)} 行 / "
            f"库存 {summary.rows_per_table.get('inventory_snapshots', 0)} 条 / "
            f"门店 {summary.rows_per_table.get('customers', 0)} 家"
        )
        if upd_orders or upd_lines:
            msg += f"；已授权更正：销售单 {upd_orders} 单 / 明细 {upd_lines} 行"
        if applied_status_changes:
            msg += f"；已应用状态变更 {len(applied_status_changes)} 条"
        if kept_orders or kept_lines:
            msg += f"；保留已有：销售单 {kept_orders} 单 / 明细 {kept_lines} 行"
        if backfill_diffs and not (upd_orders or upd_lines):
            msg += f"；待复核回补差异 {len(backfill_diffs)} 条（默认保留原单未覆盖）"
            out_warnings.append(
                "检测到已确认单回补差异，默认保留原单未覆盖"
                "（核对后如需更正可带 --allow-confirmed-update 重放）："
                + "；".join(backfill_diffs[:5])
            )
    return AutoFetchResult(
        ok=True,
        system_id=spec.system_id,
        display_name=spec.display_name,
        tenant_id=tenant_id,
        out_dir=str(target_dir),
        dry_run=False,
        stage="imported" if summary is not None else "fetched",
        message=msg,
        login_reused=login_reused,
        files_read=converted.files_read,
        source_rows=converted.source_rows,
        date_range=converted.date_range,
        disclosures=converted.disclosures,
        warnings=out_warnings,
        batch_id=summary.batch_id if summary is not None else None,
        skipped_as_duplicate=summary.skipped_as_duplicate if summary is not None else False,
        db_rows_per_table=dict(summary.db_rows_per_table) if summary is not None else {},
        updated_rows_per_table=updated_rows,
        skipped_existing_rows_per_table=skipped_rows,
        backfill_diffs=backfill_diffs,
        applied_status_changes=applied_status_changes,
        fetcher_stdout_tail=stdout_tail,
        fetcher_stderr_tail=stderr_tail,
    )
