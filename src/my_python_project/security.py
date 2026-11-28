"""Authentication helpers and in-memory rate limiting for the web server.

Everything here is dependency-free and in-process. That fits a single-instance
deployment (Render free plan, or your laptop). Counters reset when the process
restarts, which is acceptable for brute-force and abuse protection.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import threading
import time
from collections import deque
from datetime import datetime, timezone

# --- Session tokens ------------------------------------------------------------


def server_secret() -> str:
    """Key used to sign login cookies.

    Set ``SARA_SECRET_KEY`` to keep users logged in across restarts (Render's
    blueprint generates one). Without it, a random per-process key is used, so
    a restart simply logs everyone out: safe, never a hard-coded default.
    """
    return os.environ.get("SARA_SECRET_KEY", "").strip() or _PROCESS_SECRET


_PROCESS_SECRET = secrets.token_hex(32)


def session_token(pin: str, secret: str) -> str:
    """Opaque cookie value: HMAC of the PIN under the server secret.

    Unlike a plain hash of the PIN, it can't be computed (or brute-forced
    offline) without the secret, and changing either the PIN or the secret
    invalidates every existing session.
    """
    return hmac.new(secret.encode(), f"sara-session-v1::{pin}".encode(), hashlib.sha256).hexdigest()


def tokens_match(given: str | None, expected: str) -> bool:
    """Constant-time comparison, so response timing leaks nothing."""
    return bool(given) and hmac.compare_digest(str(given), expected)


# --- Client identity -------------------------------------------------------------


def client_ip(headers, peer: str | None, *, behind_proxy: bool) -> str:
    """Best-effort client address for rate limiting.

    Behind a reverse proxy (Render), the TCP peer is the proxy, so the first
    ``X-Forwarded-For`` hop is used. That hop can be spoofed by the client,
    which is why login brute-force protection ALSO has a global cap that does
    not depend on the address.
    """
    if behind_proxy:
        fwd = headers.get("x-forwarded-for", "")
        first = fwd.split(",")[0].strip()
        if first:
            return first[:64]
    return peer or "unknown"


# --- Rate limiting -----------------------------------------------------------------


class SlidingWindowLimiter:
    """Allow at most ``limit`` events per ``window`` seconds for each key.

    ``limit <= 0`` disables the limiter. Memory is bounded: idle keys are
    pruned, and at most ``max_keys`` clients are tracked at once.
    """

    def __init__(self, limit: int, window: float, *, max_keys: int = 10_000):
        self.limit = int(limit)
        self.window = float(window)
        self.max_keys = max_keys
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()
        self._last_prune = 0.0

    @property
    def enabled(self) -> bool:
        return self.limit > 0

    def _prune(self, now: float) -> None:
        cutoff = now - self.window
        for key in [k for k, q in self._hits.items() if not q or q[-1] <= cutoff]:
            del self._hits[key]
        self._last_prune = now

    def hit(self, key: str, *, now: float | None = None) -> tuple[bool, int]:
        """Record one event. Returns (allowed, retry_after_seconds)."""
        if not self.enabled:
            return True, 0
        now = time.monotonic() if now is None else now
        with self._lock:
            if now - self._last_prune > self.window or len(self._hits) > self.max_keys:
                self._prune(now)
                if len(self._hits) > self.max_keys:   # flood of distinct keys
                    self._hits.clear()
            q = self._hits.setdefault(key, deque())
            cutoff = now - self.window
            while q and q[0] <= cutoff:
                q.popleft()
            if len(q) >= self.limit:
                return False, max(1, int(q[0] + self.window - now) + 1)
            q.append(now)
            return True, 0


class LoginGuard:
    """Brute-force protection for the PIN form.

    * per client: ``per_ip`` failed attempts per ``window`` seconds, and
    * globally: ``global_limit`` failures per window across ALL clients, so
      rotating IPs / spoofed headers can't be used to guess faster.

    Existing logged-in sessions are unaffected by a lockout.
    """

    def __init__(self, per_ip: int = 5, global_limit: int = 30, window: float = 900):
        self._ip = SlidingWindowLimiter(per_ip, window)
        self._all = SlidingWindowLimiter(global_limit, window)

    def blocked(self, ip: str) -> int:
        """Seconds to wait if this client may not try now, else 0."""
        now = time.monotonic()
        for lim, key in ((self._ip, ip), (self._all, "*")):
            with lim._lock:
                q = lim._hits.get(key)
                cutoff = now - lim.window
                while q and q[0] <= cutoff:
                    q.popleft()
                if q and len(q) >= lim.limit:
                    return max(1, int(q[0] + lim.window - now) + 1)
        return 0

    def failed(self, ip: str) -> None:
        self._ip.hit(ip)
        self._all.hit("*")


class DailyBudget:
    """A global cap on costly requests (AI calls) per UTC day. 0 = unlimited."""

    def __init__(self, limit: int):
        self.limit = int(limit)
        self._day = ""
        self._count = 0
        self._lock = threading.Lock()

    def take(self) -> bool:
        if self.limit <= 0:
            return True
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        with self._lock:
            if today != self._day:
                self._day, self._count = today, 0
            if self._count >= self.limit:
                return False
            self._count += 1
            return True


def is_public_http_url(url: str) -> bool:
    """SSRF guard: True only for http(s) URLs whose host resolves exclusively to
    public internet addresses.

    Blocks loopback (localhost), private LAN ranges, link-local (including the
    169.254.169.254 cloud metadata service), carrier-grade NAT, multicast and
    reserved addresses, so user-supplied links can't make the server probe its
    own network.
    """
    import ipaddress
    import socket
    from urllib.parse import urlsplit

    try:
        parts = urlsplit(url)
        host = parts.hostname
        port = parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError:
        return False
    if parts.scheme not in ("http", "https") or not host:
        return False
    try:
        infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except (OSError, UnicodeError):
        return False
    addrs = {info[4][0].split("%")[0] for info in infos}
    try:
        return bool(addrs) and all(ipaddress.ip_address(a).is_global for a in addrs)
    except ValueError:
        return False


def env_int(name: str, default: int) -> int:
    """Integer env var with a safe fallback for blank / invalid values."""
    try:
        return int(os.environ.get(name, "").strip() or default)
    except ValueError:
        return default


# Security headers added to every response.
BASE_SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    # Cross-site requests carry only the origin (never paths or query
    # strings). OpenStreetMap's tile servers reject requests with no Referer
    # (HTTP 403), and a Google Maps key restricted to this site's address
    # needs it too; "same-origin" sent none.
    "Referrer-Policy": "strict-origin-when-cross-origin",
    # Restrictions that don't limit what the dashboard loads: no plugins, no
    # <base> hijacking, forms only post here, only this site may frame it.
    "Content-Security-Policy": "object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'self'",
    "X-Frame-Options": "SAMEORIGIN",
    # The dashboard itself uses the mic (voice), camera and location.
    "Permissions-Policy": "microphone=(self), camera=(self), geolocation=(self)",
}
# HTTPS-only (cloud): tell browsers to never use plain HTTP for this site.
HSTS_HEADER = ("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
