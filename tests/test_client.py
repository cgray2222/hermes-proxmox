"""Hardening tests: redirects are refused and path segments cannot be walked.

Both were review findings on the catalog PR — the Authorization header must not follow a
30x, and a model-supplied snapshot name must not reach the DELETE path unvalidated.
"""

import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from hermes_proxmox import pve_client

CFG = pve_client.PveConfig(host="127.0.0.1", port=1, token="t", verify_tls=True, timeout=5)


# ── redirects ────────────────────────────────────────────────────────────────

def test_opener_carries_the_no_redirect_handler():
    opener = pve_client._opener(CFG)
    assert any(isinstance(handler, pve_client._RefuseRedirects) for handler in opener.handlers)


def test_redirect_request_refuses_cross_host():
    handler = pve_client._RefuseRedirects()
    req = urllib.request.Request(
        "https://192.168.6.12:8006/api2/json/nodes",
        headers={"Authorization": "PVEAPIToken=hermes@pve!t=secret"},
    )
    with pytest.raises(pve_client.PveError) as exc:
        handler.redirect_request(req, None, 302, "Found", {}, "https://evil.example/api2/json/nodes")
    assert "redirect" in str(exc.value).lower()


def test_redirect_is_not_followed_end_to_end():
    """A real 30x is refused and the redirect target is never contacted."""
    hits = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 (http.server API)
            hits.append(self.path)
            if self.path.startswith("/api2/json/nodes"):
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{self.server.server_address[1]}/stolen")
                self.end_headers()
            else:
                body = b"{}"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        def log_message(self, *args):  # keep pytest output clean
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api2/json/nodes",
            headers={"Authorization": "PVEAPIToken=hermes@pve!t=secret"},
        )
        with pytest.raises(pve_client.PveError):
            pve_client._opener(CFG).open(req, timeout=5)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    assert hits == ["/api2/json/nodes"]  # the redirect target was never requested


# ── path segments ────────────────────────────────────────────────────────────

@pytest.mark.parametrize(
    "bad",
    [
        "../../access/ticket",
        "pre/../upgrade",
        "..",
        "",
        "9starts-with-digit",
        "has space",
        "x" * 41,
    ],
)
def test_snapshot_name_must_match_proxmox_shape(bad):
    with pytest.raises(pve_client.PveError):
        pve_client.snapshot_segment(bad)


def test_snapshot_name_valid_and_quoted():
    assert pve_client.snapshot_segment("pre-upgrade") == "pre-upgrade"
    assert pve_client.snapshot_segment("snap_01") == "snap_01"


def test_delete_snapshot_quotes_the_name(monkeypatch):
    seen = {}
    monkeypatch.setattr(pve_client, "resolve_node", lambda vmid, node=None: "pve")
    monkeypatch.setattr(pve_client, "guest_kind", lambda vmid: "qemu")
    monkeypatch.setattr(
        pve_client,
        "request",
        lambda method, path, **kw: seen.update(method=method, path=path) or "UPID:pve:1:1:1:qmsnapshot:102:root@pam:",
    )
    pve_client.delete_snapshot(102, "pre-upgrade")
    assert seen["method"] == "DELETE"
    assert seen["path"] == "/nodes/pve/qemu/102/snapshot/pre-upgrade"


def test_delete_snapshot_rejects_traversal_before_request(monkeypatch):
    called = []
    monkeypatch.setattr(pve_client, "resolve_node", lambda vmid, node=None: "pve")
    monkeypatch.setattr(pve_client, "guest_kind", lambda vmid: "qemu")
    monkeypatch.setattr(pve_client, "request", lambda *a, **kw: called.append(a))
    with pytest.raises(pve_client.PveError):
        pve_client.delete_snapshot(102, "../../access/ticket")
    assert called == []


@pytest.mark.parametrize("bad", ["x/../../access", "", "a b", "node;rm -rf /"])
def test_node_segment_rejects_path_walk(bad):
    with pytest.raises(pve_client.PveError):
        pve_client.node_segment(bad)


def test_node_segment_accepts_a_hostname():
    assert pve_client.node_segment("pve") == "pve"
    assert pve_client.node_segment("pve-02.lab") == "pve-02.lab"
