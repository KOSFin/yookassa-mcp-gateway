"""Production security primitives: Admin API key, YooKassa webhook CIDR/secret, rate limiting, and ASGI middleware."""

from __future__ import annotations

import hmac
import ipaddress
import json
import math
import re
import time
from collections import deque
from typing import Any
from uuid import uuid4

from starlette.requests import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

YOOKASSA_WEBHOOK_CIDRS: tuple[str, ...] = (
    "185.71.76.0/27",
    "185.71.77.0/27",
    "77.75.153.0/25",
    "77.75.156.11/32",
    "77.75.156.35/32",
    "77.75.154.128/25",
    "2a02:5180::/32",
)

IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network
_SAFE_REQ_ID_RE = re.compile(r"^[a-zA-Z0-9_.:-]{1,64}$")


def parse_allowed_cidrs(raw: str) -> tuple[IPNetwork, ...]:
    """Parse CIDR allow-list CSV, expanding 'yookassa' into official YooKassa webhook networks."""
    cleaned = raw.strip()
    if not cleaned:
        return ()
    networks: list[IPNetwork] = []
    for token in cleaned.split(","):
        part = token.strip()
        if not part:
            continue
        if part.lower() == "yookassa":
            for preset in YOOKASSA_WEBHOOK_CIDRS:
                networks.append(ipaddress.ip_network(preset, strict=False))
        else:
            networks.append(ipaddress.ip_network(part, strict=False))
    return tuple(networks)


DEFAULT_TRUSTED_PROXIES = parse_allowed_cidrs("127.0.0.0/8,::1/128,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16")


def _client_ip_from_headers(
    headers: dict[str, str],
    client_host: str,
    trust_proxy_headers: bool,
    trusted_proxies: tuple[IPNetwork, ...] = (),
) -> str:
    if not trust_proxy_headers and not trusted_proxies:
        return client_host
    networks = trusted_proxies or DEFAULT_TRUSTED_PROXIES
    try:
        if not any(ipaddress.ip_address(client_host) in net for net in networks):
            return client_host
        # The trusted ingress must strip or overwrite client-supplied CF-Connecting-IP.
        cf_ip = headers.get("cf-connecting-ip", "").strip()
        for hop in reversed(headers.get("x-forwarded-for", "").split(",")):
            if not hop.strip():
                continue
            address = ipaddress.ip_address(hop.strip())
            if not any(address in net for net in networks):
                return str(address)
        if cf_ip:
            return str(ipaddress.ip_address(cf_ip))
    except ValueError:
        pass
    return client_host


def extract_client_ip(
    request: Request,
    trust_proxy_headers: bool,
    trusted_proxies: tuple[IPNetwork, ...] = (),
) -> str:
    headers = {k.lower(): v for k, v in request.headers.items()}
    host = request.client.host if request.client else ""
    return _client_ip_from_headers(headers, host, trust_proxy_headers, trusted_proxies)


def verify_admin_request(request: Request, admin_api_key: str) -> bool:
    """Validate X-Admin-Key or Bearer token when ADMIN_API_KEY is configured."""
    if not admin_api_key:
        return True
    key_hdr = request.headers.get("x-admin-key", "").strip()
    if key_hdr and hmac.compare_digest(key_hdr, admin_api_key):
        return True
    auth_hdr = request.headers.get("authorization", "").strip()
    if auth_hdr.lower().startswith("bearer "):
        token = auth_hdr[7:].strip()
        if token and hmac.compare_digest(token, admin_api_key):
            return True
    return False


def verify_webhook_request(
    request: Request,
    *,
    secret: str,
    allowed_cidrs: tuple[IPNetwork, ...],
    trust_proxy_headers: bool,
    trusted_proxies: tuple[IPNetwork, ...] = (),
) -> tuple[bool, str]:
    """Verify YooKassa webhook shared secret and/or source CIDR allow-list."""
    if secret:
        provided = (
            request.headers.get("x-webhook-secret", "").strip()
            or request.query_params.get("secret", "").strip()
        )
        if not provided or not hmac.compare_digest(provided, secret):
            return False, "Неверный или отсутствующий секрет вебхука (WEBHOOK_SECRET)"

    if allowed_cidrs:
        client_ip_raw = extract_client_ip(request, trust_proxy_headers, trusted_proxies)
        try:
            ip_obj = ipaddress.ip_address(client_ip_raw)
        except ValueError:
            return False, f"Не удалось определить IP-адрес отправителя вебхука ({client_ip_raw or 'empty'})"
        if not any(ip_obj in net for net in allowed_cidrs):
            return False, f"IP-адрес {client_ip_raw} не входит в белый список вебхуков"

    return True, "ok"


