"""开源侧远端云端大脑脱敏客户端包（V22-WO-03，零闭源算法）。"""

from __future__ import annotations

from shangmao.remote_brain.anonymizer import (
    RemoteBrainEgressError,
    RemoteBrainResponseError,
    SessionAnonMap,
    verify_and_render_diagnosis_response,
    verify_and_render_outlet_response,
    verify_frozen_contract_hash,
)
from shangmao.remote_brain.bridge import (
    build_anonymized_outlet_scoring_payload,
    invoke_bleed_stop_diagnosis,
    invoke_churn_diagnosis,
    load_remote_brain_config,
    refresh_opportunities_with_brain,
    save_remote_brain_config,
)
from shangmao.remote_brain.client import (
    RemoteBrainClient,
    RemoteBrainCredentials,
    RemoteBrainOfflineError,
    RemoteBrainUrlError,
    ensure_local_ed25519_keypair,
    is_zero_egress_locked,
    validate_cloud_base_url,
)

__all__ = [
    "RemoteBrainClient",
    "RemoteBrainCredentials",
    "RemoteBrainEgressError",
    "RemoteBrainOfflineError",
    "RemoteBrainResponseError",
    "RemoteBrainUrlError",
    "SessionAnonMap",
    "build_anonymized_outlet_scoring_payload",
    "ensure_local_ed25519_keypair",
    "invoke_bleed_stop_diagnosis",
    "invoke_churn_diagnosis",
    "is_zero_egress_locked",
    "load_remote_brain_config",
    "refresh_opportunities_with_brain",
    "save_remote_brain_config",
    "validate_cloud_base_url",
    "verify_and_render_diagnosis_response",
    "verify_and_render_outlet_response",
    "verify_frozen_contract_hash",
]
