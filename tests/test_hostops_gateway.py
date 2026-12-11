from fastapi.testclient import TestClient
import pytest

from app.main import app
from app import agent_pool, hostops, auth


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(agent_pool, "scope_available", lambda scope: scope == "controller")
    monkeypatch.setenv("HOSTOPS_ENABLED", "true")
    monkeypatch.setenv("HOSTOPS_HOST_ID", "macmini-01")
    monkeypatch.setenv("HOSTOPS_AGENT_TOKEN", "a" * 40)
    monkeypatch.setattr(hostops, "_latest", None)
    monkeypatch.delenv("HOSTOPS_STATE_DIR",raising=False)
    return TestClient(app)


def payload():
    return {"host_id": "macmini-01", "system": "Darwin", "architecture": "arm64",
            "disk": None, "services": [], "capabilities": ["host.health"]}


def test_agent_authentication_and_identity(client):
    url = "/api/hostops/v1/agent/heartbeat"
    assert client.post(url, json=payload()).status_code == 401
    headers = {"Authorization": "Bearer " + "a" * 40}
    assert client.post(url, json={**payload(), "host_id": "other"}, headers=headers).status_code == 403
    assert client.post(url, json={**payload(), "capabilities": ["shell"]}, headers=headers).status_code == 422
    assert client.post(url, json=payload(), headers=headers).status_code == 200


def test_admin_view_and_staleness(client, monkeypatch):
    monkeypatch.setattr(auth, "authorize_session", lambda *args: "admin")
    url = "/api/hostops/v1/hosts"
    assert client.get(url).json()["hosts"][0]["state"] == "never_seen"
    monkeypatch.setattr(hostops, "_clock", lambda: 1000)
    assert client.post("/api/hostops/v1/agent/heartbeat", json=payload(),
                       headers={"Authorization": "Bearer " + "a" * 40}).status_code == 200
    assert client.get(url).json()["hosts"][0]["state"] == "online"
    monkeypatch.setattr(hostops, "_clock", lambda: 1091)
    assert client.get(url).json()["hosts"][0]["state"] == "stale"


