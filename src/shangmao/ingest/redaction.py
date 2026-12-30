"""原始证据 PII 键名识别、值域脱敏与白名单裁剪工具（全适配器与导入器共用）。"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
import unicodedata
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

# 常见繁体→简体归一表（覆盖港澳台/旧版 ERP 导出表头）
_TRAD_TO_SIMP = str.maketrans(
    "電話機聯繫備註證號郵銀帳戶門區個隱實簽經緯傳老闆",
    "电话机联系备注证号邮银账户门区个隐实签经纬传老板",
)

_CN_PII_TOKENS: tuple[str, ...] = (
    "手机",
    "电话",
    "联系号",
    "联系方式",
    "联系人",
    "联络人",
    "收货人",
    "收件人",
    "签收人",
    "地址",
    "住址",
    "住所",
    "门牌",
    "街道",
    "经纬度",
    "坐标",
    "邮编",
    "邮政编码",
    "传真",
    "备注",
    "身份证",
    "证件号",
    "证件",
    "银行卡",
    "卡号",
    "微信",
    "邮箱",
    "电子邮件",
    "隐私",
    "私密",
    "老板",
    "店主",
    "负责人",
    "法人",
    "姓名",
)

# 明确放行的非 PII 业务键（防止 word-boundary / 子串误杀仓库面积、单号、分类标签等合法业务列）
_SAFE_BUSINESS_KEYS: frozenset[str] = frozenset(
    {
        "warehouse_area",
        "area_name",
        "areaname",
        "address_code",
        "addresscode",
        "mail_no",
        "mailno",
        "mailbox",
        "private_label",
        "privatelabel",
        "identity_type",
        "identitytype",
        "notebook_sku",
        "notebooksku",
        "hotel",
        "intel",
        "telemetry",
        "telecom",
        "qqty",
        "qquantity",
        "memory",
        "addressable",
    }
)

# 按英文词元精确匹配（camelCase/非字母切分，避免 hotel 命中 tel、qqty 命中 qq、memory 命中 memo）
_EN_WORD_PII_TOKENS: frozenset[str] = frozenset(
    {
        "phone",
        "phonenumber",
        "mobile",
        "telephone",
        "tel",
        "tel1",
        "tel2",
        "address",
        "addr",
        "contact",
        "consignee",
        "receiver",
        "remark",
        "remarks",
        "memo",
        "note",
        "notes",
        "email",
        "wechat",
        "weixin",
        "wx",
        "qq",
        "idcard",
        "idno",
        "idnumber",
        "certno",
        "identity",
        "private",
        "personal",
        "openid",
        "unionid",
        "fax",
        "postcode",
        "zipcode",
        "zip",
        "gps",
        "location",
        "latitude",
        "longitude",
        "birthday",
    }
)

# 复合多词元组合（必须相邻或完整命中，防止误伤）
_EN_COMPOUND_PII_KEYS: frozenset[str] = frozenset(
    {
        "id_no",
        "cert_no",
        "bank_account",
        "bankaccount",
        "bank_card",
        "bankcard",
        "card_no",
        "cardno",
        "id_card",
        "id_number",
        "mobile_no",
        "tel_no",
        "phone_no",
        "mail_address",
        "email_address",
        "stafftel1",
        "stafftel2",
        "customerremark",
        "staffremark",
        "cashreceiptmemo",
        "creatorphonenumber",
        "promotorphone",
        "businesslicenseno",
        "customerdetails",
    }
)

_CAMEL_BOUNDARY_RE = re.compile(r"([a-z0-9])([A-Z])|([A-Z]+)([A-Z][a-z])")
_SPLIT_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")

# 值域强特征 PII 脱敏正则（仅替换高置信个人敏感标识，不误伤商品编码/金额/单号）
_VAL_PHONE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
_VAL_ID_CARD_RE = re.compile(
    r"(?<!\d)[1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?!\d)"
)
_VAL_BANK_CARD_RE = re.compile(r"(?<!\d)(?:62|4\d|5[1-5])\d{14,17}(?!\d)")
_VAL_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def _split_en_words(text: str) -> list[str]:
    spaced = _CAMEL_BOUNDARY_RE.sub(
        lambda m: f"{m.group(1) or m.group(3)}_{m.group(2) or m.group(4)}",
        text,
    )
    return [tok for tok in _SPLIT_NON_ALNUM_RE.split(spaced.lower()) if tok]


def is_pii_key(key: Any, *, safe_exceptions: frozenset[str] = frozenset()) -> bool:
    """判断键名是否命中已知隐私字段（NFKC/繁简归一 + 英文词边界匹配，兼顾零漏判与零误伤）。"""
    raw = str(key or "").strip()
    if not raw:
        return False
    nfkc = unicodedata.normalize("NFKC", raw).translate(_TRAD_TO_SIMP)
    lowered = nfkc.lower()
    snake = "_".join(_split_en_words(nfkc))
    compact = snake.replace("_", "")
    if (
        lowered in _SAFE_BUSINESS_KEYS
        or snake in _SAFE_BUSINESS_KEYS
        or compact in _SAFE_BUSINESS_KEYS
        or lowered in safe_exceptions
        or snake in safe_exceptions
    ):
        return False
    if any(tok in nfkc for tok in _CN_PII_TOKENS):
        return True
    if snake in _EN_COMPOUND_PII_KEYS or compact in _EN_COMPOUND_PII_KEYS:
        return True
    words = _split_en_words(nfkc)
    if not words:
        return False
    # 词对检查（如 bank_account / id_no / cert_no 嵌在前缀如 customer_bank_account 中）
    for i in range(len(words) - 1):
        pair = f"{words[i]}_{words[i + 1]}"
        if pair in _EN_COMPOUND_PII_KEYS:
            return True
    return any(w in _EN_WORD_PII_TOKENS for w in words)


def redact_pii_text(value: str) -> str:
    """对自由文本值域中的手机号、18 位身份证号、银行卡号与电子邮箱执行确定性掩码。"""
    if not value or len(value) < 6:
        return value
    s = _VAL_ID_CARD_RE.sub("[ID_REDACTED]", value)
    s = _VAL_BANK_CARD_RE.sub("[BANK_REDACTED]", s)
    s = _VAL_PHONE_RE.sub("[PHONE_REDACTED]", s)
    s = _VAL_EMAIL_RE.sub("[EMAIL_REDACTED]", s)
    return s


# 结构化业务键列：避免不同 18 位单号/行号/客户码被压成同一占位符（防 ZK-B-01），
# 若命中 PII 形态则改用租户加盐 HMAC 不可逆映射，既不落明文又保持唯一性与重号拦截。
STRUCTURED_KEY_COLUMNS: frozenset[str] = frozenset(
    {
        "line_no",
        "source_line_no",
        "order_id",
        "doc_no",
        "source_order_id",
        "source_doc_no",
        "return_id",
        "store_id",
        "customer_id",
        "customer_code",
        "delivery_store_id",
        "sku_id",
        "sku_code",
        "barcode",
        "gtin",
        "warehouse_id",
        "batch_no",
        "lot_no",
        "payment_id",
        "purchase_id",
        "po_id",
        "fee_id",
        "move_id",
        "receipt_id",
        "settlement_doc_no",
        "source_record_id",
    }
)


_REDACTION_SECRET_CACHE: dict[str, str] = {}


def load_or_create_redaction_secret() -> str:
    """读取或原子发布库外 256-bit 本机脱敏密钥（0600），空文件直接报错拒绝退化。"""
    env_secret = (os.environ.get("SMB_PII_REDACTION_SECRET") or "").strip()
    if env_secret:
        return env_secret
    home_raw = (os.environ.get("SHANGMAO_HOME") or "").strip()
    base_dir = Path(home_raw).expanduser() if home_raw else (Path.home() / ".shangmao")
    key_path = base_dir / "pii_redaction_secret.key"
    cache_k = str(key_path)
    if cache_k in _REDACTION_SECRET_CACHE:
        return _REDACTION_SECRET_CACHE[cache_k]
    base_dir.mkdir(parents=True, exist_ok=True)
    if key_path.exists():
        sec = key_path.read_text(encoding="utf-8").strip()
        if not sec:
            raise RuntimeError(f"脱敏密钥文件为空或已损坏（拒绝回退临时密钥）: {key_path}")
        _REDACTION_SECRET_CACHE[cache_k] = sec
        return sec
    generated = secrets.token_hex(32)
    tmp_path = base_dir / f".pii_redaction_secret.{os.getpid()}.{secrets.token_hex(8)}.tmp"
    fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        try:
            os.write(fd, (generated + "\n").encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)
        try:
            os.link(str(tmp_path), str(key_path))
            sec = generated
        except FileExistsError:
            sec = key_path.read_text(encoding="utf-8").strip()
            if not sec:
                raise RuntimeError(
                    f"脱敏密钥文件为空或已损坏（拒绝回退临时密钥）: {key_path}"
                ) from None
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
    _REDACTION_SECRET_CACHE[cache_k] = sec
    return sec


def redact_structured_key(value: str, *, salt: str = "") -> str:
    """对结构化键中疑似 PII 的片段做库外密钥加盐 HMAC 不可逆替换，保留原键区分度。"""
    if not value or len(value) < 6:
        return value
    salt_bytes = (salt or f"{load_or_create_redaction_secret()}:shangmao-key-redact-v2").encode(
        "utf-8"
    )

    def _hmac_token(tag: str, match: re.Match[str]) -> str:
        digest = hmac.new(
            salt_bytes, f"{tag}:{match.group(0)}".encode(), hashlib.sha256
        ).hexdigest()[:16]
        return f"[{tag}_HMAC_{digest}]"

    s = _VAL_ID_CARD_RE.sub(lambda m: _hmac_token("ID", m), value)
    s = _VAL_BANK_CARD_RE.sub(lambda m: _hmac_token("BANK", m), s)
    s = _VAL_PHONE_RE.sub(lambda m: _hmac_token("PHONE", m), s)
    s = _VAL_EMAIL_RE.sub(lambda m: _hmac_token("EMAIL", m), s)
    return s


def filter_whitelisted(
    row: Mapping[str, Any],
    allowed_keys: Iterable[str],
    *,
    skip_empty: bool = True,
) -> dict[str, Any]:
    """仅保留显式白名单内且非隐私的键值，并对字符串值域做强特征 PII 脱敏。"""
    allowed = {str(k) for k in allowed_keys}
    out: dict[str, Any] = {}
    for k, v in row.items():
        ks = str(k)
        if ks not in allowed:
            continue
        if is_pii_key(ks):
            continue
        if skip_empty and (v is None or (isinstance(v, str) and not v.strip())):
            continue
        out[ks] = redact_pii_text(v) if isinstance(v, str) else v
    return out


def merge_whitelisted(
    target: dict[str, Any],
    row: Mapping[str, Any],
    allowed_keys: Iterable[str],
    *,
    stringify: bool = True,
) -> None:
    """将白名单证据列并入标准行，不覆盖已声明标准列。"""
    for k, v in filter_whitelisted(row, allowed_keys).items():
        if k in target:
            continue
        target[k] = redact_pii_text(str(v)) if stringify else v


def sanitize_payload(
    value: Any, *, safe_exceptions: frozenset[str] = frozenset()
) -> Any:
    """递归剥离已知 PII 键并脱敏字符串值域中的高置信 PII，作为入库前的统一防御纵深。"""
    if isinstance(value, dict):
        return {
            k: sanitize_payload(v, safe_exceptions=safe_exceptions)
            for k, v in value.items()
            if not is_pii_key(k, safe_exceptions=safe_exceptions)
        }
    if isinstance(value, list):
        return [sanitize_payload(item, safe_exceptions=safe_exceptions) for item in value]
    if isinstance(value, tuple):
        return tuple(sanitize_payload(item, safe_exceptions=safe_exceptions) for item in value)
    if isinstance(value, str):
        return redact_pii_text(value)
    return value
