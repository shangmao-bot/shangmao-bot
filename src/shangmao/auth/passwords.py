"""本地账号密码策略与 scrypt 加盐哈希（V21-WO-04）。

零外部依赖：基于 Python 标准库 hashlib.scrypt + secrets + hmac.compare_digest。
存储格式：scrypt$<n>$<r>$<p>$<salt_urlsafe_b64>$<dk_urlsafe_b64>
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets

SCRYPT_N = 16384  # 2**14 (16 MiB memory-hard cost)
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_DKLEN = 32
SCRYPT_MAXMEM = 64 * 1024 * 1024
SALT_BYTES = 16

MIN_PASSWORD_LENGTH = 10
MAX_PASSWORD_LENGTH = 128

_LETTER_RE = re.compile(r"[A-Za-z]")
_DIGIT_RE = re.compile(r"[0-9]")

_TRIVIAL_PASSWORDS: frozenset[str] = frozenset(
    {
        "password123",
        "password1234",
        "123456789a",
        "1234567890a",
        "a123456789",
        "admin12345",
        "admin123456",
        "shangmao123",
        "shangmao1234",
        "qwerty1234",
        "qwerty12345",
    }
)

# 用于未知用户登录时执行恒定开销校验，降低用户名枚举时序侧信道风险
_DUMMY_SALT = b"smb_dummy_salt16"
_DUMMY_DK = hashlib.scrypt(
    b"dummy-password-0",
    salt=_DUMMY_SALT,
    n=SCRYPT_N,
    r=SCRYPT_R,
    p=SCRYPT_P,
    dklen=SCRYPT_DKLEN,
    maxmem=SCRYPT_MAXMEM,
)
_DUMMY_HASH = (
    f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}$"
    f"{base64.urlsafe_b64encode(_DUMMY_SALT).decode('ascii')}$"
    f"{base64.urlsafe_b64encode(_DUMMY_DK).decode('ascii')}"
)


class PasswordPolicyError(ValueError):
    """密码不满足复杂度或长度策略。"""


def validate_password_policy(password: str, *, username: str = "") -> list[str]:
    """校验密码复杂度，返回违规说明列表；空列表表示通过。"""
    errors: list[str] = []
    if not isinstance(password, str) or len(password) < MIN_PASSWORD_LENGTH:
        errors.append(f"密码长度至少需要 {MIN_PASSWORD_LENGTH} 位")
        return errors
    if len(password) > MAX_PASSWORD_LENGTH:
        errors.append(f"密码长度不能超过 {MAX_PASSWORD_LENGTH} 位")
        return errors
    if password != password.strip():
        errors.append("密码首尾不能包含空白字符")
    if not _LETTER_RE.search(password):
        errors.append("密码必须至少包含 1 个英文字母")
    if not _DIGIT_RE.search(password):
        errors.append("密码必须至少包含 1 个数字")
    lowered = password.lower()
    if lowered in _TRIVIAL_PASSWORDS:
        errors.append("密码过于常见，请更换更有区分度的组合")
    norm_user = username.strip().lower()
    if norm_user and lowered == norm_user:
        errors.append("密码不能与登录账号完全相同")
    return errors


def hash_password(
    password: str,
    *,
    username: str = "",
    enforce_policy: bool = True,
    n: int = SCRYPT_N,
    r: int = SCRYPT_R,
    p: int = SCRYPT_P,
) -> str:
    """使用随机盐 + scrypt 派生不可逆口令哈希。"""
    if enforce_policy:
        errors = validate_password_policy(password, username=username)
        if errors:
            raise PasswordPolicyError("；".join(errors))
    salt = secrets.token_bytes(SALT_BYTES)
    dk = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=n,
        r=r,
        p=p,
        dklen=SCRYPT_DKLEN,
        maxmem=SCRYPT_MAXMEM,
    )
    salt_b64 = base64.urlsafe_b64encode(salt).decode("ascii")
    dk_b64 = base64.urlsafe_b64encode(dk).decode("ascii")
    return f"scrypt${n}${r}${p}${salt_b64}${dk_b64}"


def verify_password(password: str, stored_hash: str) -> bool:
    """常量时间比对口令与已存储 scrypt 哈希。"""
    if not password or not stored_hash or len(password) > MAX_PASSWORD_LENGTH:
        return False
    parts = stored_hash.split("$")
    if len(parts) != 6 or parts[0] != "scrypt":
        return False
    try:
        n = int(parts[1])
        r = int(parts[2])
        p = int(parts[3])
        if n < 1024 or n > 2**18 or r < 1 or r > 32 or p < 1 or p > 8:
            return False
        salt = base64.urlsafe_b64decode(parts[4].encode("ascii"))
        expected = base64.urlsafe_b64decode(parts[5].encode("ascii"))
        if len(salt) < 8 or len(expected) < 16:
            return False
        derived = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=n,
            r=r,
            p=p,
            dklen=len(expected),
            maxmem=SCRYPT_MAXMEM,
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(derived, expected)


def dummy_verify_password(password: str) -> None:
    """未知账号登录时执行一次与真实登录同等开销的 scrypt 计算，缓解时序枚举。"""
    verify_password(password[:MAX_PASSWORD_LENGTH] or "invalid-fallback", _DUMMY_HASH)
