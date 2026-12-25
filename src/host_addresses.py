"""Best-effort enumeration of this host's reachable IPv4 addresses.

Used by the pairing UI to offer LAN and Tailscale endpoints to a phone.
Mirrors the tray bind-picker filtering: virtual/VPN adapters, loopback and
link-local addresses are skipped. Never raises.
"""

from __future__ import annotations

import logging
import socket

logger = logging.getLogger(__name__)

_VIRTUAL_MARKERS = (
    "vethernet",
    "hyper-v",
    "wsl",
    "docker",
    "virtualbox",
    "vmware",
    "loopback",
    "default switch",
    "npcap",
    "tap-",
    "bluetooth",
    "vpn",
    "wgpia",
    "wireguard",
)


def _is_usable_ipv4(ip: str) -> bool:
    return bool(
        ip
        and not ip.startswith("127.")
        and ip != "0.0.0.0"
        and not ip.startswith("169.254.")
    )


def enumerate_host_ipv4_entries() -> list[tuple[str, str]]:
    """Return deduplicated ``(ip, interface_name)`` IPv4 entries.

    Order follows the first enumeration (psutil interface order, or the
    ``socket.gethostbyname_ex`` fallback). Never raises: on failure the
    caller simply gets fewer or no endpoints.
    """
    found: list[tuple[str, str]] = []
    seen: set[str] = set()
    try:
        import psutil

        for name, addrs in psutil.net_if_addrs().items():
            name_text = str(name or "")
            if any(
                marker in name_text.lower() for marker in _VIRTUAL_MARKERS
            ):
                continue
            for addr in addrs:
                if addr.family != socket.AF_INET:
                    continue
                ip = str(addr.address or "")
                if not _is_usable_ipv4(ip):
                    continue
                if ip not in seen:
                    seen.add(ip)
                    found.append((ip, name_text))
        if found:
            return found
    except Exception:
        logger.debug(
            "psutil host address enumeration failed; falling back",
            exc_info=True,
        )

    try:
        _, _, ipaddrlist = socket.gethostbyname_ex(socket.gethostname())
        for ip in ipaddrlist:
            if not isinstance(ip, str):
                continue
            if not _is_usable_ipv4(ip):
                continue
            if ip not in seen:
                seen.add(ip)
                found.append((ip, ""))
    except Exception:
        logger.debug("Host address enumeration failed", exc_info=True)
    return found


def host_lan_ips() -> list[str]:
    """Return this host's filtered, deduplicated non-loopback IPv4 list."""
    return [ip for ip, _name in enumerate_host_ipv4_entries()]


__all__ = [
    "enumerate_host_ipv4_entries",
    "host_lan_ips",
]
