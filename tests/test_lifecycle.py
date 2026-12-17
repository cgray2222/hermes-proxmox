"""Offline lifecycle-control tests; all Proxmox access is mocked."""

import pytest

from hermes_proxmox import pve_client


def test_power_action_uses_kind_specific_path_and_shutdown_parameters(monkeypatch):
    calls = []
    monkeypatch.setattr(pve_client, "resolve_node", lambda vmid, node=None: "pve-1")
    monkeypatch.setattr(pve_client, "request", lambda method, path, **kwargs: calls.append((method, path, kwargs)) or "UPID:test")

    for kind in ("qemu", "lxc"):
        for action in ("start", "shutdown", "stop"):
            assert pve_client.guest_power_action(102, kind, action, "pve-1") == "UPID:test"

    assert [(method, path) for method, path, _ in calls] == [
        ("POST", f"/nodes/pve-1/{kind}/102/status/{action}")
        for kind in ("qemu", "lxc")
        for action in ("start", "shutdown", "stop")
    ]
    shutdown_calls = [kwargs for _, path, kwargs in calls if path.endswith("/shutdown")]
    assert all(call.get("params") == {"forceStop": 0} for call in shutdown_calls)
    assert all("timeout" not in call for call in shutdown_calls)
    assert all(call.get("params") is None for _, path, call in calls if not path.endswith("/shutdown"))


def test_request_distinguishes_api_rejection_from_transport_ambiguity(monkeypatch):
    import urllib.error

    cfg = pve_client.PveConfig("pve", 8006, "token", True, 5)
    class FailedOpener:
        def __init__(self, error):
            self.error = error
        def open(self, *_args, **_kwargs):
            raise self.error

    monkeypatch.setattr(
        pve_client,
        "_opener",
        lambda _cfg: FailedOpener(
            urllib.error.HTTPError("https://pve/api", 400, "bad request", {}, None)
        ),
    )
    with pytest.raises(pve_client.PveApiError):
        pve_client.request("POST", "/nodes/pve/qemu/102/status/stop", cfg=cfg)

    monkeypatch.setattr(
        pve_client, "_opener", lambda _cfg: FailedOpener(urllib.error.URLError("connection lost"))
    )
    with pytest.raises(pve_client.PveError) as exc:
        pve_client.request("POST", "/nodes/pve/qemu/102/status/stop", cfg=cfg)
    assert not isinstance(exc.value, pve_client.PveApiError)

    monkeypatch.setattr(
        pve_client,
        "_opener",
        lambda _cfg: FailedOpener(
            urllib.error.HTTPError("https://pve/api", 503, "service unavailable", {}, None)
        ),
    )
    with pytest.raises(pve_client.PveError) as exc:
        pve_client.request("POST", "/nodes/pve/qemu/102/status/stop", cfg=cfg)
    assert not isinstance(exc.value, pve_client.PveApiError)


