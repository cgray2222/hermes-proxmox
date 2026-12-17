"""Proxmox VE plugin for Hermes Agent.

Public surface only: ``ctx.register_tool`` for the seven ``pve_*`` tools, one ``@pve:``
context reference, and one ``pre_tool_call`` hook that escalates writes to a human.
Nothing here patches or introspects Hermes core.

Layout:
    plugin.yaml      manifest (the catalog PR pins this tree)
    pve_client.py    stdlib HTTP client + credential resolution
    tools.py         tool schemas and handlers
    approval.py      ``pre_tool_call`` gate for snapshot writes, guest exec and power
    references.py    ``@pve:<target>`` context reference provider
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


def register(ctx) -> None:
    """Plugin entry point — called by the Hermes plugin loader.

    Registration order matters only for readability. The approval hook is registered
    without a try/except on purpose: if the gate cannot be installed, the plugin must
    fail to load rather than expose ungated write tools.
    """
    from .approval import approve_write_actions

    ctx.register_hook("pre_tool_call", approve_write_actions)

    from .tools import register_tools

    register_tools(ctx)

    try:
        from .references import PveContextReference

        ctx.register_context_reference(PveContextReference())
    except Exception as exc:  # a broken reference must never block the tools
        logger.warning("proxmox: @pve: context reference not registered: %s", exc)


__all__ = ["register"]