def test_foundation_diagnostics_restore_overview_without_controller(client, monkeypatch):
    monkeypatch.setattr(agent_pool, "scope_available", lambda scope: False)
    monkeypatch.setattr(agent_pool.host_service_console.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(agent_pool.host_service_console.os, "getuid", lambda: 501)
    prefix = "/api/hostops/v1"
    monkeypatch.setenv("APP_BASE_PREVIEW", "1")
    assert client.get(prefix + "/hosts").status_code == 401
    monkeypatch.setattr(auth, "authorize_session", lambda *args: "admin")
    capabilities = client.get(prefix + "/agent-pool/capabilities").json()
    assert {key: capabilities[key] for key in ("host_management", "application_agent", "host_diagnostics")} == {
        "host_management": False, "application_agent": False, "host_diagnostics": False,
    }
    assert capabilities["available"] is False and capabilities["snapshot_state"] == "initializing"
    assert client.post(prefix + "/agent/heartbeat", json=payload(),
                       headers={"Authorization": "Bearer " + "a" * 40}).status_code == 200
    snapshot = client.get(prefix + "/hosts")
    assert snapshot.status_code == 200 and snapshot.json()["hosts"][0]["state"] == "online"
    assert snapshot.headers["cache-control"] == "no-store"
    assert client.get(prefix + "/local-services").status_code == 403
    assert client.post(prefix + "/local-services/macci/action", json={"action": "run"}).status_code == 403
    assert client.get(prefix + "/agent-pool").status_code == 503
    monkeypatch.delenv("APP_BASE_PREVIEW")
    assert client.get(prefix + "/hosts").status_code == 403
    assert not client.get(prefix + "/agent-pool/capabilities").json()["host_diagnostics"]


def test_disabled_gateway(client, monkeypatch):
    monkeypatch.delenv("HOSTOPS_ENABLED")
    assert client.post("/api/hostops/v1/agent/heartbeat", json=payload()).status_code == 503


def test_policy_and_module_evidence(client,monkeypatch):
    monkeypatch.setattr(auth,"authorize_session",lambda *args:"admin")
    monkeypatch.setenv("HOSTOPS_EXPECTED_RUNTIME_DIGEST","c"*64)
    monkeypatch.setenv("HOSTOPS_DISPATCH_ENABLED","true")
    monkeypatch.setenv("HOSTOPS_JOB_SIGNING_KEY","b"*64)
    monkeypatch.setattr(hostops,"_clock",lambda:1000)
    prefix="/api/hostops/v1"
    assert client.get(prefix+"/modules").json()["modules"][0]["state"]=="unknown"
    headers={"Authorization":"Bearer "+"a"*40}
    body={**payload(),"runtime_digest":"c"*64,"dispatch_active":True}
    assert client.post(prefix+"/agent/heartbeat",json=body,headers=headers).status_code==200
    assert client.get(prefix+"/modules").json()["modules"][0]["state"]=="matching"
    policy=client.get(prefix+"/policy").json()
    assert policy["agent_dispatch_active"] and policy["dispatch_configured"]
    assert not policy["service_mutation_allowed"] and not policy["remote_upgrade_allowed"]
    monkeypatch.setattr(hostops,"_clock",lambda:1091)
    assert client.get(prefix+"/modules").json()["modules"][0]["state"]=="unknown"
    assert not client.get(prefix+"/policy").json()["agent_dispatch_active"]


def test_mcp_readonly_audience_and_protocol(client,monkeypatch,tmp_path):
    import json
    tmp_path.chmod(0o700)
    monkeypatch.setenv("HOSTOPS_STATE_DIR",str(tmp_path))
    monkeypatch.setenv("HOSTOPS_MCP_ENABLED","true")
    monkeypatch.setenv("HOSTOPS_MCP_READ_TOKEN","m"*48)
    url="/api/hostops/v1/mcp"
    headers={"Authorization":"Bearer "+"m"*48}
    def rpc(method,params=None,**kwargs):
        return client.post(url,json={"jsonrpc":"2.0","id":1,"method":method,"params":params or {}},**kwargs)
    assert rpc("tools/list").status_code==401
    assert rpc("tools/list",headers={"Authorization":"Bearer "+"a"*40}).status_code==401
    assert rpc("tools/list",headers={**headers,"Origin":"https://other.example"}).status_code==403
    assert rpc("initialize",{"protocolVersion":"2025-06-18"},headers=headers).json()["result"]["protocolVersion"]=="2025-06-18"
    names={t["name"] for t in rpc("tools/list",headers=headers).json()["result"]["tools"]}
    assert names=={"hostops_get_health","hostops_list_services","hostops_get_module_versions"}
    assert rpc("tools/call",{"name":"hostops_submit_task"},headers=headers).json()["error"]["code"]==-32602
    assert rpc("tools/call",{"name":"hostops_get_health","arguments":{"command":"anything"}},headers=headers).json()["error"]["code"]==-32602
    data=rpc("tools/call",{"name":"hostops_get_health"},headers=headers).json()["result"]
    assert json.loads(data["content"][0]["text"])["state"]=="never_seen"
    assert client.post("/api/hostops/v1/agent/heartbeat",json=payload(),headers=headers).status_code==401
    assert client.get("/api/hostops/v1/tasks",headers=headers).status_code==401
    monkeypatch.setenv("HOSTOPS_MCP_READ_TOKEN","a"*40)
    assert rpc("tools/list",headers=headers).status_code==503


def test_persistent_snapshot_restart_and_clock_rollback(client,monkeypatch,tmp_path):
    tmp_path.chmod(0o700)
    monkeypatch.setenv("HOSTOPS_STATE_DIR",str(tmp_path))
    monkeypatch.setattr(auth,"authorize_session",lambda *args:"admin")
    monkeypatch.setattr(hostops,"_wall_clock",lambda:1000)
    prefix="/api/hostops/v1"
    assert client.post(prefix+"/agent/heartbeat",json=payload(),headers={"Authorization":"Bearer "+"a"*40}).status_code==200
    monkeypatch.setattr(hostops,"_latest",None)
    assert client.get(prefix+"/hosts").json()["hosts"][0]["state"]=="online"
    monkeypatch.setattr(hostops,"_wall_clock",lambda:1091)
    assert client.get(prefix+"/hosts").json()["hosts"][0]["state"]=="stale"
    monkeypatch.setattr(hostops,"_wall_clock",lambda:999)
    assert client.get(prefix+"/hosts").json()["hosts"][0]["state"]=="stale"


def test_mcp_audit_fail_closed_and_admin_visibility(client,monkeypatch,tmp_path):
    import json
    monkeypatch.setenv("HOSTOPS_MCP_ENABLED","true")
    monkeypatch.setenv("HOSTOPS_MCP_READ_TOKEN","m"*48)
    prefix="/api/hostops/v1"
    args={"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"hostops_get_health"}}
    headers={"Authorization":"Bearer "+"m"*48}
    assert client.post(prefix+"/mcp",json=args,headers=headers).status_code==503
    tmp_path.chmod(0o700)
    monkeypatch.setenv("HOSTOPS_STATE_DIR",str(tmp_path))
    result=client.post(prefix+"/mcp",json=args,headers=headers).json()["result"]
    audit_id=json.loads(result["content"][0]["text"])["audit_event_id"]
    assert client.get(prefix+"/integration-audit",headers=headers).status_code==401
    monkeypatch.setattr(auth,"authorize_session",lambda *args:"admin")
    event=client.get(prefix+"/integration-audit").json()["events"][0]
    assert event["seq"]==audit_id and event["actor"]=="mcp:readonly"
    assert event["operation"]=="hostops_get_health"
    assert "token" not in event
    assert client.get(prefix+"/integration-audit?after="+str(audit_id)).json()["events"]==[]


def test_resources_requires_session_and_returns_cache(client, monkeypatch):
    calls = []

    def current():
        calls.append("sampled")
        return {"schema": 1, "source": "darwin-host", "observed_at": "2026-12-07T00:00:00Z",
                "blocked": None, "local_ip": "192.168.0.141", "public_ip": "8.8.4.4"}

    monkeypatch.setattr(hostops.host_resources.sampler, "current", current)
    denied = client.get("/api/hostops/v1/resources")
    assert denied.status_code == 401
    assert calls == []
    monkeypatch.setattr(auth, "authorize_session", lambda *args: "admin")
    body = client.get("/api/hostops/v1/resources")
    assert body.status_code == 200
    assert body.headers["cache-control"] == "no-store"
    assert body.json()["source"] == "darwin-host"
    assert body.json()["local_ip"] == "192.168.0.141"
    assert body.json()["public_ip"] == "8.8.4.4"
    assert calls == ["sampled"]
