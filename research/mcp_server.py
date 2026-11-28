"""A dependency-free MCP server (stdio, JSON-RPC 2.0) over the evaluator and evidence ledger.

An agent can check a hypothesis document, evaluate it on synthetic point-in-time data,
and read or audit evidence ledgers, all through trusted code: no tool runs anything the
agent wrote. Evaluation on licensed data stays in code, behind a ``PITSource`` adapter.

    uv run python -m research.mcp_server            # ledgers under ./.research
    AQR_MCP_ROOT=/path/to/ledgers uv run python -m research.mcp_server

Ledger paths are resolved inside the root and may not escape it.

Example client entry (Claude Code ``.mcp.json``)::

    {"mcpServers": {"aqr": {"command": "uv", "args": ["run", "python", "-m", "research.mcp_server"]}}}
"""

from __future__ import annotations

import json
import os
import sys
from datetime import date
from pathlib import Path
from typing import Any, Callable, Mapping

SERVER = {"name": "autonomous-quant-researcher", "version": "0.2.0"}
PROTOCOL = "2025-06-18"
MAX_INSTRUMENTS = 50
MAX_SESSIONS = 5040


class ToolError(Exception):
    """Reported to the client as a tool result with isError set."""


def _root() -> Path:
    return Path(os.environ.get("AQR_MCP_ROOT", ".research")).resolve()


def _ledger(path: Any) -> Path:
    if not isinstance(path, str) or not path:
        raise ToolError("ledger must be a path relative to the server root")
    root = _root()
    target = (root / path).resolve()
    if target != root and root not in target.parents:
        raise ToolError("ledger path escapes the server root")
    if not target.is_file():
        raise ToolError(f"no ledger at {path}")
    return target


def _validate(args: Mapping[str, Any]) -> dict[str, Any]:
    document = args.get("document")
    version = document.get("schema_version") if isinstance(document, Mapping) else None
    try:
        if version == 4:
            from research.v4 import canonical, family, hypothesis_hash

            return {"valid": True, "schema_version": 4, "hash": hypothesis_hash(document),
                    "family": family(document), "canonical": json.loads(canonical(document))}
        if version == 3:
            from research.v3.hypothesis import canonical_hypothesis, describe_hypothesis

            return {"valid": True, "schema_version": 3,
                    "hash": describe_hypothesis(document).semantic_hash,
                    "family": describe_hypothesis(document).family,
                    "canonical": json.loads(canonical_hypothesis(document))}
    except ValueError as exc:
        return {"valid": False, "error": str(exc)}
    return {"valid": False, "error": "schema_version must be 3 or 4"}


def _evaluate(args: Mapping[str, Any]) -> dict[str, Any]:
    from research.v4 import PITPanel, SyntheticSource, evaluate

    try:
        instruments, sessions = int(args.get("instruments", 6)), int(args.get("sessions", 756))
        if not (2 <= instruments <= MAX_INSTRUMENTS and 50 <= sessions <= MAX_SESSIONS):
            raise ToolError(f"instruments must be 2..{MAX_INSTRUMENTS}, sessions 50..{MAX_SESSIONS}")
        source = SyntheticSource(seed=int(args.get("seed", 7)), instruments=instruments,
                                 sessions_count=sessions,
                                 drift_after_surprise=float(args.get("planted_drift", 0.0)))
        result = evaluate(args.get("document"), PITPanel.from_source(source),
                          cost_bps=float(args.get("cost_bps", 5.0)),
                          start=date.fromisoformat(args["start"]) if args.get("start") else None,
                          end=date.fromisoformat(args["end"]) if args.get("end") else None)
    except (ValueError, TypeError) as exc:
        raise ToolError(str(exc)) from exc
    out = result.to_dict()
    out["trades"] = out["trades"][: int(args.get("max_trades", 20))]
    out["source"] = source.name
    return out


def _audit(args: Mapping[str, Any]) -> dict[str, Any]:
    from research.evidence import EvidenceError, EvidenceStore, audit

    try:
        return {"status": "verified", **audit(EvidenceStore(_ledger(args.get("ledger")))).__dict__}
    except EvidenceError as exc:
        return {"status": "failed", "error": str(exc)}


