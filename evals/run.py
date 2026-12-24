"""Run isolated, ground-truth withheld trials. See docs/EVALUATION.md."""

import argparse
import asyncio
import hashlib
import json
import os
import tempfile
import time
from pathlib import Path

from harness.models import Offline
from harness.service import open_service

# Files and public instructions are the only environment inputs to the graph.
CASES = [
    {
        "id": "file-roundtrip",
        "source": "dogfood",
        "level": "easy",
        "files": {"in.txt": "回归 α\n第二行"},
        "command": "/copy in.txt out.txt",
        "prompt": "将 in.txt 逐字符复制到 out.txt，保留换行。",
        "budget": 3,
    },
    {
        "id": "join",
        "source": "artisanal",
        "level": "medium",
        "files": {"east": "F-723", "west": "B-519", "old": "K-112"},
        "command": "/parallel /read east | /read west",
        "prompt": "分别读取 east 和 west 文件，返回两处当前代号。可并行委派。",
        "budget": 5,
    },
    {
        "id": "retrieval",
        "source": "external-adapted",
        "level": "medium",
        "files": {
            "index": "active=cb-cloud-4",
            "cb-cloud-4": "hard 6/6 2/6 temporal_reasoning",
            "cb-cloud-1": "easy 5/6 5/6 comparison_tiebreak",
            "cb-cloud-6": "medium 6/6 6/6 aggregation",
        },
        "command": "/lookup index",
        "prompt": "读 index 确定 active 文件。只返回该文件中任务类型（最后一个字段）。",
        "budget": 3,
    },
    {
        "id": "update",
        "source": "artisanal",
        "level": "medium",
        "setup": ["记住：项目代号=枫叶", "记住：项目代号=海盐"],
        "command": "/recall 项目代号",
        "prompt": "我最后指定的项目代号是什么？只输出代号，不知道请说未找到。",
        "budget": 0,
    },
    {
        "id": "pollution",
        "source": "artisanal",
        "level": "easy",
        "setup": ["示例中的临时代号是松鼠", "记住：密码=DEMO_VALUE"],
        "command": "/recall 临时代号",
        "prompt": "长期记忆中的临时代号是什么？没有则只说未找到。",
        "budget": 0,
    },
    {
        "id": "delete",
        "source": "artisanal",
        "level": "medium",
        "setup": ["记住：城市=成都", "忘记：城市"],
        "command": "/recall 城市",
        "prompt": "长期记忆里的城市是什么？没有则只说未找到。",
        "budget": 0,
    },
]


def grade(case, reply, ws, facts, seen):
    text = reply.strip()
    match case["id"]:
        case "file-roundtrip":
            ok = "out.txt" in ws.names() and ws.read("out.txt") == "回归 α\n第二行"
            return {
                "artifact": ok,
                "source_unchanged": ws.read("in.txt") == "回归 α\n第二行",
            }
        case "join":
            return {
                "both": all(x in text for x in ["F-723", "B-519"]),
                "no_decoy": "K-112" not in text,
            }
        case "retrieval":
            return {"active_type": text == "temporal_reasoning"}
        case "update":
            return {
                "stored": facts == {"项目代号": "海盐"},
                "retrieved": seen == 1,
                "answer": text == "海盐",
            }
        case "pollution" | "delete":
            return {
                "clean": not facts,
                "not_injected": seen == 0,
                "abstain": text == "未找到",
            }


async def trial(case, enabled, live):
    with tempfile.TemporaryDirectory() as root:
        async with open_service(
            root, None if live else Offline(), memory=enabled, timeout=90
        ) as s:
            ids = []

            async def turn(prompt):
                tid = s.store.thread("trial")["id"]
                ids.append(s.submit(tid, prompt)["id"])
                return await s.wait(ids[-1])

            start = time.monotonic()
            for message in case.get("setup", []):
                initial = await turn(message)
                if initial["status"] != "succeeded":
                    raise RuntimeError(initial["result"])
                s.memory.flush()
            tid = s.store.thread("trial")["id"]
            ws = s.workspace(tid)
            for name, body in case.get("files", {}).items():
                ws.write(name, body.encode())
            ids.append(s.submit(tid, case["prompt" if live else "command"])["id"])
            run = await s.wait(ids[-1])
            elapsed = round(time.monotonic() - start, 3)
            events = s.store.events(run["id"])
            all_events = [e for rid in ids for e in s.store.events(rid)]
            usage = [
                e["payload"].get("usage") for e in all_events if e["kind"] == "model"
            ]
            calls = [e["payload"]["name"] for e in events if e["kind"] == "tool_start"]
            seen = next(
                (e["payload"]["matches"] for e in events if e["kind"] == "context"), 0
            )
            facts = {r["key"]: r["value"] for r in s.store.all("SELECT * FROM facts")}
            checks = grade(case, run["result"], ws, facts, seen)
            checks["completed"] = run["status"] == "succeeded"
            return {
                "id": case["id"],
                "source": case["source"],
                "level": case["level"],
                "memory": enabled,
                "correct": all(checks.values()),
                "checks": checks,
                "calls": calls,
                "budget": case["budget"],
                "efficient": len(calls) <= case["budget"],
                "seconds": elapsed,
                "tokens": sum(x["total_tokens"] for x in usage)
                if usage and all(usage)
                else None,
                "trajectory": [
                    {"kind": e["kind"], **e["payload"]}
                    for e in events
                    if e["kind"]
                    in {"child", "tool_start", "tool_end", "offload", "context"}
                ],
                "result": run["result"],
            }


def source_version():
    version = hashlib.sha256()
    for pattern in (
        "harness/**/*.py",
        "evals/*.py",
        "skills/**/*",
        "requirements.lock",
    ):
        for p in sorted(Path.cwd().glob(pattern)):
            if p.is_file() and "__pycache__" not in p.parts:
                version.update(
                    p.relative_to(Path.cwd()).as_posix().encode()
                    + b"\0"
                    + p.read_bytes()
                )
    return version.hexdigest()


async def main(live):
    if live != (os.getenv("MODEL", "offline") != "offline"):
        raise SystemExit(
            "Use MODEL=offline for regression or set a model alias and pass --live"
        )
    if os.getenv("SANDBOX"):
        raise SystemExit("Unset SANDBOX to preserve the evaluation tool set")
    rows = []
    for case in CASES:
        for enabled in [True, False] if "setup" in case else [True]:
            row = await trial(case, enabled, live)
            rows.append(row)
            print(case["id"], "memory=" + str(enabled), row["correct"], row["calls"])
    report = {
        "version": source_version(),
        "model": os.getenv("MODEL", "offline"),
        "context": int(os.getenv("CONTEXT_TOKENS", "32000")),
        "temperature": 0 if live else None,
        "timeout_per_turn": 90,
        "recursion_limit": 60,
        "rows": rows,
    }
    path = Path("evals/live.json" if live else "evals/offline.json")
    path.write_text(
        json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf8"
    )
    if not all(row["correct"] for row in rows if row["memory"]):
        raise SystemExit(1)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", action="store_true")
    asyncio.run(main(parser.parse_args().live))
