"""行业认知 Ed25519 离线签名更新包校验与只读参考消费器（Fail-Closed）。

核心安全边界：
1. 默认本地零外传自治：远程拉取须同时满足 SMB_ZERO_EGRESS != '1' 与 SMB_KB_FEEDBACK_ENABLED == '1'；
2. 任何离线/远端行业认知更新包在加载前必须通过四道硬校验：
   - 协议版本（projection_version == 'xjx.industry_cognition.ext.v1'）与算法（alg == 'Ed25519'）；
   - canonical_bundle_bytes(payload) 的 SHA-256 完整性校验；
   - 官方受信任 Ed25519 公钥验签与 expires_at 有效期校验（过期/篡改/错钥一律 Fail-Closed）；
   - 可选 visibility_epoch 单调防回滚校验（防止重放旧包复活已撤回/已证伪卡片）；
3. 全部卡片强制经由 judgment_kb.adapt_external_law_card_payload 与 v2_insight_cards 全量红队门禁，
   且加载后逐卡断言 card_kind == 'framing_only' 与 is_fact_override is False；
4. 岗位敏感词全字段隔离：解析列表/JSON 字符串标签，并对标题、命题、适用条件、反例与全部标签
   扫描财务敏感词及 sf_06 信号，命中的卡片绝不对业务员（sales）暴露；
5. 查询期复核有效期，只作参考先验层进入检索与框架渲染，绝不覆盖本公司 ERP 账本实绩。
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from shangmao.knowledge.judgment_kb import (
    _SALES_FORBIDDEN_RE,
    adapt_external_law_card_payload,
)
from shangmao.knowledge.v2_insight_cards import (
    MAX_CARDS_PER_RESPONSE,
    InsightCardLibrary,
    InsightCardValidationError,
    RetrievedInsightBundle,
    format_insight_framing_block,
    retrieve_insight_cards,
)

EXPECTED_PROJECTION_VERSION = "xjx.industry_cognition.ext.v1"
EXPECTED_ALG = "Ed25519"
_SAFE_TOKEN_RE = re.compile(r"[^A-Za-z0-9_.-]+")

# 策略域/经营环节 -> 商贸Bot 确定性诊断信号代码映射（正向白名单）
_DOMAIN_TO_SIGNALS: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...] = (
    (("流失", "留存", "复购", "休眠"), ("store_churn_diagnostics", "action_loop")),
    (("库存", "补货", "动销", "周转", "临期"), ("demand_smoothing_and_reorder", "action_loop")),
    (("赊销", "应收", "账期", "回款", "资金"), ("sf_06", "action_loop")),
    (("返利", "毛利", "保本", "进价", "成本", "倒挂", "费销比", "底价"), ("sf_06", "action_loop")),
    (("压货", "窜货", "价盘"), ("action_loop",)),
    (("组合", "铺货", "选品", "新品", "单品"), ("demand_smoothing_and_reorder", "action_loop")),
    (("主数据", "盘点", "残次", "归档"), ("master_dirty", "action_loop")),
)


class CognitionBundleError(ValueError):
    """行业认知签名包校验、权限或结构异常（Fail-Closed）。"""


@dataclass(frozen=True)
class VerifiedCognitionLibrary:
    """已通过 Ed25519 验签与全套红队门禁的行业认知只读参考库。"""

    kid: str
    visibility_epoch: int
    generated_at: str
    expires_at: str
    payload_sha256: str
    library: InsightCardLibrary
    skipped_cards: tuple[dict[str, str], ...] = ()


def canonical_bundle_bytes(payload: Mapping[str, Any]) -> bytes:
    """与知识库服务端一致的规范化 JSON 字节序列化（sort_keys + 紧凑分隔符）。"""
    return json.dumps(
        dict(payload),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def _parse_utc_iso(raw: Any) -> datetime | None:
    s = str(raw or "").strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _parse_str_list(raw: Any) -> list[str]:
    """同时兼容 Python 列表与 JSON 字符串，严禁对 JSON 字符串逐字符遍历。"""
    if raw is None:
        return []
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return []
        try:
            parsed = json.loads(stripped)
            if isinstance(parsed, list):
                return [str(x).strip() for x in parsed if str(x).strip()]
        except ValueError:
            pass
        return [stripped]
    if isinstance(raw, Sequence):
        return [str(x).strip() for x in raw if str(x).strip()]
    return []


def _decode_raw_b64(raw_b64: str, *, expected_len: int, label: str) -> bytes:
    cleaned = str(raw_b64 or "").strip()
    if not cleaned:
        raise CognitionBundleError(f"缺少{label}")
    try:
        raw = base64.b64decode(cleaned.encode("ascii"), validate=True)
    except Exception as exc:
        raise CognitionBundleError(f"{label} Base64 格式非法") from exc
    if len(raw) != expected_len:
        raise CognitionBundleError(f"{label}字节长度非法（期望 {expected_len} 字节）")
    return raw


def check_remote_cognition_egress_allowed(
    env: Mapping[str, str] | None = None,
) -> tuple[bool, str]:
    """核验远程拉取行业认知更新包的零外传与双向授权总闸（默认关闭，Fail-Closed）。"""
    src = env if env is not None else os.environ
    zero_egress = str(src.get("SMB_ZERO_EGRESS", "")).strip().lower()
    if zero_egress in {"1", "true", "yes", "on"}:
        return False, "zero_egress_enabled"
    feedback_on = str(src.get("SMB_KB_FEEDBACK_ENABLED", "0")).strip().lower()
    if feedback_on not in {"1", "true", "yes", "on"}:
        return False, "kb_feedback_opt_in_disabled"
    return True, "ok"


def verify_cognition_bundle_signature(
    bundle: Mapping[str, Any],
    pubkey_b64: str,
    *,
    as_of_utc: datetime | None = None,
    min_visibility_epoch: int | None = None,
) -> dict[str, Any]:
    """校验行业认知离线更新包的协议版本、SHA-256、Ed25519 签名、有效期与防回滚纪元。"""
    if not isinstance(bundle, Mapping):
        raise CognitionBundleError("签名包必须为 JSON 对象")
    alg = str(bundle.get("alg") or "").strip()
    if alg != EXPECTED_ALG:
        raise CognitionBundleError(f"不支持的签名算法: {alg!r}")
    top_ver = str(bundle.get("projection_version") or "").strip()
    payload = bundle.get("payload")
    if not isinstance(payload, Mapping):
        raise CognitionBundleError("签名包缺少 payload 对象")
    payload_ver = str(payload.get("projection_version") or "").strip()
    if top_ver != EXPECTED_PROJECTION_VERSION or payload_ver != EXPECTED_PROJECTION_VERSION:
        raise CognitionBundleError(
            f"投影版本不匹配: top={top_ver!r}, payload={payload_ver!r}"
        )

    raw = canonical_bundle_bytes(payload)
    computed_sha = hashlib.sha256(raw).hexdigest()
    declared_sha = str(bundle.get("payload_sha256") or "").strip().lower()
    if not declared_sha or declared_sha != computed_sha:
        raise CognitionBundleError("payload_sha256 完整性校验失败（内容可能已被篡改）")

    pub_raw = _decode_raw_b64(pubkey_b64, expected_len=32, label="Ed25519 公钥")
    sig_raw = _decode_raw_b64(
        str(bundle.get("signature") or ""), expected_len=64, label="Ed25519 签名"
    )
    try:
        Ed25519PublicKey.from_public_bytes(pub_raw).verify(sig_raw, raw)
    except InvalidSignature as exc:
        raise CognitionBundleError("Ed25519 签名验证失败，已拒绝加载") from exc
    except Exception as exc:
        raise CognitionBundleError("Ed25519 验签过程发生异常，已拒绝加载") from exc

    expires_at_raw = str(payload.get("expires_at") or "").strip()
    expires_dt = _parse_utc_iso(expires_at_raw)
    if expires_dt is None:
        raise CognitionBundleError("签名包缺少合法的 expires_at 截止时间")
    now_utc = (
        as_of_utc.astimezone(timezone.utc)
        if as_of_utc is not None
        else datetime.now(timezone.utc)
    )
    if expires_dt < now_utc:
        raise CognitionBundleError(f"签名包已过期（expires_at={expires_at_raw}）")

    vis_epoch = int(payload.get("visibility_epoch") or 0)
    if min_visibility_epoch is not None and vis_epoch < int(min_visibility_epoch):
        raise CognitionBundleError(
            f"检测到旧纪元回滚包（visibility_epoch={vis_epoch} < {min_visibility_epoch}）"
        )

    raw_items = payload.get("items")
    if not isinstance(raw_items, list):
        raise CognitionBundleError("签名包 payload.items 必须为列表")

    kid = str(bundle.get("kid") or "").strip() or "xjx-ext-bundle"
    return {
        "kid": kid,
        "visibility_epoch": vis_epoch,
        "generated_at": str(payload.get("generated_at") or "").strip(),
        "expires_at": expires_at_raw,
        "payload_sha256": computed_sha,
        "items": list(raw_items),
    }


def _safe_token(raw: str, *, fallback: str, max_len: int = 40) -> str:
    cleaned = _SAFE_TOKEN_RE.sub("-", str(raw or "").strip()).strip("-_.")
    if not cleaned or not cleaned[0].isalnum():
        cleaned = f"{fallback}-{cleaned}" if cleaned else fallback
    return cleaned[:max_len]


def _derive_signal_codes(
    title: str,
    proposition: str,
    cats: Sequence[str],
    chans: Sequence[str],
    strats: Sequence[str],
) -> list[str]:
    blob = " ".join([title, proposition, *cats, *chans, *strats])
    codes: list[str] = []
    for kws, mapped in _DOMAIN_TO_SIGNALS:
        if any(k in blob for k in kws):
            for c in mapped:
                if c not in codes:
                    codes.append(c)
    if not codes:
        codes.append("action_loop")
    return codes


def _derive_allowed_roles(
    rendered_parts: Sequence[str],
    signal_codes: Sequence[str] = (),
) -> list[str]:
    combined = " ".join(rendered_parts)
    if "sf_06" in signal_codes or _SALES_FORBIDDEN_RE.search(combined):
        return ["boss", "finance"]
    return ["boss", "finance", "ops", "scm", "sales"]


def _translate_ext_card(
    raw_card: Mapping[str, Any],
    *,
    license_ref: str,
    review_by_date: str,
    seen_ids: set[str] | None = None,
) -> dict[str, Any]:
    """将知识库投影卡安全翻译为 adapt_external_law_card_payload 输入结构。"""
    law_id_raw = str(raw_card.get("law_id") or "").strip()
    if not law_id_raw:
        raise CognitionBundleError("外放行业认知卡缺少 law_id")
    safe_id = _safe_token(law_id_raw, fallback="XJX-LAW", max_len=48)
    if len(safe_id) < 3:
        safe_id = f"XJX-{safe_id}"
    if seen_ids is not None:
        if safe_id.casefold() in seen_ids:
            suffix = hashlib.sha256(law_id_raw.encode("utf-8")).hexdigest()[:6]
            safe_id = f"{safe_id[:41]}-{suffix}"
        seen_ids.add(safe_id.casefold())

    title = str(raw_card.get("title") or "").strip()
    proposition = str(
        raw_card.get("frozen_proposition") or raw_card.get("proposition") or ""
    ).strip()
    status = str(raw_card.get("validation_status") or "hypothesis").strip().lower()
    freshness = (
        "evergreen_verified"
        if status in ("evergreen", "evergreen_verified")
        else ("conditional" if status == "conditional_valid" else status)
    )

    cats = _parse_str_list(raw_card.get("categories_json"))
    chans = _parse_str_list(raw_card.get("channel_domains_json"))
    strats = _parse_str_list(raw_card.get("strategy_domains_json"))

    scope_parts: list[str] = []
    if cats:
        scope_parts.append(f"涉及品类：{'、'.join(cats)}")
    if chans:
        scope_parts.append(f"涉及渠道：{'、'.join(chans)}")
    if strats:
        scope_parts.append(f"涉及经营环节：{'、'.join(strats)}")

    applicable_conditions = scope_parts or ["存在连续可核验的本公司对应期间业务台账记录"]
    counter_examples = [
        "区域渠道结构差异、阶段性促销冲量或仓库断货均可能改变常规走势，须结合本公司实绩复核"
    ]
    if status == "eroding":
        counter_examples.append("该规律处于演化衰退观察期，历史上曾出现失效反例，不可直接照搬")

    # 统一采用受控白名单引用，绝不把内部受限编号透传到 source_ref
    source_ref = f"wx_original://ext_cognition/{safe_id}"
    sig_codes = _derive_signal_codes(title, proposition, cats, chans, strats)
    allowed_roles = _derive_allowed_roles(
        [title, proposition, *applicable_conditions, *counter_examples, *cats, *chans, *strats],
        sig_codes,
    )

    return {
        "law_id": safe_id,
        "source_kind": "wx_original",
        "license_ref": license_ref,
        "source_ref": source_ref,
        "title": title,
        "proposition": proposition,
        "preconditions": applicable_conditions,
        "failure_boundaries": counter_examples,
        "signal_codes": sig_codes,
        "allowed_roles": allowed_roles,
        "freshness_status": freshness,
        "maintainer": "external_law_governance",
        "review_by_date": review_by_date,
        "source_scope": "快消行业授权规律母卡参考，非本公司实绩",
        "applicable_boundary": "仅作研判参考框架，须对照本公司 ERP 实数与老板签认规矩复核",
    }


def load_verified_cognition_bundle(
    bundle: Mapping[str, Any],
    *,
    pubkey_b64: str,
    as_of_date: date | None = None,
    as_of_utc: datetime | None = None,
    min_visibility_epoch: int | None = None,
    skip_falsified: bool = True,
    skip_unadapted_cards: bool = False,
) -> VerifiedCognitionLibrary:
    """验签并安全加载行业认知更新包为只读 InsightCardLibrary（严禁覆写账本实绩）。"""
    verified = verify_cognition_bundle_signature(
        bundle,
        pubkey_b64,
        as_of_utc=as_of_utc,
        min_visibility_epoch=min_visibility_epoch,
    )
    eff_date = as_of_date or (
        as_of_utc.date() if as_of_utc is not None else date.today()
    )
    expires_dt = _parse_utc_iso(verified["expires_at"])
    valid_until = (expires_dt.date() if expires_dt is not None else eff_date).isoformat()
    safe_kid = _safe_token(verified["kid"], fallback="V1", max_len=36)
    license_ref = f"XJX-LIC-{safe_kid}"

    license_registry: dict[str, dict[str, str]] = {
        license_ref: {
            "source_kind": "wx_original",
            "licensor": "xjx_industry_cognition_authority",
            "valid_until": valid_until,
        }
    }

    raw_items: list[Mapping[str, Any]] = verified["items"]
    accepted_translated: list[dict[str, Any]] = []
    skipped: list[dict[str, str]] = []
    seen_ids: set[str] = set()

    for item in raw_items:
        if not isinstance(item, Mapping):
            if skip_unadapted_cards:
                skipped.append({"law_id": "<invalid>", "reason": "non_mapping_item"})
                continue
            raise CognitionBundleError("签名包内存在非对象卡片条目")

        status = str(item.get("validation_status") or "").strip().lower()
        if skip_falsified and status == "falsified":
            skipped.append({"law_id": str(item.get("law_id") or ""), "reason": "falsified_skipped"})
            continue

        translated = _translate_ext_card(
            item,
            license_ref=license_ref,
            review_by_date=valid_until,
            seen_ids=seen_ids,
        )
        if skip_unadapted_cards:
            try:
                adapt_external_law_card_payload(
                    [translated],
                    library_name=f"xjx_ext_cognition_{safe_kid}",
                    license_registry=license_registry,
                    as_of_date=eff_date,
                    skip_falsified=skip_falsified,
                )
            except InsightCardValidationError as exc:
                skipped.append(
                    {
                        "law_id": str(item.get("law_id") or ""),
                        "reason": str(exc)[:180],
                    }
                )
                continue
        accepted_translated.append(translated)

    if not accepted_translated:
        raise CognitionBundleError("签名包经安全门禁校验后无可用行业认知母卡")

    lib = adapt_external_law_card_payload(
        accepted_translated,
        library_name=f"xjx_ext_cognition_{safe_kid}",
        license_registry=license_registry,
        as_of_date=eff_date,
        skip_falsified=skip_falsified,
    )
    # 加载后自证断言：任何外放母卡都绝不得覆写本公司账本实绩
    for card in lib.cards:
        if card.card_kind != "framing_only" or card.is_fact_override is not False:
            raise CognitionBundleError(f"卡片 {card.item_id} 违反 framing_only 隔离不变量")

    return VerifiedCognitionLibrary(
        kid=verified["kid"],
        visibility_epoch=verified["visibility_epoch"],
        generated_at=verified["generated_at"],
        expires_at=verified["expires_at"],
        payload_sha256=verified["payload_sha256"],
        library=lib,
        skipped_cards=tuple(skipped),
    )


def query_verified_cognition_framing(
    verified_lib: VerifiedCognitionLibrary,
    *,
    signal_code: str,
    role: str,
    as_of_date: date,
    as_of_utc: datetime | None = None,
    max_cards: int = MAX_CARDS_PER_RESPONSE,
    opposing_view: bool = False,
) -> tuple[RetrievedInsightBundle, str]:
    """按岗位与诊断信号召回行业认知参考框架并渲染防注入隔离块（查询期复核有效期）。"""
    exp_dt = _parse_utc_iso(verified_lib.expires_at)
    if exp_dt is None:
        raise CognitionBundleError(f"签名包缺少合法有效期（expires_at={verified_lib.expires_at}）")
    if as_of_utc is not None:
        if exp_dt < as_of_utc.astimezone(timezone.utc):
            raise CognitionBundleError(
                f"签名包已超过有效期（expires_at={verified_lib.expires_at}）"
            )
    elif exp_dt.date() < as_of_date:
        raise CognitionBundleError(
            f"签名包已超过有效期（expires_at={verified_lib.expires_at}）"
        )
    retrieved = retrieve_insight_cards(
        verified_lib.library,
        signal_code=signal_code,
        role=role,
        as_of_date=as_of_date,
        max_cards=max_cards,
    )
    rendered = format_insight_framing_block(retrieved, opposing_view=opposing_view)
    return retrieved, rendered


def validate_bundle_card_compatibility(
    raw_items: Sequence[Mapping[str, Any]],
    *,
    as_of_date: date | None = None,
) -> dict[str, Any]:
    """离线预检一组外部投影卡是否能全部通过商贸Bot红队门禁，返回通过与被拦明细。"""
    eff_date = as_of_date or date.today()
    valid_until = f"{eff_date.year + 1}-12-31"
    lic_ref = "XJX-LIC-COMPAT-CHECK"
    reg = {
        lic_ref: {
            "source_kind": "wx_original",
            "licensor": "xjx_industry_cognition_authority",
            "valid_until": valid_until,
        }
    }
    passed_ids: list[str] = []
    rejected: list[dict[str, str]] = []
    seen_ids: set[str] = set()
    for item in raw_items:
        lid = str(item.get("law_id") or "")
        try:
            translated = _translate_ext_card(
                item, license_ref=lic_ref, review_by_date=valid_until, seen_ids=seen_ids
            )
            adapt_external_law_card_payload(
                [translated],
                library_name="compat_probe",
                license_registry=reg,
                as_of_date=eff_date,
                skip_falsified=False,
            )
            passed_ids.append(lid)
        except (CognitionBundleError, InsightCardValidationError, ValueError) as exc:
            rejected.append({"law_id": lid, "reason": str(exc)[:200]})
    return {
        "total": len(raw_items),
        "passed_count": len(passed_ids),
        "rejected_count": len(rejected),
        "passed_ids": passed_ids,
        "rejected": rejected,
    }