class SlidingWindowRateLimiter:
    """In-memory per-client 60-second sliding window rate limiter."""

    def __init__(self, rpm: int) -> None:
        self.rpm = max(0, int(rpm))
        self._buckets: dict[str, deque[float]] = {}

    @property
    def enabled(self) -> bool:
        return self.rpm > 0

    def allow(self, key: str) -> tuple[bool, int]:
        if self.rpm <= 0:
            return True, 0
        now = time.monotonic()
        cutoff = now - 60.0
        bucket = self._buckets.get(key)
        if bucket is None:
            bucket = deque()
            self._buckets[key] = bucket
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()
        if len(bucket) >= self.rpm:
            retry_after = max(1, math.ceil(60.0 - (now - bucket[0])))
            return False, retry_after
        bucket.append(now)
        if len(self._buckets) > 4096:
            stale = [k for k, q in self._buckets.items() if not q or q[-1] <= cutoff]
            for k in stale:
                self._buckets.pop(k, None)
        return True, 0


class ProductionMiddleware:
    """Streaming-safe ASGI middleware enforcing security headers, X-Request-Id, and optional rate limits."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        rate_limit_rpm: int = 0,
        trust_proxy_headers: bool = False,
        trusted_proxies: tuple[IPNetwork, ...] = (),
    ) -> None:
        self.app = app
        self.limiter = SlidingWindowRateLimiter(rate_limit_rpm)
        self.trust_proxy_headers = trust_proxy_headers
        self.trusted_proxies = trusted_proxies
        self.login_limiter = SlidingWindowRateLimiter(min(rate_limit_rpm, 30))
        self.ui_limiter = SlidingWindowRateLimiter(max(rate_limit_rpm, 60))

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        raw_headers = scope.get("headers") or []
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in raw_headers}

        incoming_rid = headers.get("x-request-id", "").strip()
        request_id = incoming_rid if _SAFE_REQ_ID_RE.fullmatch(incoming_rid) else uuid4().hex[:16]

        if self.limiter.enabled and (
            path == "/mcp" or path.startswith("/mcp/") or path.startswith("/api/")
            or path in {"/webhooks/yookassa", "/mapping", "/metrics", "/accounts/login"}
        ):
            client_tuple = scope.get("client")
            client_host = client_tuple[0] if client_tuple else ""
            key = _client_ip_from_headers(headers, client_host, self.trust_proxy_headers, self.trusted_proxies)
            limiter = self.limiter
            if path == "/accounts/login":
                limiter = self.login_limiter
            elif path in {"/mapping", "/metrics", "/api/dashboard"}:
                limiter = self.ui_limiter
            allowed, retry_after = limiter.allow(key)
            if not allowed:
                body = json.dumps(
                    {
                        "error": "Превышен лимит частоты запросов к шлюзу. Сделайте паузу перед повтором.",
                        "retry_after": retry_after,
                        "request_id": request_id,
                    },
                    ensure_ascii=False,
                ).encode("utf-8")
                resp_headers = [
                    (b"content-type", b"application/json; charset=utf-8"),
                    (b"content-length", str(len(body)).encode("ascii")),
                    (b"retry-after", str(retry_after).encode("ascii")),
                    (b"x-request-id", request_id.encode("ascii")),
                    (b"x-content-type-options", b"nosniff"),
                    (b"x-frame-options", b"DENY"),
                    (b"referrer-policy", b"no-referrer"),
                ]
                await send({"type": "http.response.start", "status": 429, "headers": resp_headers})
                await send({"type": "http.response.body", "body": body})
                return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                msg_headers: list[tuple[bytes, bytes]] = list(message.get("headers") or [])
                existing = {k.lower() for k, _ in msg_headers}
                additions = (
                    (b"x-request-id", request_id.encode("ascii")),
                    (b"x-content-type-options", b"nosniff"),
                    (b"x-frame-options", b"DENY"),
                    (b"referrer-policy", b"no-referrer"),
                )
                for h_name, h_val in additions:
                    if h_name not in existing:
                        msg_headers.append((h_name, h_val))
                message = {**message, "headers": msg_headers}
            await send(message)

        await self.app(scope, receive, send_with_headers)