def _lineage(args: Mapping[str, Any]) -> dict[str, Any]:
    from research.evidence import EvidenceError, EvidenceStore, lineage

    try:
        records = lineage(EvidenceStore(_ledger(args.get("ledger"))), str(args.get("id")))
    except EvidenceError as exc:
        raise ToolError(str(exc)) from exc
    return {"records": [{"id": r.id, "kind": r.kind, "inputs": list(r.inputs),
                         "knowable_at": r.knowable_at, "payload": r.payload} for r in records]}


def _read(args: Mapping[str, Any]) -> dict[str, Any]:
    from research.evidence import EvidenceError, EvidenceStore

    try:
        return {"ref": args.get("ref"),
                "value": EvidenceStore(_ledger(args.get("ledger"))).resolve(str(args.get("ref")))}
    except EvidenceError as exc:
        raise ToolError(str(exc)) from exc


_DOC = {"type": "object", "description": "A v3 or v4 hypothesis document (strict JSON)."}
_LEDGER = {"type": "string", "description": "Evidence ledger path, relative to the server root."}
TOOLS: dict[str, tuple[Callable[[Mapping[str, Any]], dict[str, Any]], dict[str, Any]]] = {
    "validate_hypothesis": (_validate, {
        "description": "Check a v3 or v4 hypothesis document; return its canonical form, hash and family, or why it is refused.",
        "inputSchema": {"type": "object", "properties": {"document": _DOC}, "required": ["document"]}}),
    "evaluate_synthetic": (_evaluate, {
        "description": "Evaluate a v4 hypothesis on the deterministic synthetic point-in-time source (next-session entry, costs, look-ahead check). planted_drift > 0 plants a post-surprise effect.",
        "inputSchema": {"type": "object", "properties": {
            "document": _DOC, "seed": {"type": "integer"}, "instruments": {"type": "integer"},
            "sessions": {"type": "integer"}, "planted_drift": {"type": "number"},
            "cost_bps": {"type": "number"}, "start": {"type": "string", "format": "date"},
            "end": {"type": "string", "format": "date"}, "max_trades": {"type": "integer"}},
            "required": ["document"]}}),
    "evidence_audit": (_audit, {
        "description": "Replay an evidence ledger's hash chain and recompute every computation.",
        "inputSchema": {"type": "object", "properties": {"ledger": _LEDGER}, "required": ["ledger"]}}),
    "evidence_lineage": (_lineage, {
        "description": "List an evidence record and every record it depends on.",
        "inputSchema": {"type": "object", "properties": {"ledger": _LEDGER, "id": {"type": "string"}},
                        "required": ["ledger", "id"]}}),
    "evidence_read": (_read, {
        "description": "Resolve a reference such as prev:e3.values.close in an evidence ledger.",
        "inputSchema": {"type": "object", "properties": {"ledger": _LEDGER, "ref": {"type": "string"}},
                        "required": ["ledger", "ref"]}}),
}


def handle(message: Mapping[str, Any]) -> dict[str, Any] | None:
    """One JSON-RPC message in, one response out (None for notifications)."""
    method, params, msg_id = message.get("method"), message.get("params") or {}, message.get("id")
    if msg_id is None:
        return None  # notifications (initialized, cancelled) need no answer

    def ok(result: Any) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": msg_id, "result": result}

    if method == "initialize":
        return ok({"protocolVersion": params.get("protocolVersion", PROTOCOL),
                   "capabilities": {"tools": {}}, "serverInfo": SERVER})
    if method == "ping":
        return ok({})
    if method == "tools/list":
        return ok({"tools": [{"name": name, **spec} for name, (_, spec) in TOOLS.items()]})
    if method == "tools/call":
        name = params.get("name")
        if name not in TOOLS:
            return {"jsonrpc": "2.0", "id": msg_id,
                    "error": {"code": -32602, "message": f"unknown tool {name!r}"}}
        try:
            result, is_error = TOOLS[name][0](params.get("arguments") or {}), False
        except ToolError as exc:
            result, is_error = {"error": str(exc)}, True
        text = json.dumps(result, sort_keys=True, default=str)
        return ok({"content": [{"type": "text", "text": text}], "isError": is_error})
    return {"jsonrpc": "2.0", "id": msg_id,
            "error": {"code": -32601, "message": f"method not found: {method}"}}


def main() -> int:
    for line in sys.stdin:
        if not line.strip():
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            response: dict[str, Any] | None = {
                "jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}
        else:
            response = handle(message) if isinstance(message, dict) else {
                "jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid request"}}
        if response is not None:
            sys.stdout.write(json.dumps(response) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
