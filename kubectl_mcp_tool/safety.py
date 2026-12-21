"""
Safety mode implementation for kubectl-mcp-server.

Provides read-only and disable-destructive modes to prevent accidental cluster mutations.
"""

from enum import Enum
from typing import Any, Dict, Iterable, Optional
import logging

logger = logging.getLogger("mcp-server")


class SafetyMode(Enum):
    """Safety mode levels for the MCP server."""
    NORMAL = "normal"
    CONFIRM = "confirm"
    READ_ONLY = "read_only"
    DISABLE_DESTRUCTIVE = "disable_destructive"


# Global safety mode state
_current_mode: SafetyMode = SafetyMode.NORMAL

# Delete limits from SafetyConfig (#101). The defaults mirror
# SafetyConfig so the guard holds even before a config file is applied;
# operators opt out with an empty blocked_namespaces list.
_blocked_namespaces: frozenset = frozenset({"kube-system", "kube-public"})
_max_delete_count: int = 10


def get_safety_mode() -> SafetyMode:
    """Get the current safety mode."""
    return _current_mode


def set_safety_mode(mode: SafetyMode) -> None:
    """Set the safety mode globally."""
    global _current_mode
    _current_mode = mode
    logger.info(f"Safety mode set to: {mode.value}")


def set_delete_limits(
    blocked_namespaces: Optional[Iterable[str]] = None,
    max_delete_count: Optional[int] = None,
) -> None:
    """Apply SafetyConfig delete limits globally (config load / reload)."""
    global _blocked_namespaces, _max_delete_count
    if blocked_namespaces is not None:
        _blocked_namespaces = frozenset(
            str(ns).strip() for ns in blocked_namespaces if str(ns).strip()
        )
    if max_delete_count is not None:
        _max_delete_count = int(max_delete_count)
    logger.info(
        "Delete limits: blocked_namespaces=%s max_delete_count=%s",
        sorted(_blocked_namespaces),
        _max_delete_count,
    )


def get_blocked_namespaces() -> frozenset:
    return _blocked_namespaces


def get_max_delete_count() -> int:
    return _max_delete_count


def check_delete_allowed(
    namespace: Optional[str], count: int = 1
) -> Optional[Dict[str, Any]]:
    """Return an error dict if a delete violates the configured limits.

    Enforces SafetyConfig.blocked_namespaces and max_delete_count in every
    safety mode, including NORMAL (#101): the limits are operator policy,
    not a confirmation prompt, so CONFIRM approval cannot override them.
    Returns None when the delete may proceed.
    """
    if namespace and namespace in _blocked_namespaces:
        return {
            "success": False,
            "error": (
                f"Blocked: deletes in namespace '{namespace}' are disabled "
                "by safety.blocked_namespaces (set it to [] to opt out)"
            ),
        }
    if count > _max_delete_count:
        return {
            "success": False,
            "error": (
                f"Blocked: deleting {count} resource(s) exceeds "
                f"safety.max_delete_count={_max_delete_count}"
            ),
        }
    return None


def get_mode_info() -> Dict[str, Any]:
    """Get information about the current safety mode."""
    mode = get_safety_mode()
    return {
        "mode": mode.value,
        "description": {
            SafetyMode.NORMAL: "All operations allowed",
            SafetyMode.CONFIRM: "Confirm destructive operations via elicitation, block if unsupported",
            SafetyMode.READ_ONLY: "Only read operations allowed (no create/update/delete)",
            SafetyMode.DISABLE_DESTRUCTIVE: "Create/update allowed, delete operations blocked",
        }[mode],
        "blocked_namespaces": sorted(_blocked_namespaces),
        "max_delete_count": _max_delete_count,
    }
