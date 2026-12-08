"""模型网关：国内合规、OpenAI 兼容、可切换。

- base_url / model 由配置给；密钥只从环境变量名引用，代码与日志不出现密钥值；
- 未配置时 fail-closed：抛 GatewayError，由调用方回落确定性模板；
- 本模块不含任何业务数字计算。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from urllib.parse import urlparse

import httpx

from shangmao.config import Settings


class GatewayError(RuntimeError):
    """网关不可用（未配置/网络失败/非 2xx/超体量）。调用方应回落确定性模板。"""


def _is_loopback_url(url: str) -> bool:
    """回环地址直连免走宿主机系统代理（防止 ALL_PROXY=socks5://... 阻断本机 Ollama）。"""
    try:
        host = (urlparse(url).hostname or "").strip().lower()
    except ValueError:
        return False
    return host in {"127.0.0.1", "localhost", "::1"}


@dataclass
class LLMGateway:
    base_url: str
    model: str
    api_key: str
    timeout_seconds: float = 30.0
    allow_external_calls: bool = True
    max_tokens: int = 1024
    max_response_bytes: int = 2_000_000

    @classmethod
    def from_settings(
        cls,
        settings: Settings | None = None,
        *,
        allow_external_calls: bool = True,
    ) -> LLMGateway:
        if not allow_external_calls:
            raise GatewayError(
                "纯本地零出网模式（pure_on_premise_template_only）禁止启用外部 LLM 网关"
            )
        s = settings or Settings()
        if not s.llm_base_url or not s.llm_model:
            raise GatewayError("LLM 未配置（SMB_LLM_BASE_URL / SMB_LLM_MODEL）")
        key = os.environ.get(s.llm_api_key_env, "")
        if not key:
            raise GatewayError(f"LLM 密钥环境变量 {s.llm_api_key_env} 未配置")
        return cls(
            base_url=s.llm_base_url,
            model=s.llm_model,
            api_key=key,
            allow_external_calls=allow_external_calls,
        )

    def chat(
        self,
        messages: list[dict[str, str]],
        *,
        temperature: float = 0.0,
        max_tokens: int | None = None,
        timeout_seconds: float | None = None,
    ) -> str:
        """一次对话补全。纯本地零出网、超体量或任何失败都抛 GatewayError，不在此处兜底。"""
        if not self.allow_external_calls:
            raise GatewayError("纯本地零出网模式（pure_on_premise_template_only）禁止调用外部 LLM")
        eff_max_tokens = (
            min(max(1, max_tokens), self.max_tokens)
            if isinstance(max_tokens, int) and not isinstance(max_tokens, bool)
            else self.max_tokens
        )
        read_limit = max(
            1.0,
            float(timeout_seconds if timeout_seconds is not None else self.timeout_seconds),
        )
        req_timeout = httpx.Timeout(
            connect=min(3.0, read_limit),
            read=read_limit,
            write=min(5.0, read_limit),
            pool=min(3.0, read_limit),
        )
        chunks: list[bytes] = []
        total_bytes = 0
        url = f"{self.base_url.rstrip('/')}/chat/completions"
        req_headers = {"Authorization": f"Bearer {self.api_key}"}
        req_json = {
            "model": self.model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": eff_max_tokens,
        }
        try:
            if _is_loopback_url(self.base_url):
                with (
                    httpx.Client(trust_env=False, timeout=req_timeout) as client,
                    client.stream("POST", url, headers=req_headers, json=req_json) as resp,
                ):
                    if resp.status_code != 200:
                        raise GatewayError(f"LLM 网关返回 {resp.status_code}")
                    for chunk in resp.iter_bytes():
                        total_bytes += len(chunk)
                        if total_bytes > self.max_response_bytes:
                            raise GatewayError(
                                f"LLM 网关响应体超过上限 {self.max_response_bytes} 字节"
                            )
                        chunks.append(chunk)
            else:
                with httpx.stream(
                    "POST",
                    url,
                    headers=req_headers,
                    json=req_json,
                    timeout=req_timeout,
                ) as resp:
                    if resp.status_code != 200:
                        raise GatewayError(f"LLM 网关返回 {resp.status_code}")
                    for chunk in resp.iter_bytes():
                        total_bytes += len(chunk)
                        if total_bytes > self.max_response_bytes:
                            raise GatewayError(
                                f"LLM 网关响应体超过上限 {self.max_response_bytes} 字节"
                            )
                        chunks.append(chunk)
        except GatewayError:
            raise
        except (httpx.HTTPError, ImportError, RuntimeError, ValueError) as e:
            raise GatewayError(f"LLM 网关初始化或网络失败: {type(e).__name__}") from e
        try:
            payload = json.loads(b"".join(chunks).decode("utf-8"))
            content = payload["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError, UnicodeDecodeError, ValueError) as e:
            raise GatewayError("LLM 网关返回结构异常") from e
        if not isinstance(content, str) or not content.strip():
            raise GatewayError("LLM 网关返回空内容")
        return content
