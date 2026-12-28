"""看板参谋的角色本体装配与多源知识水化模块（零模型算账 + FORCE RLS + 岗位隔离）。

在 `build_advisor_draft` 的只读 RLS 事务内运行，将四大知识来源按权威优先级装配为
结构化的 `AdvisorKnowledgeItem` 列表（纯本地确定性，绝不发往外部大模型）：
1. 角色本体契约（`configs_v2/roles/{role}.yaml`）→ 明确立场、权责与红线；
2. 公司价值判断规则库（`kb_company_judgment_rules`）→ 对照本期实数做确定性 Decimal 冲突检核；
3. 经 5 秒确认的公司客户事实（`kb_company_customer_facts`）→ 仅在调用者 RLS 权限内读取；
4. 正向白名单授权行业洞见卡（`configs_v2/insight_cards/*.yaml`）→ 仅作核查思路与反例参考；
5. 角色工作记忆摘要（预警处置静默与诊断三态纠偏计数）→ 体现连续上下文感知。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import tempfile
import threading
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.api.cockpit_schemas import AdvisorKnowledgeItem
from shangmao.auth.viewer import ViewerContext
from shangmao.config import config_directory
from shangmao.knowledge.judgment_kb import (
    AUTHORITY_LABELS,
    DOMAIN_LABELS,
    consolidate_rule_findings,
    evaluate_judgment_conflicts,
    list_judgment_rules,
)
from shangmao.knowledge.v2_insight_cards import (
    InsightCardLibrary,
    InsightCardValidationError,
    load_insight_card_library,
    merge_insight_card_libraries,
    resolve_active_successor_card,
    retrieve_insight_cards,
)
from shangmao.roles.ontology import (
    ROLE_FORBIDDEN_TEXT_PATTERNS,
    RoleOntology,
    get_role_ontology,
    normalize_for_forbidden_scan,
    normalize_role_id,
)

logger = logging.getLogger(__name__)

_TENANT_ID_SAFE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_CARD_ID_SAFE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{2,63}$")
_CTRL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f\u2028\u2029]")
_REVOCATION_SCHEMA_VERSION = 1

_INTENT_SIGNAL_CODES: dict[str, tuple[str, ...]] = {
    "overview": ("action_loop", "sf_01", "demand_smoothing_and_reorder"),
    "alerts": ("sf_01", "sf_03", "store_churn_diagnostics", "action_loop"),
    "margin_waterfall": ("fee_double_count", "promo_roi", "wave1_finance"),
    "expenses": ("sf_01", "fee_double_count", "promo_roi"),
    "safety_floor": ("sf_01", "sf_03", "safety_floor", "master_dirty"),
    "attribution": ("store_churn_diagnostics", "demand_smoothing_and_reorder", "action_loop"),
    "today_actions": ("action_loop", "sf_01", "store_churn_diagnostics"),
    "top_products_customers": (
        "demand_smoothing_and_reorder",
        "store_churn_diagnostics",
        "action_loop",
    ),
    "inventory_expiry": ("sf_03", "master_dirty", "action_loop"),
    "growth_meta_diagnosis": (
        "store_churn_diagnostics",
        "demand_smoothing_and_reorder",
        "sf_01",
        "action_loop",
    ),
    "weekly": ("demand_smoothing_and_reorder", "action_loop"),
    "fulfillment": ("sf_03", "master_dirty"),
}

_FACT_RELEVANT_INTENTS: frozenset[str] = frozenset(
    {
        "overview",
        "alerts",
        "attribution",
        "top_products_customers",
        "today_actions",
        "growth_meta_diagnosis",
    }
)

_MEMORY_RELEVANT_INTENTS: frozenset[str] = frozenset(
    {
        "overview",
        "alerts",
        "today_actions",
        "growth_meta_diagnosis",
    }
)

_ROLE_LEAK_RE: dict[str, re.Pattern[str]] = {
    "sales": re.compile(
        r"已核毛利|毛利一|毛利二|前台毛利率|进价|成本价|单位成本|账面成本|库存估值"
        r"|在库账面估值|采购金额|价格倒挂|累计亏损|应收欠款|应收余额|费销比|期间总费用|单品费用投产"
    ),
    "ops": re.compile(
        r"已核毛利|毛利一|毛利二|前台毛利率|进价|成本价|单位成本|账面成本|库存估值"
        r"|在库账面估值|采购金额|价格倒挂|累计亏损|应收欠款|应收余额|费销比|期间总费用|单品费用投产"
    ),
    "scm": re.compile(
        r"已核毛利|毛利一|毛利二|前台毛利率|应收欠款|应收余额|费销比|期间总费用|单品费用投产"
    ),
}


@dataclass(frozen=True)
class HydratedRoleKnowledge:
    ontology: RoleOntology
    items: tuple[AdvisorKnowledgeItem, ...]
    conflict_count: int
    authoritative_company_rules: tuple[AdvisorKnowledgeItem, ...] = ()

    @property
    def all_company_rules(self) -> tuple[AdvisorKnowledgeItem, ...]:
        return self.authoritative_company_rules

    @property
    def company_rule_bans(self) -> tuple[AdvisorKnowledgeItem, ...]:
        return self.authoritative_company_rules


def _insight_cards_dir() -> Path:
    from shangmao.paths import v2_insight_cards_dir

    return v2_insight_cards_dir()


def _insight_cards_dir_fingerprint(
    cards_dir: Path,
) -> tuple[tuple[str, int, int, int, int, str], ...]:
    """为洞见卡目录计算防等长/保 mtime 修改的完整文件指纹。

    纳入 `(filename, st_ino, st_mtime_ns, st_ctime_ns, st_size, sha256)`，
    防止 `rsync -a` / `tar` 保留 mtime 或同大小覆盖导致缓存陈旧。
    """
    if not cards_dir.is_dir():
        return ()
    entries: list[tuple[str, int, int, int, int, str]] = []
    for path in sorted(cards_dir.glob("*.yaml")):
        try:
            st = path.stat()
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError:
            continue
        entries.append((path.name, st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size, digest))
    return tuple(entries)


@lru_cache(maxsize=16)
def _load_bundled_insight_library_by_fingerprint(
    cards_dir_str: str,
    as_of_iso: str,
    fingerprint: tuple[tuple[str, int, int, int, int, str], ...],
) -> InsightCardLibrary | None:
    if not fingerprint:
        return None
    cards_dir = Path(cards_dir_str)
    if not cards_dir.is_dir():
        return None
    eff_date = date.fromisoformat(as_of_iso)
    libs: list[InsightCardLibrary] = []
    for path in sorted(cards_dir.glob("*.yaml")):
        try:
            libs.append(
                load_insight_card_library(path, as_of_date=eff_date, allow_expired=True)
            )
        except InsightCardValidationError as exc:
            logger.warning(
                "行业洞见卡库文件 %s 校验失败，整库按 fail-closed 停用：%s",
                path.name,
                str(exc)[:160],
            )
            return None
    if not libs:
        return None
    if len(libs) == 1:
        return libs[0]
    try:
        return merge_insight_card_libraries(libs, library_name="advisor_bundled_licensed_insights")
    except InsightCardValidationError:
        return None


def _load_bundled_insight_library_cached(
    cards_dir_str: str,
    as_of_iso: str,
) -> InsightCardLibrary | None:
    cards_dir = Path(cards_dir_str)
    fp = _insight_cards_dir_fingerprint(cards_dir)
    return _load_bundled_insight_library_by_fingerprint(cards_dir_str, as_of_iso, fp)


@dataclass(frozen=True)
class TenantRevokedCardEntry:
    card_id: str
    reason: str
    revoked_by: str
    revoked_at: str


@dataclass(frozen=True)
class TenantRevocationState:
    tenant_id: str
    revoked_cards: Mapping[str, TenantRevokedCardEntry]
    corrupted: bool = False
    fail_closed_block_all: bool = False
    warning: str = ""


_TENANT_REVOCATION_LOCK = threading.Lock()
_TENANT_REVOCATION_IO_LOCK = threading.RLock()
_TENANT_REVOCATION_CACHE: dict[
    Path, tuple[tuple[int, int, int, str] | None, dict[str, TenantRevokedCardEntry]]
] = {}


@contextmanager
def _revocation_file_lock(lock_path: Path, *, exclusive: bool) -> Iterator[None]:
    """跨平台本地撤回文件锁（POSIX 用 fcntl.flock，Windows 回退进程内 RLock）。"""
    _fcntl: Any
    try:
        import fcntl as _fcntl
    except ImportError:
        _fcntl = None
    with _TENANT_REVOCATION_IO_LOCK:
        if _fcntl is None:
            yield
            return
        with open(lock_path, "a+", encoding="utf-8") as lock_fh:
            _fcntl.flock(lock_fh.fileno(), _fcntl.LOCK_EX if exclusive else _fcntl.LOCK_SH)
            try:
                yield
            finally:
                _fcntl.flock(lock_fh.fileno(), _fcntl.LOCK_UN)


def _validate_tenant_id_for_path(tenant_id: str) -> str:
    tid = str(tenant_id or "").strip()
    if not tid or ".." in tid or "/" in tid or "\\" in tid or not _TENANT_ID_SAFE_RE.fullmatch(tid):
        raise ValueError(f"非法 tenant_id：{tenant_id!r}")
    return tid


def _tenant_revocation_path(tenant_id: str, config_dir: Path | None = None) -> Path:
    """租户本地知识卡撤回屏蔽表路径（单机单实例部署边界，按租户分目录严格隔离）。

    独立存放于 `<config_dir>/knowledge_revocations/<tenant_dir>/`，避免与
    `egress.py` 的 `customers/`、`tenants/` 策略锁目录冲突；含冒号租户做跨平台哈希编码。
    """
    tid = _validate_tenant_id_for_path(tenant_id)
    dir_name = (
        f"enc_{hashlib.sha256(tid.encode('utf-8')).hexdigest()[:32]}" if ":" in tid else tid
    )
    rev_root = (config_directory(config_dir) / "knowledge_revocations").resolve()
    target = (rev_root / dir_name / "revoked_knowledge_cards.json").resolve()
    if not target.is_relative_to(rev_root):
        raise ValueError("租户撤回文件路径越界")
    return target


def _parse_tenant_revocation_payload(
    raw_bytes: bytes,
    expected_tenant_id: str,
) -> dict[str, TenantRevokedCardEntry]:
    doc = json.loads(raw_bytes.decode("utf-8"))
    if not isinstance(doc, dict):
        raise ValueError("root must be object")
    if doc.get("schema_version") != _REVOCATION_SCHEMA_VERSION:
        raise ValueError("invalid schema_version")
    if doc.get("tenant_id") != expected_tenant_id:
        raise ValueError("tenant_id mismatch")
    raw_cards = doc.get("revoked_cards")
    if not isinstance(raw_cards, dict):
        raise ValueError("revoked_cards must be object")
    out: dict[str, TenantRevokedCardEntry] = {}
    for key, val in raw_cards.items():
        if not isinstance(key, str) or not _CARD_ID_SAFE_RE.fullmatch(key):
            raise ValueError(f"invalid card_id key {key!r}")
        if not isinstance(val, dict):
            raise ValueError(f"invalid entry for {key!r}")
        cid = str(val.get("card_id") or "").strip()
        if cid != key:
            raise ValueError(f"mismatched card_id {cid!r} != {key!r}")
        reason = str(val.get("reason") or "").strip()
        revoked_by = str(val.get("revoked_by") or "").strip()
        revoked_at = str(val.get("revoked_at") or "").strip()
        if not reason or not revoked_by or not revoked_at:
            raise ValueError(f"incomplete revocation metadata for {key!r}")
        out[cid] = TenantRevokedCardEntry(
            card_id=cid,
            reason=reason[:200],
            revoked_by=revoked_by[:128],
            revoked_at=revoked_at[:64],
        )
    return out


def _read_tenant_revocation_locked(
    path: Path,
    tenant_id: str,
) -> TenantRevocationState:
    """在已持有目录锁或只读上下文下读取并缓存租户撤回表；损坏时 fail-closed。"""
    with _TENANT_REVOCATION_LOCK:
        cached = _TENANT_REVOCATION_CACHE.get(path)

    if not path.exists():
        with _TENANT_REVOCATION_LOCK:
            _TENANT_REVOCATION_CACHE[path] = (None, {})
        return TenantRevocationState(tenant_id=tenant_id, revoked_cards={})

    try:
        st = path.stat()
        raw_bytes = path.read_bytes()
        sig = (st.st_ino, st.st_mtime_ns, st.st_ctime_ns, hashlib.sha256(raw_bytes).hexdigest())
    except OSError as exc:
        logger.warning("读取租户 %s 知识撤回表失败（fail-closed）：%s", tenant_id, exc)
        if cached is not None and cached[0] is not None:
            return TenantRevocationState(
                tenant_id=tenant_id,
                revoked_cards=dict(cached[1]),
                corrupted=True,
                fail_closed_block_all=False,
                warning="租户本地撤回表读取失败，已保留上一份有效撤回状态",
            )
        return TenantRevocationState(
            tenant_id=tenant_id,
            revoked_cards={},
            corrupted=True,
            fail_closed_block_all=True,
            warning="租户本地撤回表读取失败，已按 fail-closed 暂停知识卡召回",
        )

    if cached is not None and cached[0] == sig:
        return TenantRevocationState(tenant_id=tenant_id, revoked_cards=dict(cached[1]))

    try:
        parsed = _parse_tenant_revocation_payload(raw_bytes, tenant_id)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        logger.warning("租户 %s 本地知识撤回表损坏（fail-closed）：%s", tenant_id, exc)
        if cached is not None and cached[0] is not None:
            return TenantRevocationState(
                tenant_id=tenant_id,
                revoked_cards=dict(cached[1]),
                corrupted=True,
                fail_closed_block_all=False,
                warning="租户本地撤回表 JSON 损坏，已保留上一份有效撤回状态",
            )
        return TenantRevocationState(
            tenant_id=tenant_id,
            revoked_cards={},
            corrupted=True,
            fail_closed_block_all=True,
            warning="租户本地撤回表 JSON 损坏且无历史有效状态，已按 fail-closed 暂停知识卡召回",
        )

    with _TENANT_REVOCATION_LOCK:
        _TENANT_REVOCATION_CACHE[path] = (sig, dict(parsed))
    return TenantRevocationState(tenant_id=tenant_id, revoked_cards=parsed)


def load_tenant_revoked_cards(
    tenant_id: str,
    config_dir: Path | None = None,
) -> TenantRevocationState:
    """读取当前租户本地知识卡撤回屏蔽表（跨租户物理隔离，按 stat+sha256 缓存）。"""
    tid = _validate_tenant_id_for_path(tenant_id)
    path = _tenant_revocation_path(tid, config_dir)
    if not path.parent.exists():
        return _read_tenant_revocation_locked(path, tid)
    lock_path = path.with_suffix(".json.lock")
    try:
        with _revocation_file_lock(lock_path, exclusive=False):
            return _read_tenant_revocation_locked(path, tid)
    except OSError:
        return _read_tenant_revocation_locked(path, tid)


def _atomic_write_tenant_revocations(
    path: Path,
    tenant_id: str,
    entries: Mapping[str, TenantRevokedCardEntry],
) -> None:
    payload = {
        "schema_version": _REVOCATION_SCHEMA_VERSION,
        "tenant_id": tenant_id,
        "revoked_cards": {
            cid: {
                "card_id": entry.card_id,
                "reason": entry.reason,
                "revoked_by": entry.revoked_by,
                "revoked_at": entry.revoked_at,
            }
            for cid, entry in sorted(entries.items())
        },
    }
    raw_bytes = (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode(
        "utf-8"
    )
    fd, tmp_name = tempfile.mkstemp(prefix=".revoked_kb_", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw_bytes)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise
    st = path.stat()
    sig = (st.st_ino, st.st_mtime_ns, st.st_ctime_ns, hashlib.sha256(raw_bytes).hexdigest())
    with _TENANT_REVOCATION_LOCK:
        _TENANT_REVOCATION_CACHE[path] = (sig, dict(entries))


def _assert_can_manage_revocations(viewer: ViewerContext) -> None:
    if viewer.is_demo:
        raise PermissionError("演示模式禁止修改知识卡撤回状态")
    if viewer.read_only_token:
        raise PermissionError("只读令牌禁止修改知识卡撤回状态")
    if normalize_role_id(viewer.role) not in {"boss", "admin"} and viewer.role != "admin":
        raise PermissionError("仅老板或管理员可维护本租户知识卡撤回列表")


def revoke_knowledge_card(
    *,
    viewer: ViewerContext,
    card_id: str,
    reason: str,
    config_dir: Path | None = None,
) -> TenantRevokedCardEntry:
    """本租户本地屏蔽指定行业知识卡（仅 boss/admin，tenant_id 严禁取自请求体）。"""
    _assert_can_manage_revocations(viewer)
    cid = str(card_id or "").strip()
    if not _CARD_ID_SAFE_RE.fullmatch(cid):
        raise ValueError(f"非法知识卡 ID：{card_id!r}")
    clean_reason = _CTRL_CHARS_RE.sub(" ", str(reason or "")).strip()
    if not clean_reason:
        raise ValueError("撤回原因不能为空")
    if len(clean_reason) > 200:
        clean_reason = clean_reason[:200]

    tid = _validate_tenant_id_for_path(viewer.tenant_id)
    path = _tenant_revocation_path(tid, config_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_suffix(".json.lock")
    with _revocation_file_lock(lock_path, exclusive=True):
        current = _read_tenant_revocation_locked(path, tid)
        if current.corrupted:
            raise ValueError("本租户知识撤回配置文件已损坏，请先人工修复后再写入")
        entries = dict(current.revoked_cards)
        entry = TenantRevokedCardEntry(
            card_id=cid,
            reason=clean_reason,
            revoked_by=str(viewer.user_id or viewer.role),
            revoked_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        )
        entries[cid] = entry
        _atomic_write_tenant_revocations(path, tid, entries)
        return entry


def restore_knowledge_card(
    *,
    viewer: ViewerContext,
    card_id: str,
    config_dir: Path | None = None,
) -> bool:
    """取消本租户对指定行业知识卡的本地屏蔽（仅解除租户本地屏蔽，不绕过随包静态撤回）。"""
    _assert_can_manage_revocations(viewer)
    cid = str(card_id or "").strip()
    if not _CARD_ID_SAFE_RE.fullmatch(cid):
        raise ValueError(f"非法知识卡 ID：{card_id!r}")
    tid = _validate_tenant_id_for_path(viewer.tenant_id)
    path = _tenant_revocation_path(tid, config_dir)
    if not path.exists():
        return False
    lock_path = path.with_suffix(".json.lock")
    with _revocation_file_lock(lock_path, exclusive=True):
        current = _read_tenant_revocation_locked(path, tid)
        if current.corrupted:
            raise ValueError("本租户知识撤回配置文件已损坏，请先人工修复后再写入")
        entries = dict(current.revoked_cards)
        removed = entries.pop(cid, None) is not None
        if removed:
            _atomic_write_tenant_revocations(path, tid, entries)
        return removed


def is_knowledge_card_revoked(
    card_id: str,
    *,
    tenant_id: str,
    config_dir: Path | None = None,
    library: InsightCardLibrary | None = None,
    as_of_date: date | None = None,
) -> tuple[bool, str]:
    """最终出站前对单个知识卡执行二次撤回复核（消除检索到输出间的 TOCTOU 窗口）。"""
    cid = str(card_id or "").strip()
    if not cid:
        return True, "empty_card_id"
    rev_state = load_tenant_revoked_cards(tenant_id, config_dir)
    if rev_state.fail_closed_block_all:
        return True, "revocation_store_corrupted"
    cid_fold = cid.casefold()
    for rkey, rentry in rev_state.revoked_cards.items():
        if rkey.casefold() == cid_fold:
            return True, f"tenant_revoked:{rentry.reason}"
    effective_date = as_of_date or date.today()
    card_library = library or _load_bundled_insight_library_cached(
        str(_insight_cards_dir()), effective_date.isoformat()
    )
    if card_library is None:
        return True, "library_unavailable"
    if any(r.casefold() == cid_fold for r in card_library.revoked_card_ids):
        return True, "library_revoked"
    for card in card_library.cards:
        if card.item_id.casefold() == cid_fold:
            if card.status != "active":
                return True, f"card_{card.status}"
            if (
                card.review_by_date < effective_date
                or card.license_entry.valid_until < effective_date
            ):
                return True, "card_expired"
            return False, ""
    return True, "card_removed_from_library"


def audit_evidence_revocations(
    refs: Sequence[Mapping[str, Any]],
    *,
    tenant_id: str,
    config_dir: Path | None = None,
    library: InsightCardLibrary | None = None,
    as_of_date: date | None = None,
    role: str = "boss",
) -> list[dict[str, Any]]:
    """无状态核查历史证据引用中的知识卡是否已被撤回、替代、过期或发生内容哈希漂移。"""
    effective_date = as_of_date or date.today()
    role_id = normalize_role_id(role)
    rev_state = load_tenant_revoked_cards(tenant_id, config_dir)
    card_library = library or _load_bundled_insight_library_cached(
        str(_insight_cards_dir()), effective_date.isoformat()
    )
    by_id = (
        {c.item_id.casefold(): c for c in card_library.cards}
        if card_library is not None
        else {}
    )
    lib_revoked = (
        {r.casefold() for r in card_library.revoked_card_ids}
        if card_library is not None
        else set()
    )
    tenant_revoked = {k.casefold(): v for k, v in rev_state.revoked_cards.items()}

    results: list[dict[str, Any]] = []
    for ref in refs:
        cid = str(ref.get("card_id") or ref.get("item_id") or "").strip()
        pinned_sha = str(ref.get("content_sha256") or "").strip()
        pinned_ver = str(ref.get("version") or "").strip()
        cid_fold = cid.casefold()
        item_res: dict[str, Any] = {
            "card_id": cid,
            "pinned_version": pinned_ver,
            "pinned_sha256": pinned_sha,
            "status": "valid",
            "reason": "",
            "superseded_by": "",
            "current_version": "",
            "current_sha256": "",
        }
        if not cid:
            item_res["status"] = "missing"
            item_res["reason"] = "缺少 card_id"
            results.append(item_res)
            continue
        if rev_state.fail_closed_block_all:
            item_res["status"] = "revocation_store_corrupted"
            item_res["reason"] = rev_state.warning
            results.append(item_res)
            continue
        if cid_fold in tenant_revoked:
            entry = tenant_revoked[cid_fold]
            item_res["status"] = "revoked_tenant"
            item_res["reason"] = entry.reason
            results.append(item_res)
            continue
        if cid_fold in lib_revoked:
            item_res["status"] = "revoked_pack"
            item_res["reason"] = "随包知识库已撤回该卡片"
            results.append(item_res)
            continue
        card = by_id.get(cid_fold)
        if card is None:
            item_res["status"] = "missing"
            item_res["reason"] = "当前知识库中已不存在该卡片"
            results.append(item_res)
            continue
        item_res["current_version"] = card.version
        item_res["current_sha256"] = card.content_sha256
        if card.status == "revoked":
            item_res["status"] = "revoked_pack"
            item_res["reason"] = card.revoked_reason or "卡片已被标记撤回"
        elif card.status == "superseded":
            item_res["status"] = "superseded"
            item_res["reason"] = card.revoked_reason or "卡片已被新版本替代"
            successor = (
                resolve_active_successor_card(
                    card_library,
                    card.item_id,
                    role=role_id,
                    as_of_date=effective_date,
                    revoked_card_ids=rev_state.revoked_cards.keys(),
                )
                if card_library is not None
                else None
            )
            item_res["superseded_by"] = successor.item_id if successor is not None else ""
        elif card.status == "archived":
            item_res["status"] = "archived"
            item_res["reason"] = card.revoked_reason or "卡片已归档停用"
        elif (
            card.review_by_date < effective_date
            or card.license_entry.valid_until < effective_date
        ):
            item_res["status"] = "expired"
            item_res["reason"] = "卡片已超过复审期或授权有效期"
        elif pinned_sha and pinned_sha != card.content_sha256:
            item_res["status"] = "content_drifted"
            item_res["reason"] = "卡片内容哈希已变更"
        results.append(item_res)
    return results


def _text_safe_for_role(text_val: str, role_id: str) -> bool:
    if not text_val:
        return True
    normalized = normalize_for_forbidden_scan(text_val)
    pat = _ROLE_LEAK_RE.get(role_id)
    if pat is not None and (pat.search(text_val) is not None or pat.search(normalized) is not None):
        return False
    role_pat = ROLE_FORBIDDEN_TEXT_PATTERNS.get(role_id)
    return not (
        role_pat is not None
        and (role_pat.search(text_val) is not None or role_pat.search(normalized) is not None)
    )


def _resolve_store_customer_id(
    session: Session,
    tenant_id: str,
    store_id: str,
) -> int | None:
    """把调用方传入的门店标识解析为 customer_id；解析不到返回 None。

    接受：customer_id 数字串、canonical_key、门店名或别名（在当前 RLS 权限内精确匹配）。
    解析失败即无关联目标，调用方必须返回空，严禁检索无关门店顶数。
    """
    sid = str(store_id or "").strip()
    if not sid:
        return None
    row = session.execute(
        text(
            "SELECT v.customer_id FROM v_canonical_customers v"
            " WHERE v.tenant_id = :t"
            "   AND (CAST(v.customer_id AS TEXT) = :sid"
            "        OR v.canonical_key = :sid"
            "        OR v.name = :sid"
            "        OR :sid = ANY(v.aliases))"
            " ORDER BY v.customer_id LIMIT 1"
        ),
        {"t": tenant_id, "sid": sid},
    ).first()
    return int(row[0]) if row is not None else None


def _query_recent_company_facts(
    session: Session,
    tenant_id: str,
    role_id: str,
    *,
    as_of_date: date | None = None,
    store_id: str | None = None,
    sku_id: str | None = None,
    limit: int = 2,
) -> list[AdvisorKnowledgeItem]:
    """经 5 秒确认的公司现场事实：先匹配当前门店与截数日，再按相关 SKU 收窄。

    - store_id 传入但解析不到可见门店时直接返回空（无本店证据即留空，绝不跨店顶数）；
    - as_of_date 为历史复盘截数日时，仅采用该日当日及之前已确认的事实；
    - sku_id 命中商品标签的事实保留，无任何商品标签的中性事实保留，其余 SKU 的事实剔除；
    - store_id 未传（公司级取证）时命中跨店记录，须另列适用条件说明。
    """
    has_store_scope = bool(str(store_id or "").strip())
    clauses = ["f.tenant_id = :t"]
    qparams: dict[str, Any] = {"t": tenant_id, "lim": limit * 3}
    if has_store_scope and store_id is not None:
        cid = _resolve_store_customer_id(session, tenant_id, store_id)
        if cid is None:
            return []
        clauses.append("f.customer_id = :cid")
        qparams["cid"] = cid
    if as_of_date is not None:
        clauses.append("(f.created_at AT TIME ZONE 'Asia/Shanghai')::date <= :as_of")
        qparams["as_of"] = as_of_date
    tag_join = ""
    sku = str(sku_id or "").strip()
    if sku:
        tag_join = (
            " LEFT JOIN kb_fact_product_tags ptag"
            " ON ptag.tenant_id = f.tenant_id AND ptag.fact_id = f.fact_id"
        )
        clauses.append("(ptag.canonical_sku = :sku OR ptag.canonical_sku IS NULL)")
        qparams["sku"] = sku
    rows = (
        session.execute(
            text(
                "SELECT DISTINCT f.fact_id, f.fact_text, f.speaker_role, f.created_at,"
                "       c.name AS customer_name"
                " FROM kb_company_customer_facts f"
                " JOIN std_customers c ON c.customer_id = f.customer_id"
                f"{tag_join}"
                f" WHERE {' AND '.join(clauses)}"
                " ORDER BY f.created_at DESC, f.fact_id DESC"
                " LIMIT :lim"
            ),
            qparams,
        )
        .mappings()
        .all()
    )
    # 跨店类比（公司级多门店取证）必须另列适用条件，防止被当成单一门店专属证据
    scope_note = "" if has_store_scope else "（适用条件：公司级多门店取证，非单一门店专属证据）"
    items: list[AdvisorKnowledgeItem] = []
    for r in rows:
        cname = str(r["customer_name"] or "客户").strip()
        ftxt = str(r["fact_text"] or "").strip()
        if not ftxt:
            continue
        speaker = str(r["speaker_role"] or "一线反馈").strip()
        summary = f"【{cname}】{ftxt}（来源：{speaker}）{scope_note}"
        if not _text_safe_for_role(summary, role_id):
            continue
        items.append(
            AdvisorKnowledgeItem(
                kind="company_fact",
                title=f"客户现场已核记录 · {cname}",
                summary=summary[:220],
                authority_label="经确认公司档案",
                source_ref=f"kb_fact:{int(r['fact_id'])}",
                conflict_flag=False,
            )
        )
        if len(items) >= limit:
            break
    return items


def _query_working_memory_summary(
    session: Session,
    tenant_id: str,
    role_id: str,
    *,
    as_of_date: date,
    store_id: str | None,
    sku_id: str | None,
) -> AdvisorKnowledgeItem | None:
    params = {"t": tenant_id, "as_of": as_of_date, "store": store_id, "sku": sku_id}
    disp_cnt = 0
    if not store_id and not sku_id:
        disp_cnt = int(
            session.scalar(
                text(
                    "SELECT COUNT(*) FROM ont_concept_params WHERE tenant_id=:t"
                    " AND concept_key='alert_radar_disposition' AND scope_filter='ACTIVE'"
                    " AND (confirmed_at AT TIME ZONE 'Asia/Shanghai')::date <= :as_of"
                ),
                params,
            )
            or 0
        )
    fb_cnt = int(
        session.scalar(
            text(
                "SELECT COUNT(*) FROM diag_feedbacks f JOIN diag_snapshots s"
                " ON s.tenant_id=f.tenant_id AND s.snapshot_id=f.snapshot_id"
                " WHERE f.tenant_id=:t AND f.feedback_date <= :as_of"
                " AND (CAST(:store AS text) IS NULL OR s.store_canonical_key=:store)"
                " AND (CAST(:sku AS text) IS NULL OR s.canonical_sku=:sku)"
            ),
            params,
        )
        or 0
    )
    parts: list[str] = []
    if disp_cnt > 0:
        parts.append(f"已有 {disp_cnt} 项历史预警处置/静默记忆生效中")
    if fb_cnt > 0:
        parts.append(f"已沉淀 {fb_cnt} 条一线三态纠偏记录待回测")
    if not parts:
        return None
    tail = f"（截至 {as_of_date.isoformat()}，不改动底层账本事实）。"
    summary = "；".join(parts) + tail
    if not _text_safe_for_role(summary, role_id):
        return None
    return AdvisorKnowledgeItem(
        kind="working_memory",
        title="岗位连续工作记忆",
        summary=summary,
        authority_label="可审计滚动记忆",
        source_ref="memory:dispositions_and_feedbacks",
        conflict_flag=False,
    )


def _query_active_process_exceptions(
    session: Session,
    tenant_id: str,
    role_id: str,
    *,
    as_of_date: date,
    limit: int = 2,
) -> list[AdvisorKnowledgeItem]:
    """Level 2：只读消费老板签认的合法流程特例白名单（严禁向 sales 暴露、严禁反向双写判断库）。"""
    if role_id == "sales":
        return []
    rows = session.execute(
        text(
            "SELECT exception_id, process_code, scope_type, scope_value, reason, review_by_date"
            " FROM ont_process_exceptions"
            " WHERE tenant_id = :t"
            "   AND status = 'active'"
            "   AND valid_from <= :d"
            "   AND review_by_date >= :d"
            " ORDER BY updated_at DESC, exception_id"
            " LIMIT :lim"
        ),
        {"t": tenant_id, "d": as_of_date, "lim": limit * 2},
    ).all()
    items: list[AdvisorKnowledgeItem] = []
    for eid, pcode, stype, sval, reason, rbd in rows:
        title = f"已签认流程特例白名单 · {pcode}"
        summary = f"作用域 {stype}:{sval} 已获老板签认合法豁免（复核期至 {rbd}）" + (
            f"，原因：{reason}" if str(reason or "").strip() else "。"
        )
        if not (_text_safe_for_role(title, role_id) and _text_safe_for_role(summary, role_id)):
            continue
        items.append(
            AdvisorKnowledgeItem(
                kind="process_exception",
                title=title,
                summary=summary[:260],
                authority_label="Level 2 · 合法流程白名单",
                source_ref=f"process_exception:{eid}",
                conflict_flag=False,
            )
        )
        if len(items) >= limit:
            break
    return items


def _query_company_process_baselines(
    session: Session,
    tenant_id: str,
    role_id: str,
    *,
    as_of_date: date,
    limit: int = 1,
) -> list[AdvisorKnowledgeItem]:
    """Level 3：只读消费经确认的本公司流程基线（ont_concept_params: process_baseline:*）。"""
    rows = session.execute(
        text(
            "SELECT concept_key, param_key, param_value, scope_filter"
            " FROM ont_concept_params"
            " WHERE tenant_id = :t"
            "   AND concept_key LIKE 'process_baseline:%'"
            "   AND (confirmed_at AT TIME ZONE 'Asia/Shanghai')::date <= :as_of"
            " ORDER BY confirmed_at DESC, concept_key, param_key"
            " LIMIT :lim"
        ),
        {"t": tenant_id, "as_of": as_of_date, "lim": limit * 3},
    ).all()
    items: list[AdvisorKnowledgeItem] = []
    for ckey, pkey, pval, sfilter in rows:
        proc = str(ckey).split("process_baseline:", 1)[1]
        title = f"本公司流程基线 · {proc}"
        summary = f"参数 {pkey}={pval}（作用域 {sfilter}，已由企业实测确认）。"
        if not (_text_safe_for_role(title, role_id) and _text_safe_for_role(summary, role_id)):
            continue
        items.append(
            AdvisorKnowledgeItem(
                kind="process_baseline",
                title=title,
                summary=summary[:240],
                authority_label="Level 3 · 本公司流程基线",
                source_ref=f"ont_concept_params:{ckey}:{pkey}:{sfilter}",
                conflict_flag=False,
            )
        )
        if len(items) >= limit:
            break
    return items


def _query_scoped_verifiable_exceptions(
    session: Session,
    tenant_id: str,
    role_id: str,
    *,
    as_of_date: date,
    store_id: str | None = None,
    category: str | None = None,
    sku_id: str | None = None,
    scope_type: str | None = None,
    scope_value: str | None = None,
) -> list[AdvisorKnowledgeItem]:
    """查询严格匹配当前主体范围与有效期的已签认流程特例（仅作为可复验授权依据）。"""
    if role_id == "sales":
        return []
    rows = session.execute(
        text(
            "SELECT exception_id, process_code, scope_type, scope_value, reason, review_by_date"
            " FROM ont_process_exceptions"
            " WHERE tenant_id = :t"
            "   AND status = 'active'"
            "   AND valid_from <= :d"
            "   AND review_by_date >= :d"
            " ORDER BY updated_at DESC, exception_id"
            " LIMIT 50"
        ),
        {"t": tenant_id, "d": as_of_date},
    ).all()
    if not rows:
        return []

    store_tokens: set[str] = set()
    if store_id and str(store_id).strip():
        sid = str(store_id).strip()
        store_tokens.add(sid.casefold())
        vrow = (
            session.execute(
                text(
                    "SELECT v.customer_id, v.canonical_key, v.name, v.aliases"
                    " FROM v_canonical_customers v"
                    " WHERE v.tenant_id = :t"
                    "   AND (CAST(v.customer_id AS TEXT) = :sid"
                    "        OR v.canonical_key = :sid"
                    "        OR v.name = :sid"
                    "        OR :sid = ANY(v.aliases))"
                    " ORDER BY v.customer_id LIMIT 1"
                ),
                {"t": tenant_id, "sid": sid},
            )
            .mappings()
            .first()
        )
        if vrow is not None:
            for val in (vrow["customer_id"], vrow["canonical_key"], vrow["name"]):
                if val is not None and str(val).strip():
                    store_tokens.add(str(val).strip().casefold())
            for al in vrow["aliases"] or ():
                if al and str(al).strip():
                    store_tokens.add(str(al).strip().casefold())

    cat_tok = str(category or "").strip().casefold()
    sku_tok = str(sku_id or "").strip().casefold()
    explicit_st = str(scope_type or "").strip().lower()
    explicit_sv = str(scope_value or "").strip().casefold()

    from shangmao.ontology.action_registry import ALLOWED_PROCESS_CODES

    out: list[AdvisorKnowledgeItem] = []
    for eid, pcode, stype, sval, reason, rbd in rows:
        pcode_str = str(pcode or "").strip()
        if pcode_str not in ALLOWED_PROCESS_CODES:
            continue
        st = str(stype or "").strip().lower()
        sv = str(sval or "").strip().casefold()
        matched = bool(
            (st == "company" and sv in {"*", "company", "all", ""})
            or (st == "customer" and store_tokens and sv in store_tokens)
            or (st == "category" and cat_tok and sv == cat_tok)
            or (st == "sku" and sku_tok and sv == sku_tok)
            or (explicit_st and st == explicit_st and (explicit_sv == sv or sv == "*"))
        )
        if not matched:
            continue
        title = f"已签认流程特例白名单 · {pcode_str}"
        summary = f"作用域 {stype}:{sval} 已获老板签认合法豁免（复核期至 {rbd}）" + (
            f"，原因：{reason}" if str(reason or "").strip() else "。"
        )
        item_obj = AdvisorKnowledgeItem(
            kind="process_exception",
            title=title,
            summary=summary,
            authority_label="Level 2 · 合法流程白名单",
            source_ref=f"process_exception:{eid}",
            conflict_flag=False,
        )
        object.__setattr__(item_obj, "_process_code", pcode_str)
        object.__setattr__(item_obj, "_scoped_as_of_date", as_of_date)
        out.append(item_obj)
    return out


KNOWLEDGE_TOPICS: frozenset[str] = frozenset(
    {
        "general",
        "credit_and_receivables",
        "inventory_and_expiry",
        "rebate_and_fees",
        "promotion_and_pricing",
        "store_churn",
        "demand_and_reorder",
        "assortment",
    }
)
KNOWLEDGE_INDUSTRIES: frozenset[str] = frozenset(
    {
        "fmcg",
        "beverage",
        "personal_care",
        "snacks",
        "grain_oil",
        "dairy",
        "alcohol",
        "mixed_fmcg",
    }
)
KNOWLEDGE_SCOPES: frozenset[str] = frozenset(
    {"company", "store", "sku", "category", "brand", "channel", "warehouse"}
)
KNOWLEDGE_SIGNAL_CODES: frozenset[str] = frozenset(
    {
        "sf_01",
        "sf_03",
        "sf_05",
        "sf_06",
        "safety_floor",
        "fee_double_count",
        "promo_roi",
        "wave1_finance",
        "waterfall_mix",
        "gross_margin_waterfall",
        "action_loop",
        "master_dirty",
        "demand_smoothing_and_reorder",
        "store_churn_diagnostics",
        "sellable_not_sold_whitespace",
        "apparent_churn_hidden_blocker",
    }
)
_TOPIC_SIGNAL_CODES: dict[str, tuple[str, ...]] = {
    "general": (
        "action_loop",
        "sf_01",
        "sf_03",
        "wave1_finance",
        "demand_smoothing_and_reorder",
        "store_churn_diagnostics",
    ),
    "credit_and_receivables": ("sf_01", "safety_floor"),
    "inventory_and_expiry": ("sf_03", "master_dirty"),
    "rebate_and_fees": ("fee_double_count", "wave1_finance"),
    "promotion_and_pricing": ("promo_roi", "wave1_finance"),
    "store_churn": ("store_churn_diagnostics", "action_loop", "sf_06"),
    "demand_and_reorder": ("demand_smoothing_and_reorder", "action_loop"),
    "assortment": ("demand_smoothing_and_reorder", "action_loop"),
}


def _no_applicable_knowledge(reason: str, as_of_date: date) -> dict[str, Any]:
    return {
        "tool": "query_advisor_knowledge",
        "status": "no_applicable_knowledge",
        "reason": reason,
        "evidence_domain": "knowledge_reference",
        "as_of_date": as_of_date.isoformat(),
        "cards": [],
        "evidence_refs": [],
    }


def query_advisor_knowledge(
    *,
    viewer: ViewerContext,
    topic: str = "general",
    industry: str = "fmcg",
    signal_codes: Sequence[str] = (),
    scope: str = "company",
    as_of_date: date | None = None,
    library: InsightCardLibrary | None = None,
    config_dir: Path | None = None,
) -> dict[str, Any]:
    """按受控分类检索授权框架；身份只取服务端 viewer，撤回过滤每次在缓存后必跑。"""
    effective_date = as_of_date or date.today()
    role_id = normalize_role_id(viewer.role)
    clean_topic = str(topic or "general").strip()
    clean_industry = str(industry or "fmcg").strip()
    clean_scope = str(scope or "company").strip()
    if (
        clean_topic not in KNOWLEDGE_TOPICS
        or clean_industry not in KNOWLEDGE_INDUSTRIES
        or clean_scope not in KNOWLEDGE_SCOPES
    ):
        return _no_applicable_knowledge("invalid_controlled_query", effective_date)
    requested_signals = tuple(dict.fromkeys(str(code).strip() for code in signal_codes if code))
    if any(code not in KNOWLEDGE_SIGNAL_CODES for code in requested_signals):
        return _no_applicable_knowledge("invalid_signal_code", effective_date)
    ontology = get_role_ontology(role_id)
    role_signals = frozenset(ontology.insight_signal_codes)
    if any(code not in role_signals for code in requested_signals):
        return _no_applicable_knowledge("unauthorized_signal", effective_date)
    signals = requested_signals or tuple(
        code for code in _TOPIC_SIGNAL_CODES.get(clean_topic, ()) if code in role_signals
    )
    if not signals:
        return _no_applicable_knowledge("no_authorized_signal", effective_date)
    card_library = library or _load_bundled_insight_library_cached(
        str(_insight_cards_dir()), effective_date.isoformat()
    )
    if card_library is None:
        return _no_applicable_knowledge("library_unavailable", effective_date)

    # 撤回过滤必须在库缓存之后、每次请求必跑（含租户隔离屏蔽表 + 随包撤回状态）
    rev_state = load_tenant_revoked_cards(viewer.tenant_id, config_dir)
    if rev_state.fail_closed_block_all:
        return _no_applicable_knowledge("revocation_store_corrupted", effective_date)
    revoked_fold = {r.casefold() for r in card_library.revoked_card_ids} | {
        cid.casefold() for cid in rev_state.revoked_cards
    }

    eligible = tuple(
        card
        for card in card_library.cards
        if card.status == "active"
        and card.item_id.casefold() not in revoked_fold
        and card.version
        and card.updated_at is not None
        and clean_industry in card.industries
        and clean_scope in card.scopes
        and (clean_topic == "general" or clean_topic in card.topics)
    )
    if not eligible:
        return _no_applicable_knowledge("out_of_scope", effective_date)
    filtered_library = InsightCardLibrary(
        schema_version=card_library.schema_version,
        library_name=card_library.library_name,
        cards=eligible,
        library_sha256=card_library.library_sha256,
        revoked_card_ids=card_library.revoked_card_ids,
    )
    selected: list[Any] = []
    seen_ids: set[str] = set()
    for signal in signals:
        bundle = retrieve_insight_cards(
            filtered_library,
            signal_code=signal,
            role=role_id,
            as_of_date=effective_date,
            max_cards=2,
            revoked_card_ids=rev_state.revoked_cards.keys(),
        )
        for card in bundle.cards:
            if card.item_id in seen_ids:
                continue
            safe_text = " ".join(
                [
                    card.title,
                    card.framing_hypothesis,
                    *card.applicable_conditions,
                    *card.verifiable_metric_signals,
                    *card.counter_examples,
                    card.source_scope or "",
                ]
            )
            if not _text_safe_for_role(safe_text, role_id):
                continue
            seen_ids.add(card.item_id)
            selected.append(card)
            if len(selected) >= 2:
                break
        if len(selected) >= 2:
            break
    if not selected:
        return _no_applicable_knowledge("no_applicable_knowledge", effective_date)

    cards: list[dict[str, Any]] = []
    evidence_refs: list[dict[str, str]] = []
    for index, card in enumerate(selected):
        card_sha = card.content_sha256
        cards.append(
            {
                "card_id": card.item_id,
                "title": card.title,
                "analysis_framework": {
                    "hypothesis": card.framing_hypothesis,
                    "applicable_conditions": list(card.applicable_conditions),
                    "verifiable_metric_signals": list(card.verifiable_metric_signals),
                },
                "counter_examples": list(card.counter_examples),
                "source": {
                    "source_kind": card.source_kind,
                    "source_ref": card.source_ref,
                    "source_scope": card.source_scope or "授权行业参考框架，非本公司实绩",
                },
                "license": {
                    "license_ref": card.license_ref,
                    "licensor": card.license_entry.licensor,
                },
                "version": card.version,
                "updated_at": card.updated_at.isoformat(),
                "valid_until": min(
                    card.review_by_date, card.license_entry.valid_until
                ).isoformat(),
            }
        )
        evidence_refs.append(
            {
                "tool": "query_advisor_knowledge",
                "json_path": f"$.cards[{index}].source.source_ref",
                "card_id": card.item_id,
                "source_ref": card.source_ref,
                "license_ref": card.license_ref,
                "version": card.version,
                "status": card.status,
                "content_sha256": card_sha,
                "evidence_domain": "knowledge_reference",
            }
        )
    return {
        "tool": "query_advisor_knowledge",
        "status": "ok",
        "evidence_domain": "knowledge_reference",
        "as_of_date": effective_date.isoformat(),
        "cards": cards,
        "evidence_refs": evidence_refs,
    }


def hydrate_advisor_knowledge(
    session: Session,
    *,
    tenant_id: str,
    role: str,
    intent: str,
    as_of_date: date,
    engine_mode: str,
    gross_margin_pct: Decimal | None = None,
    return_rate_pct: Decimal | None = None,
    active_inversion_count: int | None = None,
    active_ar_alert_count: int | None = None,
    distribution_pct: Decimal | None = None,
    observed_ar_days: int | Decimal | None = None,
    store_id: str | None = None,
    sku_id: str | None = None,
    category: str | None = None,
    brand: str | None = None,
    warehouse: str | None = None,
    dim_key: str | None = None,
    dim_node: str | None = None,
    scope_type: str | None = None,
    scope_value: str | None = None,
    restricted_scope: bool = False,
    include_industry_framing: bool = False,
    config_dir: Path | None = None,
) -> HydratedRoleKnowledge:
    """加载角色本体并装配本次回答对应的公司规则、现场事实、行业框架与工作记忆。

    可选取证范围参数（不传时保持既有公司级口径）：
    - store_id：当前门店标识（customer_id 数字串 / canonical_key / 门店名或别名）；
      传入但解析不到可见门店时，公司现场事实直接留空，绝不检索无关门店；
    - sku_id：相关 SKU（canonical_sku），用于收窄现场事实；
    - as_of_date 为必传截数日：历史复盘时仅采用当日已确认事实与已生效记忆。
    """
    role_id = normalize_role_id(role)
    ont = get_role_ontology(role_id)

    if engine_mode == "permission_denied" or intent == "help":
        return HydratedRoleKnowledge(ontology=ont, items=(), conflict_count=0)

    def _load_company_redlines(seen_refs: set[str]) -> list[AdvisorKnowledgeItem]:
        out_red: list[AdvisorKnowledgeItem] = []
        company_redlines = list_judgment_rules(
            session,
            tenant_id,
            role_id,
            domains=ont.judgment_domains,
            intent=intent,
            include_inactive=False,
            as_of_date=as_of_date,
            limit=100,
            scope_type="company",
            scope_value="*",
        )
        for comp_rule in company_redlines:
            if comp_rule.authority_level not in {"safety_floor", "company_rule"}:
                continue
            ref = f"judgment_rule:{comp_rule.rule_code}"
            if ref in seen_refs:
                continue
            comp_summary = comp_rule.rule_statement
            if not (
                _text_safe_for_role(comp_rule.title, role_id)
                and _text_safe_for_role(comp_summary, role_id)
            ):
                continue
            dom_lbl = DOMAIN_LABELS.get(comp_rule.domain, comp_rule.domain)
            auth_lbl = AUTHORITY_LABELS.get(comp_rule.authority_level, "公司规矩")
            red_item = AdvisorKnowledgeItem(
                kind="company_rule",
                title=f"{comp_rule.title}（{dom_lbl}）",
                summary=comp_summary,
                authority_label=f"{auth_lbl} · v{comp_rule.rule_version}",
                source_ref=ref,
                conflict_flag=False,
            )
            rule_sha = hashlib.sha256(
                f"{comp_rule.rule_code}|{comp_rule.rule_version}|{comp_rule.authority_level}|{comp_summary}".encode()
            ).hexdigest()
            object.__setattr__(red_item, "_authority_level", comp_rule.authority_level)
            object.__setattr__(red_item, "_rule_version", str(comp_rule.rule_version))
            object.__setattr__(red_item, "_rule_sha256", rule_sha)
            out_red.append(red_item)
            seen_refs.add(ref)
        return out_red

    eff_brand = str(brand or "").strip() or None
    if eff_brand is None and str(sku_id or "").strip():
        sku_clean = str(sku_id).strip()
        br_row = session.execute(
            text(
                "SELECT value_text FROM ont_entity_attributes"
                " WHERE tenant_id = :t AND entity_type = 'product'"
                "   AND attr_key = 'brand' AND entity_key = :sk"
                "   AND valid_from <= :as_of"
                "   AND (valid_to IS NULL OR valid_to >= :as_of)"
                " LIMIT 1"
            ),
            {"t": tenant_id, "sk": sku_clean, "as_of": as_of_date},
        ).scalar()
        if br_row and str(br_row).strip():
            eff_brand = str(br_row).strip()
        else:
            tag_row = session.execute(
                text(
                    "SELECT attr_tags FROM std_products"
                    " WHERE tenant_id = :t AND sku = :sk LIMIT 1"
                ),
                {"t": tenant_id, "sk": sku_clean},
            ).scalar()
            for tg in tag_row or ():
                m_br = re.match(r"^(?:brand|品牌)[:=](.+)$", str(tg).strip(), re.IGNORECASE)
                if m_br and m_br.group(1).strip():
                    eff_brand = m_br.group(1).strip()
                    break

    eff_scope_type = scope_type
    eff_scope_value = scope_value
    if (
        not eff_scope_type
        and str(dim_key or "").strip().lower() in {"channel", "route"}
        and str(dim_node or "").strip()
    ):
        eff_scope_type = str(dim_key).strip().lower()
        eff_scope_value = str(dim_node).strip()

    has_rule_matchable_scope = bool(
        str(category or "").strip()
        or str(eff_brand or "").strip()
        or str(store_id or "").strip()
        or str(sku_id or "").strip()
        or eff_scope_type
        or eff_scope_value
    )
    has_query_scope = bool(
        has_rule_matchable_scope
        or str(warehouse or "").strip()
        or str(dim_node or "").strip()
    )
    # Z-P1-06：即便受限或无销售/仅仓库切片不展示公司阈值卡片，也严禁清空公司级权威红线禁令集
    if (restricted_scope and not has_rule_matchable_scope) or (
        has_query_scope and not has_rule_matchable_scope
    ):
        auth_only = _load_company_redlines(set())
        return HydratedRoleKnowledge(
            ontology=ont,
            items=(),
            conflict_count=0,
            authoritative_company_rules=tuple(auth_only),
        )

    items: list[AdvisorKnowledgeItem] = []
    authoritative_items: list[AdvisorKnowledgeItem] = []
    conflict_count = 0

    # 1) 公司级价值判断知识库 + 确定性 Decimal 冲突检核
    rules = list_judgment_rules(
        session,
        tenant_id,
        role_id,
        domains=ont.judgment_domains,
        intent=intent,
        include_inactive=False,
        as_of_date=as_of_date,
        limit=100,
        scope_type=eff_scope_type,
        scope_value=eff_scope_value,
        category=category,
        brand=eff_brand,
        store_id=store_id,
        sku_id=sku_id,
    )
    checks = (
        rules
        if role_id in {"boss", "finance"}
        else [
            rule
            for rule in rules
            if not (
                {
                    "floor_margin_pct",
                    "zero_inversion_redline",
                    "block_overdue_credit",
                    "max_ar_days",
                }
                & rule.params.keys()
            )
        ]
    )
    findings = evaluate_judgment_conflicts(
        checks,
        gross_margin_pct=gross_margin_pct if role_id in {"boss", "finance"} else None,
        return_rate_pct=return_rate_pct,
        active_inversion_count=active_inversion_count if role_id in {"boss", "finance"} else None,
        active_ar_alert_count=active_ar_alert_count if role_id in {"boss", "finance"} else None,
        distribution_pct=distribution_pct,
        observed_ar_days=observed_ar_days if role_id in {"boss", "finance"} else None,
    )
    # 同一条规则的多项判据（如毛利底线 + 零倒挂）合并为一条：任一冲突优先，缺数单列，
    # 严禁「前半项冲突被后半项合规覆盖」（WO-49 K04）
    findings_by_code = {f.rule_code: f for f in consolidate_rule_findings(findings)}

    # 权威五级消费排序：
    # Level 0 资金安全带 > Level 1 老板签认公司硬规矩 > Level 2 老板签认流程白名单
    # > Level 3 本公司流程基线 > Level 4 授权行业参考框架（只读联合消费，绝不自动双写）
    auth_rank = {
        "safety_floor": 0,
        "company_rule": 1,
        "verified_pattern": 2,
        "industry_framing": 3,
    }
    ordered_rules = sorted(
        rules,
        key=lambda r: (
            auth_rank.get(r.authority_level, 2),
            0
            if (
                r.rule_code in findings_by_code
                and findings_by_code[r.rule_code].status == "conflict"
            )
            else 1,
            0 if intent in r.target_intents else 1,
        ),
    )
    added_rules = 0
    for rule in ordered_rules:
        finding = findings_by_code.get(rule.rule_code)
        is_conflict = finding is not None and finding.status == "conflict"
        if finding is not None:
            auth_summary = f"{finding.summary} 规矩原文：{rule.rule_statement}"
        else:
            auth_summary = rule.rule_statement
        summary = (
            f"{auth_summary}（例外：{rule.counter_example}）"
            if rule.counter_example
            else auth_summary
        )
        if not (_text_safe_for_role(rule.title, role_id) and _text_safe_for_role(summary, role_id)):
            continue
        dom_lbl = DOMAIN_LABELS.get(rule.domain, rule.domain)
        auth_lbl = AUTHORITY_LABELS.get(rule.authority_level, "公司规矩")
        rule_item = AdvisorKnowledgeItem(
            kind="company_rule",
            title=f"{rule.title}（{dom_lbl}）",
            summary=summary[:300],
            authority_label=f"{auth_lbl} · v{rule.rule_version}",
            source_ref=f"judgment_rule:{rule.rule_code}",
            conflict_flag=is_conflict,
        )
        rule_sha = hashlib.sha256(
            f"{rule.rule_code}|{rule.rule_version}|{rule.authority_level}|{auth_summary}".encode()
        ).hexdigest()
        object.__setattr__(rule_item, "_authority_level", rule.authority_level)
        object.__setattr__(rule_item, "_rule_version", str(rule.rule_version))
        object.__setattr__(rule_item, "_rule_sha256", rule_sha)
        # 完整未截断权威禁令集：保留全文（不拼 counter_example 反例文字，避免反例顶替审批）
        auth_rule_item = rule_item.model_copy(update={"summary": auth_summary})
        object.__setattr__(auth_rule_item, "_authority_level", rule.authority_level)
        object.__setattr__(auth_rule_item, "_rule_version", str(rule.rule_version))
        object.__setattr__(auth_rule_item, "_rule_sha256", rule_sha)
        authoritative_items.append(auth_rule_item)
        if is_conflict:
            conflict_count += 1
        if added_rules >= 2 and not is_conflict:
            continue
        items.append(rule_item)
        added_rules += 1

    # 局部范围查询（按品类/门店/SKU 切片）时：
    # - 数值阈值冲突检核与展示 items 仍严格只用本范围规则，绝不将公司整体数值阈值误套单店/单品；
    # - 但公司级权威红线禁令（safety_floor / company_rule）仍须并入 authoritative_company_rules，
    #   防止云端/BYOK 在门店/品类局部问句下给出违反全公司红线（如禁止延长赊销账期）的建议。
    if has_query_scope:
        seen_auth_refs = {it.source_ref for it in authoritative_items}
        authoritative_items.extend(_load_company_redlines(seen_auth_refs))

    # 将严格匹配当前查询范围与有效期的已签认流程特例（ont_process_exceptions）并入权威判定集
    authoritative_items.extend(
        _query_scoped_verifiable_exceptions(
            session,
            tenant_id,
            role_id,
            as_of_date=as_of_date,
            store_id=store_id,
            category=category,
            sku_id=sku_id,
            scope_type=eff_scope_type,
            scope_value=eff_scope_value,
        )
    )

    # 2) Level 2 合法流程白名单（仅管理岗可读，绝不暴露给 sales）与 Level 3 本公司流程基线
    if not restricted_scope and (
        intent in _FACT_RELEVANT_INTENTS or intent in ("fulfillment", "safety_floor")
    ):
        items.extend(
            _query_active_process_exceptions(
                session, tenant_id, role_id, as_of_date=as_of_date, limit=1
            )
        )
        items.extend(
            _query_company_process_baselines(
                session, tenant_id, role_id, as_of_date=as_of_date, limit=1
            )
        )

    cross_store_unsafe = (
        bool(str(category or "").strip() or str(sku_id or "").strip())
        and not str(store_id or "").strip()
    )

    # 3) 经 5 秒确认的公司客户事实（严格 RLS 隔离，永不读个人私库；按门店/截数日/SKU 过滤）
    if (
        not restricted_scope
        and not cross_store_unsafe
        and intent in _FACT_RELEVANT_INTENTS
        and "company_customer_facts" in ont.memory_sources
        and (intent != "growth_meta_diagnosis" or store_id)
    ):
        items.extend(
            _query_recent_company_facts(
                session,
                tenant_id,
                role_id,
                as_of_date=as_of_date,
                store_id=store_id,
                sku_id=sku_id,
                limit=2,
            )
        )

    # 4) Level 4 正向白名单授权行业洞见卡（默认不向对话界面暴露，仅在显式内部调用时水化）
    if not restricted_scope and include_industry_framing:
        rev_state = load_tenant_revoked_cards(tenant_id, config_dir)
        lib = (
            None
            if rev_state.fail_closed_block_all
            else _load_bundled_insight_library_cached(
                str(_insight_cards_dir()), as_of_date.isoformat()
            )
        )
        if lib is not None:
            intent_sigs = _INTENT_SIGNAL_CODES.get(intent, ())
            allowed_sigs = [s for s in intent_sigs if s in ont.insight_signal_codes]
            for sig in allowed_sigs:
                bundle = retrieve_insight_cards(
                    lib,
                    signal_code=sig,
                    role=role_id,
                    as_of_date=as_of_date,
                    max_cards=1,
                    revoked_card_ids=rev_state.revoked_cards.keys(),
                )
                if bundle.cards:
                    card = bundle.cards[0]
                    ce_txt = (
                        f" 注意反例：{card.counter_examples[0]}" if card.counter_examples else ""
                    )
                    summary = f"{card.framing_hypothesis}{ce_txt}"
                    if _text_safe_for_role(card.title, role_id) and _text_safe_for_role(
                        summary, role_id
                    ):
                        scope_lbl = card.source_scope or "行业授权参考框架（非本公司实绩）"
                        items.append(
                            AdvisorKnowledgeItem(
                                kind="industry_framing",
                                title=card.title,
                                summary=summary[:280],
                                authority_label=scope_lbl[:40],
                                source_ref=f"{card.item_id} ({card.license_ref})",
                                conflict_flag=False,
                            )
                        )
                        break

    # 4) 岗位连续工作记忆摘要
    if (
        not restricted_scope
        and not cross_store_unsafe
        and intent in _MEMORY_RELEVANT_INTENTS
        and (
            "alert_dispositions" in ont.memory_sources
            or "diagnosis_feedbacks" in ont.memory_sources
        )
    ):
        mem_item = _query_working_memory_summary(
            session,
            tenant_id,
            role_id,
            as_of_date=as_of_date,
            store_id=store_id,
            sku_id=sku_id,
        )
        if mem_item is not None:
            items.append(mem_item)

    return HydratedRoleKnowledge(
        ontology=ont,
        items=tuple(items[:6]),
        conflict_count=conflict_count,
        authoritative_company_rules=tuple(authoritative_items),
    )
