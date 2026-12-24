"""Exercise Next's same-origin routes on a local offline instance."""

import json

import httpx

with httpx.Client(
    base_url="http://127.0.0.1:3000", timeout=25, trust_env=False
) as client:
    assert "任务工作台" in client.get("/").raise_for_status().text
    assert client.get("/api/metrics").json()["model"] == "offline"
    tid = (
        client.post("/api/threads", json={"title": "并行任务示例"})
        .raise_for_status()
        .json()["id"]
    )
    base = f"/api/threads/{tid}"
    for command in [
        "/write notes.txt Hello Relay",
        "/parallel /list | /read notes.txt",
    ]:
        run = (
            client.post(base + "/runs", json={"prompt": command})
            .raise_for_status()
            .json()
        )
        stream = client.get("/api/runs/" + run["id"] + "/events").raise_for_status()
        trace = [
            json.loads(line[6:])
            for line in stream.text.splitlines()
            if line.startswith('data: {"seq"')
        ]
        assert trace[-1]["payload"]["status"] == "succeeded", trace
    assert (
        len(
            [
                e
                for e in trace
                if e["kind"] == "child" and e["payload"]["status"] == "succeeded"
            ]
        )
        == 2
    )
    assert "Hello Relay" in client.get(base + "/runs").json()[-1]["result"]
    assert client.get(base + "/files/notes.txt").text == "Hello Relay"
    print("Next → API → SSE → child tasks → history → file OK")
