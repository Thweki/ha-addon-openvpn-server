"""Build support reports from a closed set of fields, never from raw logs or config."""
from __future__ import annotations

from typing import Any

from .health import CRL_WARN_DAYS


# Free-form check details may contain endpoints, routes or external errors.
# Advice here must stay generic, even when a future check adds new fields.
ADVICE = {
    "lan_forwarding": "Check the LAN access setting and the forwarding rules on the host.",
    "ip_forward": "Check IPv4 forwarding on the host if clients need LAN access.",
    "lan_networks": "Review the configured LAN networks if local devices are unreachable.",
    "crl": "Review the revocation list in the panel and rebuild it if needed.",
    "public_endpoint": "Check the public endpoint before exporting client profiles.",
    "port_mapping": "Check that the router forwards the public port to the listening port.",
    "transport": "Check that clients and the router use the configured transport.",
    "configuration": "Read configuration warnings locally in the Health panel.",
}
LEVELS = ("ok", "warn", "error")


def _flag(value: Any) -> bool | None:
    return value if type(value) is bool else None


def _state(value: Any, choices: tuple[str, ...]) -> str:
    return value if isinstance(value, str) and value in choices else "unknown"


def _crl_window(days: Any) -> str:
    if type(days) is not int:
        return "unknown"
    if days <= 0:
        return "expired"
    return "due_soon" if days < CRL_WARN_DAYS else "current"


def support_report(status: dict[str, Any], runtime: dict[str, Any] | None = None) -> dict[str, Any]:
    """Construct a new report. Unknown text and nested objects never flow through."""
    summary = status.get("summary", {})
    network = status.get("networking", {})
    health = status.get("health", {})
    clients = status.get("clients", [])
    checks = {}
    for check in health.get("checks", []):
        name = check.get("name")
        if not isinstance(name, str) or name not in ADVICE:
            continue
        level = _state(check.get("status"), LEVELS)
        # Several configuration warnings can share one name.
        order = ("ok", "unknown", "warn", "error")
        if name not in checks or order.index(level) > order.index(checks[name]):
            checks[name] = level

    runtime = runtime or {}
    restarts = runtime.get("openvpn_restarts")
    running = _flag(runtime.get("openvpn_running"))
    recommendations = [ADVICE[name] for name, level in checks.items() if level in ("warn", "error")]
    if running is False:
        recommendations.insert(0, "Review the local add-on log to determine why OpenVPN is stopped.")
    return {
        "schema": 1,
        "health": _state(health.get("status"), LEVELS),
        "checks": checks,
        "next_steps": recommendations,
        "runtime": {
            "running": running,
            "has_restarted": restarts > 0 if type(restarts) is int and restarts >= 0 else None,
        },
        "network": {
            "protocol": _state(summary.get("protocol"), ("udp", "tcp")),
            "forwarding": _flag(network.get("ip_forward")),
            "nat": _flag(summary.get("nat_enabled")),
            "lan_access": _flag(summary.get("lan_access")),
            "redirect_gateway": _flag(summary.get("redirect_gateway")),
            "pushed_routes": len(status.get("routes", [])),
        },
        "crl": _crl_window(status.get("crl", {}).get("days_remaining")),
        "clients": {
            "total": len(clients),
            "online": sum(client.get("online") is True for client in clients),
            "revoked": sum(client.get("status") == "revoked" for client in clients),
        },
    }
