"""远端云端大脑签名 HTTP 客户端（Ed25519 + gzip + X25519 异步解密 + 复用既有零外传总闸）。

严格遵循：
- 直接复用既有 SMB_ZERO_EGRESS 环境变量与 V2 pure_on_premise_template_only 锁，绝不另造平行开关；
- Ed25519 私钥仅存本机 0o600 文件，不落明文数据库；
- 每次出网先过 validate_remote_brain_outbound 白名单脱敏铁闸。
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import json
import os
import secrets
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
)

from shangmao import __version__ as SHANGMAO_VERSION
from shangmao.remote_brain.anonymizer import (
    SessionAnonMap,
    validate_remote_brain_outbound,
)
from shangmao.v2_runtime import load_v2_runtime_context

_GZIP_THRESHOLD_BYTES = 4096
_SYNC_STORE_LIMIT = 300


class RemoteBrainOfflineError(RuntimeError):
    """命中零外传总闸、未激活或云端不可达时抛出，由上层无缝降级为纯本地离线清单。"""


def is_zero_egress_locked(tenant_id: str, config_dir: Path | None = None) -> tuple[bool, str]:
    """复用既有 SMB_ZERO_EGRESS 环境变量与 V2 租户 pure_on_premise_template_only 锁。"""
    env_flag = os.environ.get("SMB_ZERO_EGRESS", "").strip().lower()
    if env_flag in {"1", "true", "yes", "on"}:
        return True, "全局零外传开关 SMB_ZERO_EGRESS 已开启，禁止调用云端大脑"
    if config_dir is not None:
        tenant_dir = config_dir / "customers" / tenant_id
        if tenant_dir.is_dir():
            v2_rt = load_v2_runtime_context(
                tenant_dir,
                allowed_root=config_dir,
                expected_tenant_id=tenant_id,
            )
            if v2_rt is not None and v2_rt.is_pure_on_premise:
                return True, "租户 V2 策略锁定为 pure_on_premise_template_only，禁止调用云端大脑"
    return False, ""


def ensure_local_ed25519_keypair(key_path: Path) -> tuple[Ed25519PrivateKey, str, str]:
    """读取或生成 0o600 本机持久化 Ed25519 密钥对，返回 (privkey, pubkey_b64, fingerprint)。"""
    key_path.parent.mkdir(parents=True, exist_ok=True)
    if key_path.is_file():
        raw = key_path.read_bytes()
        priv = Ed25519PrivateKey.from_private_bytes(raw)
    else:
        priv = Ed25519PrivateKey.generate()
        raw = priv.private_bytes(
            encoding=Encoding.Raw,
            format=PrivateFormat.Raw,
            encryption_algorithm=NoEncryption(),
        )
        key_path.write_bytes(raw)
        os.chmod(key_path, 0o600)
    pub_raw = priv.public_key().public_bytes(encoding=Encoding.Raw, format=PublicFormat.Raw)
    pub_b64 = base64.b64encode(pub_raw).decode("ascii")
    fingerprint = hashlib.sha256(pub_raw).hexdigest()[:16]
    return priv, pub_b64, fingerprint


def sign_canonical_request(
    privkey: Ed25519PrivateKey,
    *,
    method: str,
    path: str,
    raw_body: bytes,
    timestamp: int,
    nonce: str,
) -> str:
    body_sha = hashlib.sha256(raw_body).hexdigest()
    msg = f"{timestamp}\n{method.upper()}\n{path}\n{body_sha}\n{nonce}".encode()
    return base64.b64encode(privkey.sign(msg)).decode("ascii")


def _decrypt_x25519_envelope(
    envelope: dict[str, Any], client_x25519_priv: X25519PrivateKey
) -> dict[str, Any]:
    server_pub_bytes = base64.b64decode(str(envelope["ephemeral_server_pubkey_b64"]), validate=True)
    nonce = base64.b64decode(str(envelope["nonce_b64"]), validate=True)
    ciphertext = base64.b64decode(str(envelope["ciphertext_b64"]), validate=True)
    server_pub = X25519PublicKey.from_public_bytes(server_pub_bytes)
    shared = client_x25519_priv.exchange(server_pub)
    aes_key = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=None,
        info=b"shangmao-brain-cloud-job-v1",
    ).derive(shared)
    plaintext = AESGCM(aes_key).decrypt(nonce, ciphertext, server_pub_bytes)
    parsed = json.loads(plaintext.decode("utf-8"))
    if not isinstance(parsed, dict):
        raise RemoteBrainOfflineError("异步加密回包解密结果非法")
    return parsed


@dataclass(frozen=True)
class RemoteBrainCredentials:
    base_url: str
    instance_id: str
    key_path: Path


class RemoteBrainClient:
    """面向 RemoteBrainContract v1 的安全客户端（同步 / 加密异步 / 诊断 / 能力发现）。"""

    def __init__(
        self,
        *,
        tenant_id: str,
        config_dir: Path | None = None,
        credentials: RemoteBrainCredentials | None = None,
        http_client: httpx.Client | None = None,
        timeout_seconds: float = 20.0,
    ) -> None:
        self._tenant_id = tenant_id
        self._config_dir = config_dir
        self._creds = credentials
        self._external_client = http_client
        self._timeout = timeout_seconds

    def _assert_egress_allowed(self) -> None:
        locked, reason = is_zero_egress_locked(self._tenant_id, self._config_dir)
        if locked:
            raise RemoteBrainOfflineError(reason)

    def _send(
        self,
        method: str,
        path: str,
        raw_body: bytes,
        *,
        signed: bool = True,
        extra_headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        self._assert_egress_allowed()
        if self._creds is None or not self._creds.base_url:
            raise RemoteBrainOfflineError("尚未配置或激活云端智脑地址")
        base = self._creds.base_url.rstrip("/")
        url = f"{base}{path}"
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if extra_headers:
            headers.update(extra_headers)
        if signed:
            if not self._creds.instance_id:
                raise RemoteBrainOfflineError("尚未完成社区激活，缺少 instance_id")
            priv, _, _ = ensure_local_ed25519_keypair(self._creds.key_path)
            ts = int(time.time())
            nonce = secrets.token_hex(8)
            sig = sign_canonical_request(
                priv,
                method=method,
                path=path,
                raw_body=raw_body,
                timestamp=ts,
                nonce=nonce,
            )
            headers["X-SMB-Instance-Id"] = self._creds.instance_id
            headers["X-SMB-Timestamp"] = str(ts)
            headers["X-SMB-Nonce"] = nonce
            headers["X-SMB-Signature"] = sig

        try:
            if self._external_client is not None:
                return self._external_client.request(
                    method, url, content=raw_body, headers=headers, timeout=self._timeout
                )
            with httpx.Client(timeout=self._timeout, follow_redirects=False) as cli:
                return cli.request(method, url, content=raw_body, headers=headers)
        except Exception as exc:
            raise RemoteBrainOfflineError(f"云端智脑不可达，已自动回退本地模式: {exc}") from None

    def activate(
        self,
        *,
        base_url: str,
        activation_code: str,
        key_path: Path,
        instance_label: str = "dealer",
    ) -> dict[str, Any]:
        self._assert_egress_allowed()
        _, pub_b64, fingerprint = ensure_local_ed25519_keypair(key_path)
        payload = {
            "contract_version": "1.0",
            "activation_code": activation_code,
            "client_ed25519_pubkey_b64": pub_b64,
            "client_version": SHANGMAO_VERSION,
            "instance_label": instance_label,
        }
        raw = validate_remote_brain_outbound(payload, model_name="ActivateRequest")
        self._creds = RemoteBrainCredentials(
            base_url=base_url.rstrip("/"), instance_id="", key_path=key_path
        )
        resp = self._send("POST", "/v1/auth/activate", raw, signed=False)
        if resp.status_code != 200:
            raise RemoteBrainOfflineError(f"激活失败 (HTTP {resp.status_code})")
        data = dict(resp.json())
        data["pubkey_fingerprint"] = fingerprint
        self._creds = RemoteBrainCredentials(
            base_url=base_url.rstrip("/"),
            instance_id=str(data["instance_id"]),
            key_path=key_path,
        )
        return data

    def get_capabilities(self) -> dict[str, Any]:
        resp = self._send("GET", "/v1/brain/capabilities", b"", signed=True)
        if resp.status_code != 200:
            raise RemoteBrainOfflineError(f"获取云端能力失败 (HTTP {resp.status_code})")
        return dict(resp.json())

    def score_outlets(
        self,
        payload: dict[str, Any],
        *,
        anon_map: SessionAnonMap,
        force_async_encrypted: bool = False,
    ) -> dict[str, Any]:
        stores_count = len(payload.get("stores") or [])
        use_async = force_async_encrypted or stores_count > _SYNC_STORE_LIMIT

        if not use_async:
            raw = validate_remote_brain_outbound(
                payload, model_name="OutletScoringRequest", anon_map=anon_map
            )
            extra: dict[str, str] = {}
            wire_body = raw
            if len(raw) >= _GZIP_THRESHOLD_BYTES:
                wire_body = gzip.compress(raw)
                extra["Content-Encoding"] = "gzip"
            resp = self._send("POST", "/v1/brain/outlet-scoring", wire_body, extra_headers=extra)
            if resp.status_code != 200:
                raise RemoteBrainOfflineError(f"云端售点重算失败 (HTTP {resp.status_code})")
            return dict(resp.json())

        # 大盘异步模式：临时生成 X25519 密钥对，云端内存队列仅保存密文
        ephemeral_priv = X25519PrivateKey.generate()
        ephemeral_pub_b64 = base64.b64encode(
            ephemeral_priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
        ).decode("ascii")
        job_payload = {**payload, "result_encryption_pubkey_b64": ephemeral_pub_b64}
        raw = validate_remote_brain_outbound(
            job_payload, model_name="OutletScoringJobRequest", anon_map=anon_map
        )
        wire_body = gzip.compress(raw)
        submit = self._send(
            "POST",
            "/v1/brain/outlet-scoring/jobs",
            wire_body,
            extra_headers={"Content-Encoding": "gzip"},
        )
        if submit.status_code != 202:
            raise RemoteBrainOfflineError(f"提交异步售点作业失败 (HTTP {submit.status_code})")
        job_id = str(submit.json()["job_id"])

        for _ in range(10):
            poll = self._send("GET", f"/v1/brain/outlet-scoring/jobs/{job_id}", b"")
            if poll.status_code != 200:
                raise RemoteBrainOfflineError(f"拉取异步作业结果失败 (HTTP {poll.status_code})")
            pdata = poll.json()
            if pdata.get("status") == "completed":
                if pdata.get("encrypted_result") is not None:
                    return _decrypt_x25519_envelope(pdata["encrypted_result"], ephemeral_priv)
                if pdata.get("result") is not None:
                    return dict(pdata["result"])
                raise RemoteBrainOfflineError("异步作业回包缺少结果体")
            time.sleep(0.1)
        raise RemoteBrainOfflineError("异步售点作业轮询超时")

    def diagnose_expert(
        self,
        payload: dict[str, Any],
        *,
        anon_map: SessionAnonMap,
    ) -> dict[str, Any]:
        raw = validate_remote_brain_outbound(
            payload, model_name="ExpertDiagnosisRequest", anon_map=anon_map
        )
        resp = self._send("POST", "/v1/brain/expert-diagnosis", raw)
        if resp.status_code == 403:
            raise PermissionError("当前岗位无权调用该专家诊断")
        if resp.status_code != 200:
            raise RemoteBrainOfflineError(f"云端专家诊断失败 (HTTP {resp.status_code})")
        return dict(resp.json())
