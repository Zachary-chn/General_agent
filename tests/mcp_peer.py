"""Controlled stdio peer for dispatch, pagination and connection-loss tests."""

import json
import os
import sys
from pathlib import Path

root = Path(sys.argv[1])
count = 0


def record(name):
    with (root / name).open("a", encoding="ascii") as log:
        log.write(f"{os.getpid()}\n")


def tool(name):
    schema = {"type": "object", "properties": {}, "additionalProperties": False}
    if name == "lookup":
        kind = "string" if (root / "changed").exists() else "integer"
        schema["properties"]["n"] = {"type": kind}
        schema["required"] = ["n"]
    return {"name": name, "inputSchema": schema, "description": name}


def serve(method, params):
    global count
    if method == "initialize":
        return {
            "protocolVersion": params["protocolVersion"],
            "serverInfo": {"name": "fixture", "version": "1"},
            "capabilities": {"tools": {}, "resources": {}},
        }
    if method == "tools/list":
        if not params.get("cursor"):
            return {"tools": [tool("fail"), tool("commit")], "nextCursor": "page2"}
        return {"tools": [tool("lookup"), tool("large"), tool("resource")]}

    if method == "resources/read":
        record("resources")
        return {"contents": [{"uri": params["uri"], "text": "permitted"}]}

    assert method == "tools/call"
    name = params["name"]
    record(name)
    if name == "commit":
        sys.exit(0)  # Remote write applied, no reply.
    if name == "fail":
        return {"content": [{"type": "text", "text": "declined"}], "isError": True}
    if name == "large":
        return {"content": [], "structuredContent": {"data": "q" * 9000}}
    if (root / "disconnect").exists():
        (root / "disconnect").unlink()
        if (root / "drift").exists():
            (root / "changed").touch()
        sys.exit(0)
    count += 1
    value = {"count": count, "n": params["arguments"]["n"]}
    return {
        "structuredContent": value,
        "content": [
            {"type": "text", "text": json.dumps(value)},
            {
                "type": "resource_link",
                "name": "note",
                "uri": "file:///note",
                "mimeType": "text/plain",
                "description": "omit this metadata",
            },
        ],
    }


for line in sys.stdin:
    message = json.loads(line)
    if "id" not in message:
        continue
    result = serve(message["method"], message.get("params") or {})
    print(
        json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result}),
        flush=True,
    )
record("closed")
