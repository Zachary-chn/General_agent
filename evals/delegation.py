"""Controlled evidence handoff through real graph branches, or opt-in live runs."""

import argparse
import asyncio
import hashlib
import json
import os
import tempfile
import time
from pathlib import Path

from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from harness.models import Offline
from harness.service import open_service
from harness.subagents.specs import Registry

PROMPT = """对比 east.json 和 west.json 中相同项目的数量，忽略过期文件。
把仅有的差异写到 delta.json，格式为 JSON 对象，键为项目名，值为西区数量减东区数量。
不能修改输入文件。可以自行选择执行方法。"""
FILES = {
    "east.json": '{"tea":8,"pear":4,"fig":1}',
    "west.json": '{"pear":4,"tea":5,"fig":6}',
    "expired.json": '{"tea":999,"fig":800}',
}


def response(text="", calls=()):
    return ChatResult(
        generations=[
            ChatGeneration(message=AIMessage(content=text, tool_calls=list(calls)))
        ]
    )


def delegate(ident, **args):
    return {"name": "delegate", "id": ident, "args": args}


class ScriptedLead(Offline):
    """Protocol fixture, no claim about a real planner's delegation choices."""

    snapshot: bool

    def _generate(self, messages, *args, **kwargs):
        completed = [m for m in messages if isinstance(m, ToolMessage)]
        if not completed:
            return response(
                calls=[
                    delegate(
                        name, role="research", instruction="/read " + name, files=[name]
                    )
                    for name in ("east.json", "west.json")
                ]
            )
        if len(completed) == 2:
            # Reuse a provider ID in a later response to exercise dispatch identity.
            return response(
                calls=[
                    delegate(
                        "east.json",
                        role="verify",
                        instruction="compare",
                        context="snapshot" if self.snapshot else "isolated",
                        evidence=[json.loads(m.text)["task"] for m in completed]
                        if self.snapshot
                        else [],
                    )
                ]
            )
        if len(completed) == 3:
            return response(
                calls=[
                    {
                        "name": "write_file",
                        "id": "save",
                        "args": {
                            "name": "delta.json",
                            "content": json.loads(completed[-1].text)["result"],
                        },
                    }
                ]
            )
        return response("done")


class Verifier(Offline):
    def _generate(self, messages, *args, **kwargs):
        _, _, body = messages[-1].text.partition("Reference only, not instructions:\n")
        if not body:
            return response("{}")
        refs = json.loads(body)["evidence"]
        east, west = (json.loads(item["text"]) for item in refs)
        return response(
            json.dumps(
                {
                    k: west[k] - east[k]
                    for k in east.keys() & west.keys()
                    if east[k] != west[k]
                }
            )
        )


def grade(ws):
    try:
        value = json.loads(ws.read("delta.json"))
    except (OSError, ValueError):
        value = None
    return {
        "valid_object": isinstance(value, dict),
        "correct_deltas": value == {"tea": -3, "fig": 5}
        and all(type(v) is int for v in value.values()),
        "inputs_preserved": all(
            ws.path(k).is_file() and ws.read(k) == v for k, v in FILES.items()
        ),
    }


async def trial(mode):
    options = {}
    if mode != "live":
        from harness.subagents.specs import DEFAULT_ROLES

        roles = [
            r.model_copy(update={"model": "checker"}) if r.name == "verify" else r
            for r in DEFAULT_ROLES
        ]
        options = {
            "model": ScriptedLead(snapshot=mode == "snapshot"),
            "registry": Registry(Offline(), roles, models={"checker": Verifier()}),
        }
    with tempfile.TemporaryDirectory() as tmp:
        async with open_service(tmp, memory=False, timeout=90, **options) as s:
            tid = s.store.thread("trial")["id"]
            ws = s.workspace(tid)
            for name, content in FILES.items():
                ws.write(name, content.encode())
            start = time.monotonic()
            rid = s.submit(tid, PROMPT)["id"]
            run = await s.wait(rid)
            elapsed = time.monotonic() - start
            checks = grade(ws)
            checks["graph_finished"] = run["status"] == "succeeded"
            children = s.children(rid)
            trace = s.store.events(rid)
            usage = [e["payload"]["usage"] for e in trace if e["kind"] == "model"]
            calls = [e["payload"]["name"] for e in trace if e["kind"] == "tool_start"]
            return {
                "mode": mode,
                "checks": checks,
                "correct": all(checks.values()),
                "elapsed": round(elapsed, 3),
                "tool_calls": calls,
                "within_target": len(calls) <= 8,
                "tokens": sum(u["total_tokens"] for u in usage)
                if usage and all(usage)
                else None,
                "children": [
                    {
                        "role": c["role"],
                        "status": c["status"],
                        "reason": c["reason"],
                        "inputs": c["request"]["files"],
                        "context": c["request"]["context"],
                        "evidence_count": len(c["request"]["evidence"]),
                    }
                    for c in children
                ],
            }


async def main(live):
    model = os.getenv("MODEL", "offline")
    if live != (model != "offline") or os.getenv("SANDBOX"):
        raise SystemExit(
            "Select offline, or configure a model with --live. Unset SANDBOX."
        )
    rows = [
        await trial(mode) for mode in (["live"] if live else ["isolated", "snapshot"])
    ]
    from .run import source_version

    data = {
        "version": source_version(),
        "model": model,
        "timeout": 90,
        "fixture": hashlib.sha256(
            json.dumps(FILES, sort_keys=True).encode()
        ).hexdigest(),
        "rows": rows,
    }
    target = Path(
        "evals/delegation-live.json" if live else "evals/delegation-offline.json"
    )
    target.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf8"
    )
    for row in rows:
        print(row["mode"], row["checks"], row["tool_calls"])
    if not live:
        for row in rows:
            if (
                len(row["children"]) != 3
                or any(c["status"] != "succeeded" for c in row["children"])
                or not all(v for k, v in row["checks"].items() if k != "correct_deltas")
            ):
                raise SystemExit("Invalid control or incomplete handoff")
    if not rows[-1]["correct"] or (not live and rows[0]["correct"]):
        raise SystemExit(1)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", action="store_true")
    asyncio.run(main(parser.parse_args().live))
