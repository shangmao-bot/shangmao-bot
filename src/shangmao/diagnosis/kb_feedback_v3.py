"""商贸Bot 知识库双向脱敏回流 Phase 1 实现（v3.0.0 离线导出、Fail-Closed 出口闸与签认留痕）。

严格遵循 v1.3 契约 Phase 1 最小安全边界：
1. 统一 Fail-Closed 出口闸：SMB_ZERO_EGRESS / pure_on_premise_template_only /
   未开启 SMB_KB_FEEDBACK_ENABLED=1 / config_dir 缺失时一律拒绝导出；
2. 强制校验 ontology_feedback_taxonomy_v1.yaml 与 .sha256 一致性（不匹配直接拒出）；
3. 仅允许 5 维粗化核心（erp_family 仅限纯治理卡隔离携带）与 24 项闭集机理标签；
4. 端内全量主数据词典扫描 + 零数字/中文数量词/货币门禁 + 禁客户端自编 T-cand-*；
5. 正式导出通过 POST 落库 diag_kb_export_approvals 签认留痕并置 mark_exported=True。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

import yaml
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from shangmao.auth.viewer import contains_sensitive_sales_keys
from shangmao.config import config_directory
from shangmao.diagnosis.flywheel_store import BOSS_APPROVAL_ROLES
from shangmao.eval_v2 import canonicalize_text
from shangmao.knowledge.v2_insight_cards import (
    _RE_CARD_ARABIC_OR_CURRENCY,
    _RE_CARD_CN_NUMERIC,
)
from shangmao.paths import v2_specs_dir
from shangmao.remote_brain.client import ensure_local_ed25519_keypair, is_zero_egress_locked
from shangmao.v2_runtime import load_v2_runtime_context

WIRE_PAYLOAD_VERSION = "3.0.0"
DEFAULT_MAX_TEXT_CHARS = 120
MAX_ITEMS_PER_PACK = 50


def resolve_instance_secret() -> str:
    """获取本机实例密钥（SMB_INSTANCE_SECRET>=16位，否则从 Ed25519 私钥做 HMAC 域分离派生）。"""
    if "SMB_INSTANCE_SECRET" in os.environ:
        env_sec = os.environ.get("SMB_INSTANCE_SECRET", "").strip()
        if len(env_sec) < 16:
            raise ValueError("SMB_INSTANCE_SECRET 长度不足 16 位，拒绝静默回退")
        return env_sec
    default_key = str(Path.home() / ".shangmao" / "instance_ed25519.key")
    key_path = Path(os.environ.get("SMB_INSTANCE_KEY_PATH", default_key))
    priv, _pub, _fp = ensure_local_ed25519_keypair(key_path)
    from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat

    raw = priv.private_bytes(
        encoding=Encoding.Raw, format=PrivateFormat.Raw, encryption_algorithm=NoEncryption()
    )
    return hmac.new(raw, b"smb_kb_feedback_hmac_kdf_v1", hashlib.sha256).hexdigest()

_RE_INSTANCE_PSEUDO_ID = re.compile(r"^smb_inst_[0-9a-f]{16}$")
_RE_MECH_RECORD_ID = re.compile(r"^smb:mech:[0-9a-f]{12}$")
_RE_TOOL_REF = re.compile(r"^smb:tool:[0-9a-f]{12}$")
_RE_SOURCE_MONTH = re.compile(r"^\d{4}-(?:0[1-9]|1[0-2])$")
_RE_OBSERVED_QUARTER = re.compile(r"^\d{4}-Q[1-4]$")
_RE_TCAND_FORBIDDEN = re.compile(r"T-cand-\d{1,6}", re.IGNORECASE)
_RE_PHONE = re.compile(r"(?<!\d)(?:\+?86[\s\-]?)?1[3-9]\d[\s\-]?\d{4}[\s\-]?\d{4}(?!\d)")
_RE_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_RE_URL_OR_PATH = re.compile(r"(?:https?://|file://|\x2fUsers\x2f|\x2fVolumes\x2f|\\\\[A-Za-z0-9_.-]+)")
_RE_PCT = re.compile(r"(?:\d+(?:\.\d+)?\s*%|百分之[零〇一二两三四五六七八九十百千万亿]+)")
_RE_SELF_NUM_OR_CURRENCY = re.compile(r"\d|[¥$￥€£]")
_RE_SELF_CN_NUM = re.compile(
    r"百分之[零〇一二两三四五六七八九十百千万亿]+"
    r"|(?:[零〇一二两三四五六七八九十百千]+[十百千万亿]"
    r"|[十数几余][十百千万亿]"
    r"|[零〇一二两三四五六七八九十百千]+[点\.][零〇一二两三四五六七八九十]+"
    r"|[零〇一二两三四五六七八九十百千]+(?:%|成|倍|万|亿|元|块|分|箱|瓶|件|单|家|天|日|月|年|个点|个百分点|笔|次))"
)

_DEFAULT_SPECS_DIR = v2_specs_dir()


def _canonical_json(data: Any) -> str:
    return json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def compute_payload_sha256(data: Any) -> str:
    """计算结构化载荷的确定性 SHA-256。"""
    return hashlib.sha256(_canonical_json(data).encode("utf-8")).hexdigest()


def load_locked_feedback_taxonomy(
    specs_dir: Path | None = None,
) -> tuple[dict[str, Any], str]:
    """读取并强校验双仓同源 YAML 与 .sha256 哈希锁（任何失配立即拒出）。"""
    base = specs_dir or _DEFAULT_SPECS_DIR
    yaml_path = base / "ontology_feedback_taxonomy_v1.yaml"
    sha_path = base / "ontology_feedback_taxonomy_v1.sha256"
    if not yaml_path.is_file() or not sha_path.is_file():
        raise PermissionError("403: 缺少 ontology_feedback_taxonomy_v1.yaml 或 .sha256 哈希锁文件")
    raw_bytes = yaml_path.read_bytes()
    actual_sha = hashlib.sha256(raw_bytes).hexdigest()
    expected_sha = sha_path.read_text(encoding="utf-8").strip().lower()
    if not actual_sha or actual_sha != expected_sha:
        raise PermissionError(
            f"403: 分类规范哈希锁失配（actual={actual_sha[:12]} != "
            f"expected={expected_sha[:12]}），拒绝导出"
        )
    loaded = yaml.safe_load(raw_bytes.decode("utf-8"))
    if not isinstance(loaded, dict):
        raise ValueError("ontology_feedback_taxonomy_v1.yaml 格式非法")
    return loaded, actual_sha


def check_kb_feedback_export_gate(
    tenant_id: str,
    *,
    config_dir: Path | None = None,
) -> None:
    """Phase 1 统一 Fail-Closed 知识库回流出口闸（缺目录或租户策略锁文件一律拒出）。"""
    zero_egress = os.environ.get("SMB_ZERO_EGRESS", "").strip().lower()
    if zero_egress in {"1", "true", "yes", "on"}:
        raise PermissionError("403: 已启用全局零外传开关 SMB_ZERO_EGRESS，物理禁止知识库回流导出")
    opt_in = os.environ.get("SMB_KB_FEEDBACK_ENABLED", "").strip().lower()
    if opt_in not in {"1", "true", "yes", "on"}:
        raise PermissionError(
            "403: 当前处于纯开源本地自治模式（SMB_KB_FEEDBACK_ENABLED 未开启），禁止外发导出"
        )
    resolved_cfg = config_dir if config_dir is not None else config_directory()
    if not resolved_cfg.is_dir():
        raise PermissionError("403: 缺少租户策略配置目录（Fail-Closed），禁止导出")
    locked, reason = is_zero_egress_locked(tenant_id, config_dir=resolved_cfg)
    if locked:
        raise PermissionError(f"403: {reason}")
    tenant_dir = resolved_cfg / "customers" / tenant_id
    lock_path = tenant_dir / "effective_config.lock.yaml"
    if not tenant_dir.is_dir() or not lock_path.is_file():
        raise PermissionError(
            "403: 缺少租户策略锁文件 effective_config.lock.yaml（Fail-Closed），禁止导出"
        )
    v2_rt = load_v2_runtime_context(
        tenant_dir,
        allowed_root=resolved_cfg,
        expected_tenant_id=tenant_id,
    )
    if v2_rt is None or v2_rt.is_pure_on_premise:
        raise PermissionError(
            "403: 租户策略锁未就绪或处于 pure_on_premise_template_only，禁止导出"
        )


def derive_instance_pseudo_id(instance_secret: str) -> str:
    """由本机实例密钥派生 16 位十六进制伪实例锚点（不泄露租户真名）。"""
    secret = instance_secret.strip()
    if len(secret) < 16:
        raise ValueError("instance_secret 长度不足 16 位，无法派生安全实例伪标识")
    digest = hmac.new(
        secret.encode("utf-8"),
        b"smb_kb_instance_anchor_v1",
        hashlib.sha256,
    ).hexdigest()
    return f"smb_inst_{digest[:16]}"


def make_salted_ref(prefix: str, instance_secret: str, canonical_key: str) -> str:
    """生成带实例密钥加盐 HMAC-12 的机理或工具提案引用 ID。"""
    if prefix not in {"smb:mech:", "smb:tool:"}:
        raise ValueError(f"不支持的回流引用前缀: {prefix}")
    secret = instance_secret.strip()
    if len(secret) < 16:
        raise ValueError("instance_secret 长度不足 16 位")
    msg = f"{prefix}:{canonical_key.strip()}".encode("utf-8")
    digest = hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()
    return f"{prefix}{digest[:12]}"


def collect_tenant_master_terms_db(
    session: Session,
    tenant_id: str,
    *,
    extra_terms: Iterable[str] = (),
) -> list[str]:
    """从当前租户库读取自有主体/供应商/往来方/客户/商品/员工/仓库名称，用于端内防泄密全字典扫描。"""
    terms: set[str] = set()

    def _add(val: Any) -> None:
        if isinstance(val, str):
            s = val.strip()
            if len(s) >= 2:
                terms.add(s)

    cust_rows = session.execute(
        text("SELECT name, external_code, aliases FROM std_customers WHERE tenant_id = :t"),
        {"t": tenant_id},
    ).all()
    for name, ext_code, aliases in cust_rows:
        _add(name)
        _add(ext_code)
        if isinstance(aliases, Sequence) and not isinstance(aliases, (str, bytes)):
            for alias in aliases:
                _add(alias)

    prod_rows = session.execute(
        text("SELECT sku, name FROM std_products WHERE tenant_id = :t"),
        {"t": tenant_id},
    ).all()
    for sku, pname in prod_rows:
        _add(sku)
        _add(pname)

    wh_rows = session.execute(
        text("SELECT name FROM std_warehouses WHERE tenant_id = :t"),
        {"t": tenant_id},
    ).all()
    for (wname,) in wh_rows:
        _add(wname)

    user_rows = session.execute(
        text("SELECT username, display_name, sales_rep_id FROM sys_users WHERE tenant_id = :t"),
        {"t": tenant_id},
    ).all()
    for uname, dname, rep_id in user_rows:
        _add(uname)
        _add(dname)
        _add(rep_id)

    party_rows = session.execute(
        text("SELECT name, party_code FROM ont_parties WHERE tenant_id = :t"),
        {"t": tenant_id},
    ).all()
    for pname, pcode in party_rows:
        _add(pname)
        _add(pcode)

    sup_rows = session.execute(
        text("SELECT DISTINCT supplier_name FROM std_purchase_orders WHERE tenant_id = :t"),
        {"t": tenant_id},
    ).all()
    for (sname,) in sup_rows:
        _add(sname)

    cp_rows = session.execute(
        text("SELECT DISTINCT counterparty FROM std_settlements WHERE tenant_id = :t"),
        {"t": tenant_id},
    ).all()
    for (cname,) in cp_rows:
        _add(cname)

    for raw_t in extra_terms:
        _add(raw_t)
    env_names = os.environ.get("SMB_TENANT_DISPLAY_NAMES", "")
    for part in env_names.split(","):
        _add(part)

    return sorted(terms, key=len, reverse=True)


def scan_export_text_fail_closed(
    text_val: str,
    *,
    master_terms: Iterable[str] = (),
    max_chars: int = DEFAULT_MAX_TEXT_CHARS,
) -> list[str]:
    """端内出厂自由文本强门禁：拦截超长、主数据、全角/阿拉伯/中文数字、货币或联系方式。"""
    s = unicodedata.normalize("NFKC", str(text_val or "")).strip()
    if not s:
        return ["empty_text"]
    reasons: list[str] = []
    if len(s) > max_chars:
        reasons.append(f"text_exceeds_{max_chars}_chars")
    norm = unicodedata.normalize("NFKC", canonicalize_text(s))
    lowered = norm.lower()

    if _RE_PHONE.search(norm) or _RE_EMAIL.search(lowered) or _RE_URL_OR_PATH.search(norm):
        reasons.append("pii_or_path_detected")
    if _RE_TCAND_FORBIDDEN.search(norm):
        reasons.append("forbidden_client_tcand_code")
    if (
        _RE_CARD_ARABIC_OR_CURRENCY.search(norm)
        or _RE_CARD_CN_NUMERIC.search(norm)
        or _RE_PCT.search(norm)
        or _RE_SELF_NUM_OR_CURRENCY.search(norm)
        or _RE_SELF_CN_NUM.search(norm)
    ):
        reasons.append("numeric_or_currency_forbidden")

    for term in master_terms:
        t = unicodedata.normalize("NFKC", canonicalize_text(str(term or ""))).strip().lower()
        if len(t) < 2:
            continue
        if t.isascii() and t.isalnum() and len(t) <= 4:
            if re.search(r"(?<![a-z0-9])" + re.escape(t) + r"(?![a-z0-9])", lowered):
                reasons.append("master_entity_leak")
                break
        elif t in lowered:
            reasons.append("master_entity_leak")
            break
    return reasons


def _extract_allowed_codes(spec: Mapping[str, Any]) -> dict[str, set[str]]:
    dims = spec["dimensions"]
    cat_l1 = {str(c["code"]) for c in dims["industry_category"]["enums"]["category_tree"]}
    ch_l1 = {str(c["code"]) for c in dims["store_channel"]["enums"]["channel_tree"]}
    scale = {str(c["code"]) for c in dims["dealer_profile"]["enums"]["scale_band_coarse"]}
    layer = {str(x) for x in dims["ontology_domain"]["enums"]["ontology_layer"]}
    city_3 = {str(c["code"]) for c in dims["geo"]["enums"]["city_tier_3band"]}
    erp = {str(x) for x in dims["erp_connector_profile"]["enums"]["erp_family"]}
    strategy = {str(x) for x in dims["ontology_domain"]["enums"]["strategy_domain"]}
    kform = {str(x) for x in dims["ontology_domain"]["enums"]["knowledge_form"]}
    tags = {str(t["code"]) for t in dims["ontology_domain"]["enums"]["mechanism_chain_tags"]}
    roles = set(dims["role_perspectives"]["enums"]["five_roles"].keys())
    return {
        "category_l1_code": cat_l1,
        "channel_l1_code": ch_l1,
        "scale_band_coarse": scale,
        "ontology_layer": layer,
        "city_tier_3band": city_3,
        "erp_family": erp,
        "strategy_domain": strategy,
        "knowledge_form": kform,
        "mechanism_chain_tags": tags,
        "primary_roles": roles,
    }


def validate_and_build_v3_pack(
    *,
    instance_secret: str,
    raw_items: Sequence[Mapping[str, Any]],
    master_terms: Iterable[str] = (),
    specs_dir: Path | None = None,
    reciprocal_mode: str = "reciprocal_industry_pool",
) -> dict[str, Any]:
    """校验并构建 Phase 1 v3.0.0 脱敏离线导出包（任何硬门禁不通过即 Fail-Closed 抛 ValueError）。"""
    if reciprocal_mode != "reciprocal_industry_pool":
        raise ValueError("仅双向授权共创模式（reciprocal_industry_pool）可构建导出包")
    spec, tax_sha = load_locked_feedback_taxonomy(specs_dir)
    allowed = _extract_allowed_codes(spec)
    forbidden_prefixes: tuple[str, ...] = tuple(
        str(p) for p in spec["namespace_contract"]["forbidden_prefixes"]
    )
    inst_id = derive_instance_pseudo_id(instance_secret)
    if not _RE_INSTANCE_PSEUDO_ID.match(inst_id):
        raise ValueError("instance_pseudo_id 格式非法")
    if not raw_items:
        raise ValueError("待导出条目不能为空")
    if len(raw_items) > MAX_ITEMS_PER_PACK:
        raise ValueError(f"单次导出条目不能超过 {MAX_ITEMS_PER_PACK} 条")

    master_list = list(master_terms)
    built_items: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for idx, item in enumerate(raw_items):
        core = item.get("export_core")
        meta = item.get("ontology_meta")
        body = item.get("payload")
        if (
            not isinstance(core, Mapping)
            or not isinstance(meta, Mapping)
            or not isinstance(body, Mapping)
        ):
            raise ValueError(f"items[{idx}] 缺少 export_core / ontology_meta / payload")

        layer = str(core.get("ontology_layer") or "")
        cat_code = core.get("category_l1_code")
        ch_code = core.get("channel_l1_code")
        scale_code = str(core.get("scale_band_coarse") or "")
        city_code = core.get("city_tier_3band")
        erp_code = core.get("erp_family")

        if layer not in allowed["ontology_layer"]:
            raise ValueError(f"items[{idx}] 非法 ontology_layer: {layer!r}")
        if scale_code not in allowed["scale_band_coarse"]:
            raise ValueError(f"items[{idx}] 非法 scale_band_coarse: {scale_code!r}")

        if erp_code is not None:
            erp_str = str(erp_code)
            if erp_str not in allowed["erp_family"]:
                raise ValueError(f"items[{idx}] 非法 erp_family: {erp_str!r}")
            if layer not in {"data", "org"} or cat_code is not None or city_code is not None:
                raise ValueError(
                    f"items[{idx}] erp_family 仅限 data/org 治理卡且禁止与品类/城市线级混带"
                )
            if ch_code is not None and str(ch_code) not in allowed["channel_l1_code"]:
                raise ValueError(f"items[{idx}] 非法 channel_l1_code: {ch_code!r}")
        else:
            if str(cat_code or "") not in allowed["category_l1_code"]:
                raise ValueError(f"items[{idx}] 缺少或非法 category_l1_code: {cat_code!r}")
            if str(ch_code or "") not in allowed["channel_l1_code"]:
                raise ValueError(f"items[{idx}] 缺少或非法 channel_l1_code: {ch_code!r}")
            if str(city_code or "") not in allowed["city_tier_3band"]:
                raise ValueError(f"items[{idx}] 缺少或非法 city_tier_3band: {city_code!r}")

        strat = str(meta.get("strategy_domain") or "")
        kform = str(meta.get("knowledge_form") or "")
        if strat not in allowed["strategy_domain"]:
            raise ValueError(f"items[{idx}] 非法 strategy_domain: {strat!r}")
        if kform not in allowed["knowledge_form"]:
            raise ValueError(f"items[{idx}] 非法 knowledge_form: {kform!r}")

        tags = meta.get("mechanism_chain_tags")
        if not isinstance(tags, Sequence) or isinstance(tags, (str, bytes)):
            raise ValueError(f"items[{idx}] mechanism_chain_tags 必须为列表")
        tag_list = [str(t) for t in tags]
        if len(set(tag_list)) != len(tag_list):
            raise ValueError(f"items[{idx}] mechanism_chain_tags 存在重复标签")
        if not (1 <= len(tag_list) <= 5) or any(
            t not in allowed["mechanism_chain_tags"] for t in tag_list
        ):
            raise ValueError(f"items[{idx}] mechanism_chain_tags 须为 24 项闭集子集且数量 1..5")

        roles = meta.get("primary_roles")
        if not isinstance(roles, Sequence) or isinstance(roles, (str, bytes)) or not roles:
            raise ValueError(f"items[{idx}] primary_roles 必须为非空列表")
        role_list = [str(r) for r in roles]
        if len(set(role_list)) != len(role_list):
            raise ValueError(f"items[{idx}] primary_roles 存在重复角色")
        if any(r not in allowed["primary_roles"] for r in role_list):
            raise ValueError(f"items[{idx}] primary_roles 含非法角色")

        obs_q = str(meta.get("observed_quarter") or "")
        src_m = str(meta.get("source_month") or "")
        if not _RE_OBSERVED_QUARTER.match(obs_q) or not _RE_SOURCE_MONTH.match(src_m):
            raise ValueError(f"items[{idx}] observed_quarter 或 source_month 格式非法")

        cleaned_body: dict[str, Any] = {}
        for field_name in ("title", "symptom", "mechanism", "condition_valid", "condition_counter"):
            val = str(body.get(field_name) or "").strip()
            violations = scan_export_text_fail_closed(val, master_terms=master_list)
            if violations:
                raise ValueError(f"items[{idx}].payload.{field_name} 未通过脱敏门禁: {violations}")
            cleaned_body[field_name] = val

        tool_ref = body.get("tool_proposal_ref")
        if tool_ref is not None:
            tool_ref_s = str(tool_ref).strip()
            if not _RE_TOOL_REF.match(tool_ref_s):
                raise ValueError(
                    f"items[{idx}] tool_proposal_ref 非法（严禁自编 T-cand-*）: {tool_ref_s!r}"
                )
            cleaned_body["tool_proposal_ref"] = tool_ref_s

        rec_id = str(item.get("record_id") or "").strip()
        if not rec_id:
            canonical_key = _canonical_json(
                {"core": dict(core), "tags": tag_list, "title": cleaned_body["title"]}
            )
            rec_id = make_salted_ref("smb:mech:", instance_secret, canonical_key)
        if not _RE_MECH_RECORD_ID.match(rec_id) or rec_id.startswith(forbidden_prefixes):
            raise ValueError(f"items[{idx}] record_id 非法或命中禁用前缀: {rec_id!r}")
        if rec_id in seen_ids:
            raise ValueError(f"包内存在重复 record_id: {rec_id}")
        seen_ids.add(rec_id)

        built_items.append(
            {
                "record_id": rec_id,
                "track": "track_a_mechanism",
                "auto_applied": False,
                "export_core": {
                    "category_l1_code": str(cat_code) if cat_code is not None else None,
                    "channel_l1_code": str(ch_code) if ch_code is not None else None,
                    "scale_band_coarse": scale_code,
                    "ontology_layer": layer,
                    "city_tier_3band": str(city_code) if city_code is not None else None,
                    "erp_family": str(erp_code) if erp_code is not None else None,
                },
                "ontology_meta": {
                    "strategy_domain": strat,
                    "knowledge_form": kform,
                    "mechanism_chain_tags": tag_list,
                    "primary_roles": role_list,
                    "observed_quarter": obs_q,
                    "source_month": src_m,
                },
                "payload": cleaned_body,
            }
        )

    pack: dict[str, Any] = {
        "wire_payload_version": WIRE_PAYLOAD_VERSION,
        "instance_pseudo_id": inst_id,
        "taxonomy_sha256": tax_sha,
        "track": "track_a_mechanism",
        "auto_applied": False,
        "reciprocal_mode": reciprocal_mode,
        "target_kb_endpoint": "/v1/exp-ontology/inbound/smb-packs",
        "items": built_items,
    }
    sensitive_hits = contains_sensitive_sales_keys(pack)
    if sensitive_hits:
        raise PermissionError(f"403: 导出包命中敏感字段防线 {sensitive_hits}，已 Fail-Closed 阻断")
    return pack


def _load_pending_v3_items_from_proposals(
    session: Session,
    tenant_id: str,
    *,
    instance_secret: str,
) -> tuple[list[dict[str, Any]], list[str]]:
    """从尚未导出的已核准/待审提案提取结构化 v3 条目（仅提取含 v3_export_spec 者）。"""
    rows = (
        session.execute(
            text(
                """
                SELECT proposal_id, payload_json
                FROM diag_learning_proposals
                WHERE tenant_id = :t
                  AND kb_exported_at IS NULL
                  AND status IN ('pending_human_promotion', 'promoted_with_rollback_anchor')
                ORDER BY created_at DESC, id DESC
                LIMIT 30
                """
            ),
            {"t": tenant_id},
        )
        .mappings()
        .all()
    )
    items: list[dict[str, Any]] = []
    proposal_ids: list[str] = []
    for r in rows:
        payload = dict(r["payload_json"] or {})
        v3_spec = payload.get("v3_export_spec")
        if not isinstance(v3_spec, Mapping):
            continue
        pid = str(r["proposal_id"])
        item = dict(v3_spec)
        if not item.get("record_id"):
            item["record_id"] = make_salted_ref("smb:mech:", instance_secret, pid)
        items.append(item)
        proposal_ids.append(pid)
    return items, proposal_ids


def preview_v3_feedback_pack_db(
    session: Session,
    tenant_id: str,
    *,
    role: str,
    config_dir: Path | None,
    instance_secret: str,
    explicit_items: Sequence[Mapping[str, Any]] | None = None,
    specs_dir: Path | None = None,
) -> dict[str, Any]:
    """只读预览 Phase 1 v3.0.0 脱敏导出包，返回 pack 与 preview_sha256。"""
    if role not in BOSS_APPROVAL_ROLES:
        raise PermissionError(f"403: 仅老板/管理员可预览知识库回流导出包（当前岗位：{role}）")
    check_kb_feedback_export_gate(tenant_id, config_dir=config_dir)

    master_terms = collect_tenant_master_terms_db(session, tenant_id)
    if explicit_items is not None:
        raw_items: Sequence[Mapping[str, Any]] = explicit_items
        proposal_ids: list[str] = []
    else:
        raw_items, proposal_ids = _load_pending_v3_items_from_proposals(
            session, tenant_id, instance_secret=instance_secret
        )

    pack = validate_and_build_v3_pack(
        instance_secret=instance_secret,
        raw_items=raw_items,
        master_terms=master_terms,
        specs_dir=specs_dir,
    )
    pack_sha256 = compute_payload_sha256(pack)
    return {
        "preview_sha256": pack_sha256,
        "pack_sha256": pack_sha256,
        "proposal_ids": proposal_ids,
        "pack": pack,
    }


def export_v3_feedback_pack_db(
    session: Session,
    tenant_id: str,
    *,
    role: str,
    actor_id: str,
    config_dir: Path | None,
    instance_secret: str,
    preview_sha256: str,
    explicit_items: Sequence[Mapping[str, Any]] | None = None,
    specs_dir: Path | None = None,
) -> dict[str, Any]:
    """正式签认导出 v3.0.0 脱敏包：校验预览哈希、同哈希幂等重试、写审计并标记已导出。"""
    if role not in BOSS_APPROVAL_ROLES:
        raise PermissionError(f"403: 仅老板/管理员可签认导出知识库回流包（当前岗位：{role}）")
    check_kb_feedback_export_gate(tenant_id, config_dir=config_dir)
    pv_norm = preview_sha256.strip().lower()
    if len(pv_norm) != 64:
        raise ValueError("409: preview_sha256 格式非法")

    if explicit_items is None:
        existing = (
            session.execute(
                text(
                    """
                    SELECT export_id, pack_sha256, approved_by, approved_role, exported_item_count
                    FROM diag_kb_export_approvals
                    WHERE tenant_id = :t AND pack_sha256 = :psha
                    LIMIT 1
                    """
                ),
                {"t": tenant_id, "psha": pv_norm},
            )
            .mappings()
            .first()
        )
        if isinstance(existing, Mapping) and str(existing.get("pack_sha256") or "") == pv_norm:
            return {
                "export_id": str(existing["export_id"]),
                "pack_sha256": pv_norm,
                "approved_by": str(existing["approved_by"]),
                "approved_role": str(existing["approved_role"]),
                "marked_proposal_count": int(existing.get("exported_item_count") or 0),
                "idempotent_replay": True,
                "pack": None,
            }

    preview = preview_v3_feedback_pack_db(
        session,
        tenant_id,
        role=role,
        config_dir=config_dir,
        instance_secret=instance_secret,
        explicit_items=explicit_items,
        specs_dir=specs_dir,
    )
    actual_sha = str(preview["pack_sha256"])
    if pv_norm != actual_sha:
        raise ValueError("409: preview_sha256 与当前导出包内容不一致，请重新预览确认后再导出")

    pack = preview["pack"]
    proposal_ids = list(preview["proposal_ids"])
    export_id = (
        f"kbexp_{hashlib.sha256(f'{tenant_id}|{actual_sha}'.encode('utf-8')).hexdigest()[:20]}"
    )

    try:
        session.execute(
            text(
                """
                INSERT INTO diag_kb_export_approvals (
                    export_id, tenant_id, instance_pseudo_id, wire_payload_version,
                    taxonomy_sha256, pack_sha256, preview_sha256,
                    approved_by, approved_role, exported_item_count, marked_proposal_ids_json
                )
                VALUES (
                    :eid, :t, :inst, :wpv, :tsha, :psha, :pvsha,
                    :aby, :arole, :cnt, CAST(:pids AS jsonb)
                )
                """
            ),
            {
                "eid": export_id,
                "t": tenant_id,
                "inst": pack["instance_pseudo_id"],
                "wpv": pack["wire_payload_version"],
                "tsha": pack["taxonomy_sha256"],
                "psha": actual_sha,
                "pvsha": pv_norm,
                "aby": actor_id,
                "arole": role,
                "cnt": len(pack["items"]),
                "pids": json.dumps(proposal_ids, ensure_ascii=False),
            },
        )
    except IntegrityError as exc:
        raise ValueError("409: 该导出包已签认导出，请勿重复提交") from exc
    if proposal_ids:
        session.execute(
            text(
                """
                UPDATE diag_learning_proposals
                SET kb_exported_at = now(), updated_at = now()
                WHERE tenant_id = :t AND proposal_id = ANY(:pids)
                """
            ),
            {"t": tenant_id, "pids": proposal_ids},
        )
    return {
        "export_id": export_id,
        "pack_sha256": actual_sha,
        "approved_by": actor_id,
        "approved_role": role,
        "marked_proposal_count": len(proposal_ids),
        "idempotent_replay": False,
        "pack": pack,
    }
