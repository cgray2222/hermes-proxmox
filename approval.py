"""Human gate for the write paths.

``confirm: true`` is set by the model in the same call, so it is a speed bump, not a
security control: under cron, in the gateway, or after a prompt injection nothing ever
stops the tool. This module registers a ``pre_tool_call`` hook that escalates every
write-capable Proxmox call to Hermes' own approval prompt
(``{"action": "approve", ...}`` in ``hermes_cli/plugins.py``), which a human has to
answer. Snapshot writes, guest exec, and guest power changes all use this gate. The prompt
is fail-closed: if the approval client is missing, errors, or times
out, the call is blocked.

The message names the guest and the exact change; ``rule_key`` scopes an ``[a]lways``
answer to that one command on that one guest, so approving ``uptime`` on VM 102 never
approves a different command.
"""

from __future__ import annotations

import shlex
from typing import Any, Dict, List, Optional

# Tools that can change state. Everything else is read-only and passes straight through.
WRITE_TOOLS = frozenset({"pve_guest_exec", "pve_snapshot", "pve_guest_power"})
SNAPSHOT_WRITES = frozenset({"create", "delete"})
MAX_RULE_KEY = 200


def _argv(raw: Any) -> List[str]:
    """Best-effort argv from the same shapes the tool accepts. Never raises."""
    try:
        if isinstance(raw, str):
            return shlex.split(raw)
        if isinstance(raw, (list, tuple)):
            return [str(part) for part in raw]
    except Exception:
        return []
    return []


def _rule_key(tool_name: str, vmid: Any, detail: str) -> str:
    key = f"{tool_name}:{vmid}:{detail}".strip()
    return key[:MAX_RULE_KEY]


def describe_write(tool_name: str, args: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Return the approval directive for a write call, or ``None`` to let it proceed.

    Only the shape of the call is inspected — no network, no credential read, no
    exceptions. A malformed call still escalates (the tool itself then reports the
    error), so a bad argument never becomes a way past the gate.
    """
    if tool_name not in WRITE_TOOLS:
        return None
    data: Dict[str, Any] = args if isinstance(args, dict) else {}
    vmid = data.get("vmid", "?")
    node = str(data.get("node") or "").strip() or "node auto"

    if tool_name == "pve_guest_power":
        action = str(data.get("action") or "<unspecified>").strip().lower()
        return {
            "action": "approve",
            "message": f"pve_guest_power will {action} guest {vmid} ({node})",
            "rule_key": _rule_key(tool_name, vmid, action),
        }

    if tool_name == "pve_guest_exec":
        command = _argv(data.get("command"))
        shown = shlex.join(command) if command else "<unparsed command>"
        return {
            "action": "approve",
            "message": (
                f"pve_guest_exec will run inside VM {vmid} ({node}) as the guest agent's "
                f"user (root/SYSTEM): {shown}"
            ),
            "rule_key": _rule_key(tool_name, vmid, shown),
        }

    action = str(data.get("action") or "list").strip().lower()
    if action not in SNAPSHOT_WRITES:
        return None
    name = str(data.get("name") or "").strip() or "<unnamed>"
    return {
        "action": "approve",
        "message": (
            f"pve_snapshot will {action} snapshot {name!r} on guest {vmid} ({node})"
        ),
        "rule_key": _rule_key(tool_name, vmid, f"{action}:{name}"),
    }


def approve_write_actions(tool_name: str = "", args: Optional[Dict[str, Any]] = None, **_kwargs: Any):
    """``pre_tool_call`` hook: escalate writes to the operator, let reads through."""
    try:
        return describe_write(tool_name, args)
    except Exception:
        # A gate that cannot decide must not wave the call through.
        return {
            "action": "block",
            "message": f"BLOCKED: proxmox approval gate could not evaluate {tool_name}",
        }


__all__ = ["approve_write_actions", "describe_write", "WRITE_TOOLS", "SNAPSHOT_WRITES"]
