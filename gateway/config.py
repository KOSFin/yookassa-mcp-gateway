"""Environment configuration and authentication helpers for the MCP gateway."""

import base64
import os
from dataclasses import dataclass
from pathlib import Path


def _parse_bool(value: str, default: bool = False) -> bool:
    if not value:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class GatewayConfig:
    openapi_source: str = "http://127.0.0.1:8001/openapi.json"
    rest_base_url: str = "http://127.0.0.1:8001"
    poll_interval_secs: float = 5.0
    http_timeout_secs: float = 10.0
    custom_actions_dir: str = ""
    auth_basic_user: str = ""
    auth_basic_password: str = ""
    auth_bearer_token: str = ""
    upstream_mcp_url: str = ""
    upstream_mcp_token: str = ""
    upstream_mcp_prefix: str = ""
    require_approval: bool = False
    approval_amount_threshold: int = 10000
    agent_tokens: str = ""
    demo_mode: bool = False
    strict_agent_auth: bool = False
    trusted_proxies: str = ""
    cors_allow_origins: str = ""
    data_dir: str = ""
    admin_api_key: str = ""
    webhook_secret: str = ""
    webhook_allowed_cidrs: str = ""
    trust_proxy_headers: bool = False
    rate_limit_rpm: int = 0
    dedup_window_secs: float = 0.0
    max_response_bytes: int = 262144
    monty_max_processes: int = 2

    def __post_init__(self) -> None:
        if self.poll_interval_secs < 0:
            raise ValueError("OPENAPI_POLL_INTERVAL must be >= 0")
        if self.http_timeout_secs <= 0:
            raise ValueError("HTTP_TIMEOUT_SECS must be > 0")
        if self.approval_amount_threshold < 0:
            raise ValueError("APPROVAL_AMOUNT_THRESHOLD must be >= 0")
        if self.rate_limit_rpm < 0:
            raise ValueError("RATE_LIMIT_RPM must be >= 0")
        if self.dedup_window_secs < 0:
            raise ValueError("DEDUP_WINDOW_SECS must be >= 0")
        if self.max_response_bytes < 4096:
            raise ValueError("MAX_RESPONSE_BYTES must be >= 4096")
        clamped_procs = max(1, min(8, int(self.monty_max_processes)))
        object.__setattr__(self, "monty_max_processes", clamped_procs)

    @classmethod
    def from_env(cls) -> "GatewayConfig":
        poll_raw = os.environ.get("OPENAPI_POLL_INTERVAL", "5.0")
        timeout_raw = os.environ.get("HTTP_TIMEOUT_SECS", "10.0")
        approval_enabled = os.environ.get("APPROVAL_ENABLED", "").strip() or os.environ.get("REQUIRE_APPROVAL", "")
        threshold_raw = os.environ.get("APPROVAL_AMOUNT_THRESHOLD", "10000")
        data_dir = os.environ.get("DATA_DIR", "").strip()
        default_actions = str(Path(data_dir) / "custom_actions") if data_dir else "custom_actions"
        return cls(
            openapi_source=os.environ.get("OPENAPI_SOURCE", "http://127.0.0.1:8001/openapi.json"),
            rest_base_url=os.environ.get("REST_BASE_URL", "http://127.0.0.1:8001"),
            poll_interval_secs=float(poll_raw),
            http_timeout_secs=float(timeout_raw),
            custom_actions_dir=os.environ.get("CUSTOM_ACTIONS_DIR", default_actions),
            auth_basic_user=os.environ.get("REST_BASIC_AUTH_USER", ""),
            auth_basic_password=os.environ.get("REST_BASIC_AUTH_PASSWORD", ""),
            auth_bearer_token=os.environ.get("REST_BEARER_TOKEN", ""),
            upstream_mcp_url=os.environ.get("UPSTREAM_MCP_URL", ""),
            upstream_mcp_token=os.environ.get("UPSTREAM_MCP_TOKEN", ""),
            upstream_mcp_prefix=os.environ.get("UPSTREAM_MCP_PREFIX", ""),
            require_approval=_parse_bool(approval_enabled, default=False),
            approval_amount_threshold=int(threshold_raw),
            agent_tokens=os.environ.get("AGENT_TOKENS", ""),
            demo_mode=_parse_bool(os.environ.get("DEMO_MODE", "")),
            strict_agent_auth=_parse_bool(os.environ.get("STRICT_AGENT_AUTH", "")),
            trusted_proxies=os.environ.get("TRUSTED_PROXIES", ""),
            cors_allow_origins=os.environ.get("CORS_ALLOW_ORIGINS", ""),
            data_dir=data_dir,
            admin_api_key=os.environ.get("ADMIN_API_KEY", "").strip(),
            webhook_secret=os.environ.get("WEBHOOK_SECRET", "").strip(),
            webhook_allowed_cidrs=os.environ.get("WEBHOOK_ALLOWED_CIDRS", "").strip(),
            trust_proxy_headers=_parse_bool(os.environ.get("TRUST_PROXY_HEADERS", ""), default=False),
            rate_limit_rpm=int(os.environ.get("RATE_LIMIT_RPM", "0")),
            dedup_window_secs=float(os.environ.get("DEDUP_WINDOW_SECS", "0")),
            max_response_bytes=int(os.environ.get("MAX_RESPONSE_BYTES", "262144")),
            monty_max_processes=int(os.environ.get("MONTY_MAX_PROCESSES", "2")),
        )

    def build_auth_headers(self) -> dict[str, str]:
        if self.auth_bearer_token:
            return {"Authorization": f"Bearer {self.auth_bearer_token}"}
        if self.auth_basic_user:
            token = base64.b64encode(
                f"{self.auth_basic_user}:{self.auth_basic_password}".encode("utf-8")
            ).decode("ascii")
            return {"Authorization": f"Basic {token}"}
        return {}
