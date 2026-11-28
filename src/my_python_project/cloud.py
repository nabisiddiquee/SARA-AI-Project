"""Deployment mode: LOCAL_MODE (your own laptop) or CLOUD_MODE (a public server).

LOCAL_MODE is the default and keeps every feature: Sara drives this computer's
apps, power, files, Bluetooth, WhatsApp, camera snapshots and so on.

CLOUD_MODE is for hosting on a shared/public server such as Render. Anything
that would control the *server* machine, or act on the owner's personal
accounts (WhatsApp, Gmail SMTP, Blue Star AC), is switched off, because:

* on a cloud box those actions are meaningless (no screen, no Bluetooth), and
* a public URL must never let a visitor shut down, browse or write files on the
  host, or send messages in the owner's name.

Choose the mode with ``SARA_MODE=cloud`` / ``SARA_MODE=local``. When it is not
set, Render is detected automatically (it sets ``RENDER=true``) so a deploy is
never accidentally left in LOCAL_MODE.
"""

from __future__ import annotations

import functools
import os
from collections.abc import Callable
from typing import Any, TypeVar

LOCAL_MODE = "local"
CLOUD_MODE = "cloud"

# Minimum PIN length enforced in CLOUD_MODE (LOCAL_MODE keeps short PINs working).
CLOUD_MIN_PIN_LENGTH = 6

# HTTP routes that control this machine's hardware/desktop or the owner's
# accounts. In CLOUD_MODE they answer 403 before reaching any handler.
CLOUD_BLOCKED_PREFIXES: tuple[str, ...] = (
    "/bluetooth",      # local Bluetooth radio / pairing (Windows WinRT)
    "/ac",             # Blue Star AC: owner's account credentials
    "/schedule",       # daily WhatsApp note sender (pyautogui on the desktop)
    "/notes/send",     # sends a note over WhatsApp
    "/captures",       # face snapshots written to the server's disk
    "/remote",         # LAN phone-remote for a laptop on the same Wi-Fi
)

F = TypeVar("F", bound=Callable[..., Any])


def mode() -> str:
    """The current deployment mode, read fresh from the environment."""
    raw = os.environ.get("SARA_MODE", "").strip().lower()
    if raw in (LOCAL_MODE, CLOUD_MODE):
        return raw
    if os.environ.get("RENDER") or os.environ.get("RENDER_SERVICE_ID"):
        return CLOUD_MODE
    return LOCAL_MODE


def is_cloud() -> bool:
    return mode() == CLOUD_MODE


def is_blocked_path(path: str) -> bool:
    """True if this HTTP path is a desktop-only route that CLOUD_MODE disables."""
    # Match whole path segments: "/remote" and "/remote/say", never "/remoteish".
    return any(path == p or path.startswith(p + "/") for p in CLOUD_BLOCKED_PREFIXES)


def pin_diagnostics(pin: str, *, cloud_mode: bool) -> list[str]:
    """Safe startup report about the PIN configuration.

    Contains only three booleans: never the PIN itself, its length or any part
    of it, and no other environment values. Printed once at startup so the
    host's logs (e.g. Render → Logs) show why the server is locked.
    """
    configured = bool(pin)
    length_ok = len(pin) >= CLOUD_MIN_PIN_LENGTH

    def b(v: bool) -> str:
        return "true" if v else "false"

    lines = [
        f"SARA_PIN configured: {b(configured)}",
        f"Minimum length valid: {b(length_ok)}",
        f"Cloud mode enabled: {b(cloud_mode)}",
    ]
    if cloud_mode and not length_ok:
        lines.append(
            f"Cloud mode is locked: add SARA_PIN ({CLOUD_MIN_PIN_LENGTH}+ characters) to this "
            "service's environment variables and redeploy. Only /health is served until then."
        )
    return lines


def desktop_only_message(feature: str, *, hi: bool = False) -> str:
    """Friendly reply for a command that only works on the owner's own computer."""
    if hi:
        return (f"यह सुविधा ({feature}) सिर्फ़ आपके अपने कंप्यूटर पर चलती है। "
                "क्लाउड वर्ज़न में सुरक्षा के लिए बंद है।")
    return (f"{feature} only works when Sara runs on your own computer. "
            "It is disabled in the cloud version for safety.")


def desktop_only(default: Any) -> Callable[[F], F]:
    """Decorator: in CLOUD_MODE skip the call and return ``default`` instead.

    A second line of defence under the command router, so a desktop side effect
    (power off, launch an app, send a WhatsApp...) can't run on a cloud server
    even if some new code path reaches it.
    """

    def wrap(fn: F) -> F:
        @functools.wraps(fn)
        def inner(*args: Any, **kwargs: Any) -> Any:
            if is_cloud():
                return default
            return fn(*args, **kwargs)

        return inner  # type: ignore[return-value]

    return wrap
