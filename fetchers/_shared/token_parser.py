"""Shared token-stdin parser for Zhoupu (JSON, cURL, PowerShell, fetch, headers, cookies, JWT)."""

from __future__ import annotations

import base64
import json
import re
from typing import Any
from urllib.parse import unquote

_JWT_RE = re.compile(r"eyJ[A-Za-z0-9_-]{4,}\.eyJ[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{2,}")
_ZHOUPU_HOST_RE = re.compile(r"https://([A-Za-z0-9.-]*zhoupudata\.com(?::\d+)?)", re.IGNORECASE)
_HEADER_AUTH_RE = re.compile(
    r"""(?i)(?:^|['"\s,{])authorization["']?\s*[:=]\s*["']?(?:bearer(?:%20|\s)+)?([A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+)"""
)
_PS_COOKIE_RE = re.compile(
    r"""(?i)System\.Net\.Cookie\(\s*["'](authorization|cid|saascid|uid|userid)["']\s*,\s*["']([^"']+)["']"""
)
_COOKIE_AUTH_RE = re.compile(r"""(?i)(?:^|[;\s,'"])authorization\s*=\s*([^;'"\r\n&]+)""")
_COOKIE_ID_RE = re.compile(
    r"""(?i)(?:^|[;\s,'"])(cid|saascid|uid|userid)\s*=\s*["']?([A-Za-z0-9_-]{1,64})"""
)


def normalize_jwt_token(token: str) -> str:
    """Strip URL encoding, quotes, and leading 'Bearer ' prefix from a raw JWT token."""
    raw = (token or "").strip()
    if not raw:
        return ""
    if "%" in raw:
        raw = unquote(raw).strip()
    raw = raw.strip().strip('"').strip("'").strip("`").strip()
    if raw.lower().startswith("bearer "):
        raw = raw[7:].strip()
    return raw


def _decode_jwt_dict(token: str) -> dict[str, Any]:
    norm = normalize_jwt_token(token)
    if not norm or "." not in norm:
        return {}
    parts = norm.split(".")
    if len(parts) < 2:
        return {}
    payload = parts[1] + ("=" * (-len(parts[1]) % 4))
    try:
        obj = json.loads(base64.urlsafe_b64decode(payload.encode("utf-8")).decode("utf-8"))
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def _jwt_rank(token: str) -> tuple[int, int]:
    """Score candidate JWT tokens so payload-bearing tokens with exp/cid win."""
    obj = _decode_jwt_dict(token)
    if not obj:
        return (0, 0)
    exp_val = obj.get("exp") or (isinstance(obj.get("u"), dict) and obj["u"].get("exp"))
    has_exp = 1 if exp_val else 0
    has_cid = 1 if any(k in obj for k in ("cid", "saasCid", "companyId", "u")) else 0
    return (1 + has_exp + has_cid, len(token))


def _preprocess_shell_snippets(text: str) -> str:
    """Join bash/cmd/PowerShell line continuations and unescape Windows cmd caret escapes."""
    clean = re.sub(r"\\\r?\n\s*", " ", text)
    clean = re.sub(r"\^\r?\n\s*", " ", clean)
    clean = re.sub(r"`\r?\n\s*", " ", clean)
    if "^" in clean:
        clean = re.sub(r"\^(.)", r"\1", clean)
    return clean


def _extract_cookie_pairs(text: str) -> tuple[str, str, str]:
    auth = ""
    cid = ""
    uid = ""
    for k, val in _PS_COOKIE_RE.findall(text):
        kl = k.lower()
        if kl == "authorization" and not auth:
            auth = normalize_jwt_token(val)
        elif kl in {"cid", "saascid"} and not cid:
            cid = val.strip()
        elif kl in {"uid", "userid"} and not uid:
            uid = val.strip()
    for match in _COOKIE_AUTH_RE.findall(text):
        cand = normalize_jwt_token(match)
        if cand and (not auth or _jwt_rank(cand) > _jwt_rank(auth)):
            auth = cand
    for k, val in _COOKIE_ID_RE.findall(text):
        kl = k.lower()
        if kl in {"cid", "saascid"} and not cid:
            cid = val.strip()
        elif kl in {"uid", "userid"} and not uid:
            uid = val.strip()
    return auth, cid, uid


def parse_zhoupu_token_input(raw_text: str) -> dict[str, str]:
    """Parse Zhoupu token input across JSON, cURL (bash/cmd), PowerShell, fetch, and cookies.

    Returns a dictionary containing both `"token"` and `"jwt"` (same normalized JWT string),
    along with optional `"cid"`, `"uid"`, and `"host"` hints.
    """
    text = (raw_text or "").strip()
    if not text:
        return {}

    if text.startswith("{"):
        data = json.loads(text)
        if not isinstance(data, dict):
            raise ValueError("--token-stdin JSON 必须为对象格式")
        tok = normalize_jwt_token(
            str(data.get("jwt") or data.get("token") or data.get("authorization") or "")
        )
        cid = str(data.get("cid") or "").strip()
        uid = str(data.get("uid") or "").strip()
        host = str(data.get("host") or "").strip()
        headers = data.get("headers")
        if isinstance(headers, dict):
            hdr_lower = {str(k).lower(): str(v) for k, v in headers.items() if v is not None}
            if not tok and hdr_lower.get("authorization"):
                tok = normalize_jwt_token(hdr_lower["authorization"])
            if hdr_lower.get("cookie"):
                c_auth, c_cid, c_uid = _extract_cookie_pairs(hdr_lower["cookie"])
                if not tok and c_auth:
                    tok = c_auth
                cid = cid or c_cid
                uid = uid or c_uid
        return {"token": tok, "jwt": tok, "cid": cid, "uid": uid, "host": host}

    clean = _preprocess_shell_snippets(text)
    host_m = _ZHOUPU_HOST_RE.search(clean)
    host = f"https://{host_m.group(1)}" if host_m else ""

    c_auth, cid, uid = _extract_cookie_pairs(clean)

    h_auth = ""
    for cand in _HEADER_AUTH_RE.findall(clean):
        norm = normalize_jwt_token(cand)
        if norm and (not h_auth or _jwt_rank(norm) > _jwt_rank(h_auth)):
            h_auth = norm

    # Pick highest-ranked valid JWT across structured matches and full-text scan
    candidates = [c for c in (h_auth, c_auth) if c]
    if not candidates or _jwt_rank(candidates[0])[0] == 0:
        for txt_view in (clean, unquote(clean)):
            for m in _JWT_RE.findall(txt_view):
                candidates.append(normalize_jwt_token(m))

    best_tok = ""
    best_rank = (-1, -1)
    for cand in candidates:
        rank = _jwt_rank(cand)
        if rank > best_rank:
            best_rank = rank
            best_tok = cand

    if best_tok:
        return {"token": best_tok, "jwt": best_tok, "cid": cid, "uid": uid, "host": host}

    # Simple single-line cookie or authorization fallback (preserves strict downstream errors)
    if c_auth:
        return {"token": c_auth, "jwt": c_auth, "cid": cid, "uid": uid, "host": host}

    if re.match(r"(?i)^(curl\b|fetch\s*\(|invoke-(?:webrequest|restmethod)\b|\$session\b)", clean):
        return {"token": "", "jwt": "", "cid": cid, "uid": uid, "host": host}

    cleaned = re.sub(r"(?i)^authorization\s*:\s*", "", clean).strip()
    norm_fallback = normalize_jwt_token(cleaned)
    return {"token": norm_fallback, "jwt": norm_fallback, "cid": cid, "uid": uid, "host": host}
