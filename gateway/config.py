"""Environment configuration and authentication helpers for the MCP gateway."""

import base64
import os
from dataclasses import dataclass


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

    def __post_init__(self) -> None:
        if self.poll_interval_secs < 0:
            raise ValueError("OPENAPI_POLL_INTERVAL must be >= 0")
        if self.http_timeout_secs <= 0:
            raise ValueError("HTTP_TIMEOUT_SECS must be > 0")

    @classmethod
    def from_env(cls) -> "GatewayConfig":
        poll_raw = os.environ.get("OPENAPI_POLL_INTERVAL", "5.0")
        timeout_raw = os.environ.get("HTTP_TIMEOUT_SECS", "10.0")
        return cls(
            openapi_source=os.environ.get("OPENAPI_SOURCE", "http://127.0.0.1:8001/openapi.json"),
            rest_base_url=os.environ.get("REST_BASE_URL", "http://127.0.0.1:8001"),
            poll_interval_secs=float(poll_raw),
            http_timeout_secs=float(timeout_raw),
            custom_actions_dir=os.environ.get("CUSTOM_ACTIONS_DIR", "custom_actions"),
            auth_basic_user=os.environ.get("REST_BASIC_AUTH_USER", ""),
            auth_basic_password=os.environ.get("REST_BASIC_AUTH_PASSWORD", ""),
            auth_bearer_token=os.environ.get("REST_BEARER_TOKEN", ""),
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