def test_wait_for_task_returns_terminal_status_without_waiting(monkeypatch):
    import time

    clock = iter((10.0, 10.0))
    monkeypatch.setattr(time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(pve_client, "task_status", lambda _upid: {
        "status": "stopped", "exitstatus": "OK"
    })
    monkeypatch.setattr(time, "sleep", lambda _interval: (_ for _ in ()).throw(
        AssertionError("terminal task status should return without sleeping")
    ))

    assert pve_client.wait_for_task("UPID:test", timeout=300.0) == {
        "status": "stopped", "exitstatus": "OK"
    }


def test_wait_for_task_returns_last_status_when_finite_wait_expires(monkeypatch):
    import time

    now = [0.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    monkeypatch.setattr(time, "sleep", lambda interval: now.__setitem__(0, now[0] + interval))
    monkeypatch.setattr(pve_client, "task_status", lambda _upid: {"status": "running"})

    assert pve_client.wait_for_task("UPID:test", timeout=1.0, interval=0.5) == {
        "status": "running", "timed_out": True, "upid": "UPID:test"
    }


def test_invalid_task_status_after_submission_returns_unknown_with_upid(monkeypatch):
    import json
    from hermes_proxmox import tools

    monkeypatch.setattr(pve_client, "cluster_guests", lambda: [
        {"vmid": 102, "name": "haos", "type": "qemu", "node": "pve-1", "status": "stopped"}
    ])
    monkeypatch.setattr(pve_client, "guest_status", lambda *_args: {"status": "stopped"})
    monkeypatch.setattr(pve_client, "guest_power_action", lambda *_args: "UPID:task")
    monkeypatch.setattr(pve_client, "wait_for_task", lambda *_args, **_kwargs:
                        (_ for _ in ()).throw(pve_client.PveError("invalid task status")))

    result = json.loads(tools.pve_guest_power({"vmid": 102, "action": "start", "confirm": True}))
    assert result["status"] == "unknown"
    assert result["upid"] == "UPID:task"


def test_power_tool_verifies_final_state_with_guest_status(monkeypatch):
    import json

    inventory = [{"vmid": 102, "name": "haos", "type": "qemu", "node": "pve-1", "status": "stopped"}]
    monkeypatch.setattr(pve_client, "cluster_guests", lambda: inventory)
    status_calls = []
    status_values = iter(({"status": "stopped"}, {"status": "running"}))
    monkeypatch.setattr(pve_client, "guest_status", lambda vmid, node=None: status_calls.append(
        (vmid, node)
    ) or next(status_values))
    calls = []
    wait_calls = []
    monkeypatch.setattr(pve_client, "guest_power_action", lambda *a: calls.append(a) or "UPID:pve-1:task")
    monkeypatch.setattr(pve_client, "wait_for_task", lambda upid, timeout=None: wait_calls.append(
        (upid, timeout)
    ) or {"status": "stopped", "exitstatus": "OK"})

    from hermes_proxmox import tools
    result = json.loads(tools.pve_guest_power({"vmid": 102, "action": "start", "confirm": True}))

    assert result == {
        "status": "success", "action": "start",
        "target": {"vmid": 102, "name": "haos", "type": "qemu", "node": "pve-1"},
    }
    assert calls == [(102, "qemu", "start", "pve-1")]
    assert wait_calls == [("UPID:pve-1:task", 300.0)]
    assert status_calls == [(102, "pve-1"), (102, "pve-1")]


def test_power_timeout_returns_unknown_with_target_reason_and_upid(monkeypatch):
    import json
    from hermes_proxmox import tools

    inventory = [{"vmid": 102, "name": "haos", "type": "qemu", "node": "pve-1", "status": "stopped"}]
    monkeypatch.setattr(pve_client, "cluster_guests", lambda: inventory)
    monkeypatch.setattr(pve_client, "guest_status", lambda *_args: {"status": "stopped"})
    monkeypatch.setattr(pve_client, "guest_power_action", lambda *_args: "UPID:pve-1:task")
    wait_calls = []

    def timeout(upid, timeout=None):
        wait_calls.append((upid, timeout))
        return {"status": "running", "timed_out": True, "upid": upid}

    monkeypatch.setattr(pve_client, "wait_for_task", timeout)

    result = json.loads(tools.pve_guest_power({"vmid": 102, "action": "start", "confirm": True}))

    assert result["status"] == "unknown"
    assert result["target"] == {"vmid": 102, "name": "haos", "type": "qemu", "node": "pve-1"}
    assert result["reason"] == "task wait timed out"
    assert result["upid"] == "UPID:pve-1:task"
    assert wait_calls == [("UPID:pve-1:task", 300.0)]


@pytest.mark.parametrize("identity", [
    {"type": "unsupported", "node": "pve-1"},
    {"type": None, "node": "pve-1"},
    {"node": "pve-1"},
    {"type": "qemu", "node": None},
    {"type": "lxc"},
])
def test_power_rejects_incomplete_or_unsupported_guest_identity_before_write(monkeypatch, identity):
    import json
    from hermes_proxmox import tools

    guest = {"vmid": 102, "name": "haos", "status": "stopped", **identity}
    monkeypatch.setattr(pve_client, "cluster_guests", lambda: [guest])
    calls = []
    monkeypatch.setattr(pve_client, "guest_power_action", lambda *args: calls.append(args))

    result = json.loads(tools.pve_guest_power({"vmid": 102, "action": "start", "confirm": True}))
    assert result["status"] == "failed"
    assert calls == []


def test_invalid_node_is_rejected_before_power_action_submission(monkeypatch):
    import json
    from hermes_proxmox import tools

    monkeypatch.setattr(pve_client, "cluster_guests", lambda: [
        {"vmid": 102, "name": "haos", "type": "qemu", "node": "pve/../../access", "status": "stopped"}
    ])
    request_calls = []
    monkeypatch.setattr(pve_client, "request", lambda *args, **kwargs: request_calls.append(
        (args, kwargs)
    ))
    action_calls = []
    monkeypatch.setattr(pve_client, "guest_power_action", lambda *args: action_calls.append(args))

    result = json.loads(tools.pve_guest_power({"vmid": 102, "action": "start", "confirm": True}))

    assert result["status"] == "failed"
    assert "invalid Proxmox node name" in result["reason"]
    assert request_calls == []
    assert action_calls == []


def test_already_at_target_is_success_without_action_call(monkeypatch):
    import json
    from hermes_proxmox import tools

    monkeypatch.setattr(pve_client, "cluster_guests", lambda: [
        {"vmid": 200, "name": "container", "type": "lxc", "node": "pve-1", "status": "stopped"}
    ])
    status_calls = []
    monkeypatch.setattr(pve_client, "guest_status", lambda vmid, node=None: status_calls.append(
        (vmid, node)
    ) or {"status": "stopped"})
    calls = []
    monkeypatch.setattr(pve_client, "guest_power_action", lambda *a: calls.append(a))
    result = json.loads(tools.pve_guest_power({"vmid": 200, "action": "stop", "confirm": True}))

    assert result["status"] == "success"
    assert result["reason"] == "already stopped"
    assert result["target"] == {"vmid": 200, "name": "container", "type": "lxc", "node": "pve-1"}
    assert status_calls == [(200, "pve-1")]
    assert calls == []


def test_stale_running_inventory_does_not_skip_start(monkeypatch):
    import json
    from hermes_proxmox import tools

    monkeypatch.setattr(pve_client, "cluster_guests", lambda: [
        {"vmid": 102, "name": "haos", "type": "qemu", "node": "pve-1", "status": "running"}
    ])
    status_values = iter(({"status": "stopped"}, {"status": "running"}))
    status_calls = []
    monkeypatch.setattr(pve_client, "guest_status", lambda vmid, node=None: status_calls.append(
        (vmid, node)
    ) or next(status_values))
    action_calls = []
    monkeypatch.setattr(pve_client, "guest_power_action", lambda *args: action_calls.append(
        args
    ) or "UPID:pve-1:start")
    monkeypatch.setattr(pve_client, "wait_for_task", lambda upid, timeout=None: {
        "status": "stopped", "exitstatus": "OK"
    })

    result = json.loads(tools.pve_guest_power({"vmid": 102, "action": "start", "confirm": True}))

    assert result == {
        "status": "success", "action": "start",
        "target": {"vmid": 102, "name": "haos", "type": "qemu", "node": "pve-1"},
    }
    assert action_calls == [(102, "qemu", "start", "pve-1")]
    assert status_calls == [(102, "pve-1"), (102, "pve-1")]


def test_failed_shutdown_task_does_not_escalate_to_stop(monkeypatch):
    import json
    from hermes_proxmox import tools

    monkeypatch.setattr(pve_client, "cluster_guests", lambda: [
        {"vmid": 102, "name": "haos", "type": "qemu", "node": "pve-1", "status": "running"}
    ])
    monkeypatch.setattr(pve_client, "guest_status", lambda *_args: {"status": "running"})
    calls = []
    monkeypatch.setattr(pve_client, "guest_power_action", lambda vmid, kind, action, node:
                          calls.append(action) or "UPID:shutdown")
    monkeypatch.setattr(pve_client, "wait_for_task", lambda upid, timeout=None: {
        "status": "stopped", "exitstatus": "ERROR: guest did not stop"
    })

    result = json.loads(tools.pve_guest_power({"vmid": 102, "action": "shutdown", "confirm": True}))
    assert result["status"] == "failed"
    assert result["action"] == "shutdown"
    assert result["reason"] == "ERROR: guest did not stop"
    assert calls == ["shutdown"]


def test_inventory_failure_before_submission_is_failed(monkeypatch):
    import json
    from hermes_proxmox import tools

    def inventory_failure():
        raise pve_client.PveError("inventory unavailable")
    monkeypatch.setattr(pve_client, "cluster_guests", inventory_failure)
    calls = []
    monkeypatch.setattr(pve_client, "guest_power_action", lambda *args: calls.append(args))

    result = json.loads(tools.pve_guest_power({"vmid": 102, "action": "stop", "confirm": True}))
    assert result["status"] == "failed"
    assert result["reason"] == "inventory unavailable"
    assert calls == []


def test_known_api_rejection_is_failed_not_unknown(monkeypatch):
    import json
    from hermes_proxmox import tools

    monkeypatch.setattr(pve_client, "cluster_guests", lambda: [
        {"vmid": 102, "name": "haos", "type": "qemu", "node": "pve-1", "status": "running"}
    ])
    monkeypatch.setattr(pve_client, "guest_status", lambda *_args: {"status": "running"})
    def reject(*_args):
        raise pve_client.PveApiError("permission denied")
    monkeypatch.setattr(pve_client, "guest_power_action", reject)

    result = json.loads(tools.pve_guest_power({"vmid": 102, "action": "stop", "confirm": True}))
    assert result["status"] == "failed"
    assert result["reason"] == "permission denied"
    assert result["target"]["vmid"] == 102


def test_ambiguous_http_5xx_during_submission_is_unknown(monkeypatch):
    import json
    import urllib.error
    from hermes_proxmox import tools

    monkeypatch.setattr(pve_client, "cluster_guests", lambda: [
        {"vmid": 102, "name": "haos", "type": "qemu", "node": "pve-1", "status": "running"}
    ])
    monkeypatch.setattr(pve_client, "guest_status", lambda *_args: {"status": "running"})
    monkeypatch.setattr(pve_client, "resolve_node", lambda vmid, node=None: node or "pve-1")
    monkeypatch.setattr(pve_client, "load_config", lambda: pve_client.PveConfig(
        "pve", 8006, "token", True, 5
    ))

    class FailedOpener:
        def open(self, *_args, **_kwargs):
            raise urllib.error.HTTPError(
                "https://pve/api", 503, "service unavailable", {}, None
            )

    monkeypatch.setattr(pve_client, "_opener", lambda _cfg: FailedOpener())
    result = json.loads(tools.pve_guest_power({"vmid": 102, "action": "stop", "confirm": True}))
    assert result == {
        "status": "unknown", "action": "stop",
        "reason": "Proxmox POST /nodes/pve-1/qemu/102/status/stop failed: HTTP 503",
        "target": {"vmid": 102, "name": "haos", "type": "qemu", "node": "pve-1"},
    }


def test_ambiguous_transport_failure_is_unknown(monkeypatch):
    import json
    from hermes_proxmox import tools

    monkeypatch.setattr(pve_client, "cluster_guests", lambda: [
        {"vmid": 102, "name": "haos", "type": "qemu", "node": "pve-1", "status": "running"}
    ])
    monkeypatch.setattr(pve_client, "guest_status", lambda *_args: {"status": "running"})
    def disconnect(*_args):
        raise pve_client.PveError("connection lost after request")
    monkeypatch.setattr(pve_client, "guest_power_action", disconnect)

    result = json.loads(tools.pve_guest_power({"vmid": 102, "action": "stop", "confirm": True}))
    assert result["status"] == "unknown"
    assert result["target"]["vmid"] == 102
    assert result["reason"] == "connection lost after request"


def test_confirm_refusal_happens_before_inventory_or_action(monkeypatch):
    import json
    from hermes_proxmox import tools

    def forbidden():
        raise AssertionError("network-backed inventory must not be touched")
    monkeypatch.setattr(pve_client, "cluster_guests", forbidden)
    monkeypatch.setattr(pve_client, "guest_power_action", forbidden)

    result = json.loads(tools.pve_guest_power({"vmid": 102, "action": "start", "confirm": False}))
    assert result["status"] == "failed"
    assert "confirm=true" in result["reason"]


@pytest.mark.parametrize("confirm", [False, None, "true", 1])
def test_confirmation_requires_boolean_true_before_network(monkeypatch, confirm):
    import json
    from hermes_proxmox import tools

    def forbidden():
        raise AssertionError("network-backed inventory must not be touched")
    monkeypatch.setattr(pve_client, "cluster_guests", forbidden)
    result = json.loads(tools.pve_guest_power({"vmid": 102, "action": "start", "confirm": confirm}))
    assert result["status"] == "failed"
    assert "confirm=true" in result["reason"]


@pytest.mark.parametrize("vmid", [True, 102.0, 102.5, 0, -1, "102"])
def test_vmid_requires_exact_positive_integer_before_network(monkeypatch, vmid):
    import json
    from hermes_proxmox import tools

    def forbidden():
        raise AssertionError("network-backed inventory must not be touched")
    monkeypatch.setattr(pve_client, "cluster_guests", forbidden)
    result = json.loads(tools.pve_guest_power({"vmid": vmid, "action": "start", "confirm": True}))
    assert result["status"] == "failed"
    assert "vmid" in result["reason"].lower()


def test_final_state_mismatch_is_failed_after_successful_task(monkeypatch):
    import json
    from hermes_proxmox import tools

    monkeypatch.setattr(pve_client, "cluster_guests", lambda: [
        {"vmid": 102, "name": "haos", "type": "qemu", "node": "pve-1", "status": "stopped"}
    ])
    monkeypatch.setattr(pve_client, "guest_status", lambda *_args: {"status": "stopped"})
    monkeypatch.setattr(pve_client, "guest_power_action", lambda *_args: "UPID:start")
    monkeypatch.setattr(pve_client, "wait_for_task", lambda upid, timeout=None: {
        "status": "stopped", "exitstatus": "OK"
    })

    result = json.loads(tools.pve_guest_power({"vmid": 102, "action": "start", "confirm": True}))
    assert result == {
        "status": "failed", "action": "start",
        "target": {"vmid": 102, "name": "haos", "type": "qemu", "node": "pve-1"},
        "reason": "final state is stopped, expected running",
    }


def test_state_verification_transport_failure_is_unknown_with_upid(monkeypatch):
    import json
    from hermes_proxmox import tools

    monkeypatch.setattr(pve_client, "cluster_guests", lambda: [
        {"vmid": 102, "name": "haos", "type": "qemu", "node": "pve-1", "status": "stopped"}
    ])
    monkeypatch.setattr(pve_client, "guest_power_action", lambda *_args: "UPID:start")
    status_calls = []
    def status_failure(*_args):
        status_calls.append(True)
        if len(status_calls) == 1:
            return {"status": "stopped"}
        raise pve_client.PveError("inventory unavailable")
    monkeypatch.setattr(pve_client, "guest_status", status_failure)
    monkeypatch.setattr(pve_client, "wait_for_task", lambda upid, timeout=None: {
        "status": "stopped", "exitstatus": "OK"
    })

    result = json.loads(tools.pve_guest_power({"vmid": 102, "action": "start", "confirm": True}))
    assert result["status"] == "unknown"
    assert result["upid"] == "UPID:start"
    assert result["reason"] == "inventory unavailable"


def test_final_status_read_failure_is_unknown_with_upid(monkeypatch):
    import json
    from hermes_proxmox import tools

    monkeypatch.setattr(pve_client, "cluster_guests", lambda: [
        {"vmid": 102, "name": "haos", "type": "qemu", "node": "pve-1", "status": "stopped"}
    ])
    monkeypatch.setattr(pve_client, "guest_power_action", lambda *_args: "UPID:start")
    monkeypatch.setattr(pve_client, "wait_for_task", lambda *_args, **_kwargs: {
        "status": "stopped", "exitstatus": "OK"
    })
    status_calls = []
    def status_failure(*_args):
        status_calls.append(True)
        if len(status_calls) == 1:
            return {"status": "stopped"}
        raise pve_client.PveError("status unavailable")
    monkeypatch.setattr(pve_client, "guest_status", status_failure)

    result = json.loads(tools.pve_guest_power({"vmid": 102, "action": "start", "confirm": True}))
    assert result["status"] == "unknown"
    assert result["upid"] == "UPID:start"
    assert result["reason"] == "status unavailable"


def test_api_rejection_during_verification_is_unknown_after_submission(monkeypatch):
    import json
    from hermes_proxmox import tools

    calls = []
    def inventory():
        calls.append(True)
        if len(calls) == 1:
            return [{"vmid": 102, "name": "haos", "type": "qemu", "node": "pve-1", "status": "stopped"}]
        raise pve_client.PveApiError("verification permission denied")
    monkeypatch.setattr(pve_client, "cluster_guests", inventory)
    monkeypatch.setattr(pve_client, "guest_power_action", lambda *_args: "UPID:start")
    status_calls = []
    def status_failure(*_args):
        status_calls.append(True)
        if len(status_calls) == 1:
            return {"status": "stopped"}
        raise pve_client.PveApiError("verification permission denied")
    monkeypatch.setattr(pve_client, "guest_status", status_failure)
    monkeypatch.setattr(pve_client, "wait_for_task", lambda upid, timeout=None: {
        "status": "stopped", "exitstatus": "OK"
    })

    result = json.loads(tools.pve_guest_power({"vmid": 102, "action": "start", "confirm": True}))
    assert result["status"] == "unknown"
    assert result["upid"] == "UPID:start"
    assert result["reason"] == "verification permission denied"


def test_power_tool_is_registered_with_only_supported_actions():
    from hermes_proxmox import tools

    spec = next(item for item in tools.TOOLS if item["name"] == "pve_guest_power")
    assert spec["handler"] is tools.pve_guest_power
    assert spec["parameters"]["properties"]["action"]["enum"] == ["start", "shutdown", "stop"]
    assert "timeout" not in spec["parameters"]["properties"]
    assert spec["parameters"]["required"] == ["vmid", "action", "confirm"]
