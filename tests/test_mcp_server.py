"""The MCP server speaks JSON-RPC over stdio and keeps ledgers inside its root."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from research import mcp_server
from research.evidence import EvidenceStore
from tests.test_v4 import surprise_long

ROOT = Path(__file__).resolve().parents[1]


def call(name: str, **arguments) -> tuple[dict, bool]:
    response = mcp_server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                  "params": {"name": name, "arguments": arguments}})
    result = response["result"]
    return json.loads(result["content"][0]["text"]), result["isError"]


@pytest.fixture()
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("AQR_MCP_ROOT", str(tmp_path))
    store = EvidenceStore(tmp_path / "ledger.jsonl")
    store.source("s")
    store.observe("prev:e1", {"close": 101.5}, published_at="2024-01-02T21:00:00+00:00")
    return tmp_path


def test_handshake_and_tool_list() -> None:
    init = mcp_server.handle({"jsonrpc": "2.0", "id": 0, "method": "initialize",
                              "params": {"protocolVersion": "2025-06-18"}})
    assert init["result"]["capabilities"] == {"tools": {}}
    assert mcp_server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    tools = mcp_server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
    assert {t["name"] for t in tools} == set(mcp_server.TOOLS)
    assert all(t["inputSchema"]["type"] == "object" for t in tools)
    unknown = mcp_server.handle({"jsonrpc": "2.0", "id": 2, "method": "resources/list"})
    assert unknown["error"]["code"] == -32601


def test_validate_and_evaluate() -> None:
    ok, err = call("validate_hypothesis", document=surprise_long())
    assert ok["valid"] and ok["schema_version"] == 4 and not err
    bad, _ = call("validate_hypothesis", document=dict(surprise_long(), code="x"))
    assert not bad["valid"]
    result, err = call("evaluate_synthetic", document=surprise_long(), planted_drift=0.01, max_trades=2)
    assert not err and result["summary"]["mean_net_return"] > 0 and len(result["trades"]) == 2
    refused, err = call("evaluate_synthetic", document={"schema_version": 4})
    assert err and "error" in refused
    too_big, err = call("evaluate_synthetic", document=surprise_long(), sessions=10_000_000)
    assert err and "sessions" in too_big["error"]


def test_evidence_tools_stay_inside_the_root(root: Path) -> None:
    report, _ = call("evidence_audit", ledger="ledger.jsonl")
    assert report["status"] == "verified" and report["records"] == 2
    value, _ = call("evidence_read", ledger="ledger.jsonl", ref="prev:e2.values.close")
    assert value["value"] == 101.5
    lineage, _ = call("evidence_lineage", ledger="ledger.jsonl", id="e2")
    assert [r["id"] for r in lineage["records"]] == ["e1", "e2"]
    for path in ("../etc/passwd", "/etc/passwd", "missing.jsonl"):
        result, err = call("evidence_audit", ledger=path)
        assert err and "error" in result


def test_stdio_round_trip(root: Path) -> None:
    lines = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
         "params": {"name": "evidence_audit", "arguments": {"ledger": "ledger.jsonl"}}},
    ]
    proc = subprocess.run([sys.executable, "-m", "research.mcp_server"], cwd=ROOT,
                          input="\n".join(json.dumps(m) for m in lines) + "\nnot json\n",
                          capture_output=True, text=True, timeout=60,
                          env={"AQR_MCP_ROOT": str(root), "PATH": "", "PYTHONPATH": str(ROOT)})
    out = [json.loads(line) for line in proc.stdout.splitlines()]
    assert [m.get("id") for m in out] == [1, 2, None]
    assert json.loads(out[1]["result"]["content"][0]["text"])["status"] == "verified"
    assert out[2]["error"]["code"] == -32700
