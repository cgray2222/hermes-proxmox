"""Offline tests for the two review findings: the human gate and node quoting.

No Proxmox, no network, no Hermes runtime.
"""

import pytest

from pathlib import Path

from hermes_proxmox import approval, pve_client


# ── the approval hook ────────────────────────────────────────────────────────


def directive(tool_name, **args):
    return approval.approve_write_actions(tool_name=tool_name, args=args)


def test_guest_exec_escalates_with_vmid_and_exact_argv():
    out = directive("pve_guest_exec", vmid=102, command=["df", "-h", "/"])
    assert out["action"] == "approve"
    assert "VM 102" in out["message"]
    assert "df -h /" in out["message"]
    assert out["rule_key"] == "pve_guest_exec:102:df -h /"


def test_guest_exec_string_command_is_parsed_for_the_message():
    out = directive("pve_guest_exec", vmid=102, node="pve", command="systemctl status nginx")
    assert out["action"] == "approve"
    assert "pve" in out["message"]
    assert "systemctl status nginx" in out["message"]


def test_guest_exec_without_node_says_auto_not_blank():
    out = directive("pve_guest_exec", vmid=102, command=["uptime"])
    assert "node auto" in out["message"]


def test_rule_key_is_scoped_per_command_not_per_tool():
    a = directive("pve_guest_exec", vmid=102, command=["uptime"])
    b = directive("pve_guest_exec", vmid=102, command=["rm", "-rf", "/"])
    assert a["rule_key"] != b["rule_key"]


def test_snapshot_create_and_delete_escalate():
    for action in ("create", "delete"):
        out = directive("pve_snapshot", vmid=200, action=action, name="pre-upgrade")
        assert out["action"] == "approve"
        assert action in out["message"]
        assert "pre-upgrade" in out["message"]
        assert "200" in out["message"]


def test_guest_power_escalates_with_action_and_identity():
    out = directive("pve_guest_power", vmid=102, node="pve", action="shutdown")
    assert out["action"] == "approve"
    assert "shutdown" in out["message"]
    assert "102" in out["message"]
    assert "pve" in out["message"]
    assert out["rule_key"] == "pve_guest_power:102:shutdown"


def test_snapshot_list_does_not_escalate():
    assert directive("pve_snapshot", vmid=200, action="list") is None
    assert directive("pve_snapshot", vmid=200) is None  # default action is list


def test_read_tools_pass_through():
    for name in ("pve_list_guests", "pve_guest_status", "pve_node_status", "pve_backup_status"):
        assert directive(name, vmid=102) is None


def test_malformed_args_still_escalate():
    # A model that sends junk must not get a free pass through the gate.
    out = approval.approve_write_actions(tool_name="pve_guest_exec", args=None)
    assert out["action"] == "approve"
    assert "<unparsed command>" in out["message"]
    assert "?" in out["message"]  # unknown vmid is shown, not hidden


def test_unparseable_string_command_still_escalates():
    out = directive("pve_guest_exec", vmid=102, command='"unterminated')
    assert out["action"] == "approve"


def test_hook_never_raises_even_on_garbage(monkeypatch):
    # If describe_write itself blows up the hook must block, not wave the call through.
    def boom(*_a, **_kw):
        raise RuntimeError("gate broke")

    monkeypatch.setattr(approval, "describe_write", boom)
    out = approval.approve_write_actions(tool_name="pve_guest_exec", args={"vmid": 1})
    assert out["action"] == "block"
    assert "could not evaluate" in out["message"]


def test_register_wires_the_hook_and_declares_it():
    """plugin.yaml must advertise the hook it registers, and register() must install it."""
    import yaml

    from hermes_proxmox import register

    class FakeCtx:
        def __init__(self):
            self.hooks = {}
            self.tools = 0

        def register_hook(self, name, callback, **_kw):
            self.hooks.setdefault(name, []).append(callback)

        def register_tool(self, **_kw):
            self.tools += 1

        def register_context_reference(self, _provider):
            pass

    ctx = FakeCtx()
    register(ctx)
    assert list(ctx.hooks) == ["pre_tool_call"]
    assert ctx.hooks["pre_tool_call"][0] is approval.approve_write_actions
    assert ctx.tools == 7

    manifest_path = Path(pve_client.__file__).parent / "plugin.yaml"
    manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    assert manifest["provides_hooks"] == ["pre_tool_call"]
    assert "pve_guest_power" in manifest["provides_tools"]


# ── node quoting ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("node", ["pve", "pve-2", "pve.local", "node_1", "a"])
def test_valid_node_names_pass(node):
    assert pve_client.node_segment(node) == node


@pytest.mark.parametrize(
    "node",
    ["x/../../access", "../..", "pve/../../etc", "pve;rm", "", " ", "a b", "-lead", "x" * 64],
)
def test_path_shaped_node_names_are_rejected(node):
    with pytest.raises(pve_client.PveError):
        pve_client.node_segment(node)


def test_guest_paths_validate_before_building_a_url(monkeypatch):
    monkeypatch.setattr(pve_client, "cluster_guests", lambda: [])

    def explode(*_a, **_kw):
        raise AssertionError("request() must not be reached with a bad node")

    monkeypatch.setattr(pve_client, "request", explode)
    with pytest.raises(pve_client.PveError):
        pve_client.guest_status(102, "x/../../access")
    with pytest.raises(pve_client.PveError):
        pve_client.agent_exec(102, ["uptime"], "x/../../access")


def test_every_node_path_is_quoted():
    """Guard against a future edit re-introducing a bare {node} in a path."""
    import inspect

    source = inspect.getsource(pve_client)
    offenders = [
        line.strip()
        for line in source.splitlines()
        if ("/nodes/" in line and "{node}" in line) or "/{node}/" in line
    ]
    assert offenders == []
