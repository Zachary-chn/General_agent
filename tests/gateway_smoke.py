"""Run in the separate Proxy environment. Both upstreams are loopback fakes."""

import asyncio
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
seen = []


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        model = body["model"]
        has_tools = bool(body.get("tools"))
        receipt = body["messages"][-1].get("tool_call_id")
        status = self.server.outage if model.endswith("mini") and not receipt else 200
        seen.append((model, status, receipt))
        self.send_response(status)
        if status != 200:
            self.send_header("Retry-After", "1")
            data = {
                "error": {
                    "message": "test outage",
                    "type": "server_error" if status == 503 else "rate_limit_error",
                    "code": "unavailable" if status == 503 else "rate_limit_exceeded",
                }
            }
        else:
            message = {"role": "assistant", "content": "backup"}
            if has_tools and not receipt:
                message.update(
                    content=None,
                    tool_calls=[
                        {
                            "type": "function",
                            "id": "write-once",
                            "function": {
                                "name": "write_file",
                                "arguments": json.dumps(
                                    {"name": "sample", "content": "ok"}
                                ),
                            },
                        }
                    ],
                )
            data = {
                "id": "chatcmpl-test",
                "created": 1,
                "model": model,
                "object": "chat.completion",
                "choices": [
                    {
                        "index": 0,
                        "message": message,
                        "finish_reason": "tool_calls"
                        if "tool_calls" in message
                        else "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": 2,
                    "completion_tokens": 1,
                    "total_tokens": 3,
                },
            }
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(data).encode())


async def client(port):
    # Separate interpreter: the application and Proxy have independent locks.
    os.environ.pop("GATEWAY_CONFIG", None)
    os.environ.update(
        MODEL="lead",
        GATEWAY=f"http://127.0.0.1:{int(port)}/v1",
        GATEWAY_KEY="sk-local-gateway",
        NO_PROXY="127.0.0.1,localhost",
    )
    sys.path.insert(0, str(ROOT))
    from harness.service import open_service

    with tempfile.TemporaryDirectory() as root:
        async with open_service(root, memory=False) as service:
            tid = service.store.thread("proxy")["id"]
            rid = service.submit(tid, "prepare test file")["id"]
            run = await service.wait(rid)
            assert run["result"] == "backup", run["status"]
            assert service.workspace(tid).read("sample") == "ok"
            first, second = service.model_calls(rid)
            assert first["request_id"] != second["request_id"]
            assert first["correlated"] and second["correlated"]
            assert first["alias"] == second["alias"] == "lead"
            assert first["fallbacks"] in (None, 1)
            assert service.usage(rid)["tokens"] == 6
            print("Harness HTTP OK", first["fallbacks"], first["retries"])


async def proxy_smoke(config, server):
    import httpx
    import uvicorn
    import yaml

    python = Path(
        os.getenv("HARNESS_PYTHON")
        or ROOT / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    ).absolute()
    assert python.is_file(), "Set HARNESS_PYTHON to the application interpreter"
    config_path = Path("loopback.yaml").resolve()
    config_path.write_text(yaml.safe_dump(config), encoding="utf-8")
    os.environ["CONFIG_FILE_PATH"] = str(config_path)
    from litellm.proxy.proxy_server import app

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        base = f"http://127.0.0.1:{sock.getsockname()[1]}/v1"
        proxy = uvicorn.Server(uvicorn.Config(app, log_level="warning", lifespan="on"))
        task = asyncio.create_task(proxy.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(45):
                while not proxy.started:
                    if task.done():
                        await task
                        raise RuntimeError("Proxy startup failed")
                    await asyncio.sleep(0.05)
            seen.clear()
            body = {"model": "lead", "messages": [{"role": "user", "content": "ping"}]}
            async with httpx.AsyncClient(trust_env=False, timeout=45) as test:
                denied = await test.post(
                    base + "/chat/completions",
                    headers={"Authorization": "Bearer sk-invalid"},
                    json=body,
                )
                assert denied.status_code in (401, 403) and not seen
                server.outage = 503
                response = await test.post(
                    base + "/chat/completions",
                    headers={"Authorization": "Bearer sk-local-gateway"},
                    json=body,
                )
                assert response.status_code == 200, response.status_code
                assert response.json()["choices"][0]["message"]["content"] == "backup"
                statuses = [status for _, status, _ in seen]
                assert statuses in ([503, 200], [503, 503, 200]), seen
                print("Proxy authorization / 503 OK", seen)
            seen.clear()
            server.outage = 429
            process = await asyncio.create_subprocess_exec(
                str(python),
                str(Path(__file__).resolve()),
                "--client",
                str(sock.getsockname()[1]),
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            try:
                assert await asyncio.wait_for(process.wait(), 90) == 0
            finally:
                if process.returncode is None:
                    process.kill()
                    await process.wait()
            statuses = [status for _, status, _ in seen]
            assert statuses in ([429, 200, 200], [429, 429, 200, 200]), seen
            assert [ref for _, _, ref in seen if ref] == ["write-once"], seen
            print("Proxy 429 / tool receipt OK", seen)
        finally:
            proxy.should_exit = True
            await asyncio.wait_for(task, 20)


async def main():
    # No credentials, host configuration files, proxy redirection or database.
    for key in tuple(os.environ):
        if key.upper() not in {
            "PATH",
            "HOME",
            "USERPROFILE",
            "SYSTEMROOT",
            "WINDIR",
            "TEMP",
            "TMP",
            "APPDATA",
            "LOCALAPPDATA",
            "HARNESS_PYTHON",
            "PYTHONIOENCODING",
        }:
            os.environ.pop(key)
    os.environ.update(
        NO_PROXY="127.0.0.1,localhost",
        LITELLM_LOCAL_MODEL_COST_MAP="True",
        LITELLM_TELEMETRY="False",
        OPENAI_API_KEY="sk-local-a",
        SECONDARY_KEY="sk-local-b",
        GATEWAY_KEY="sk-local-gateway",
    )
    import yaml
    from litellm import Router

    config = yaml.safe_load((ROOT / "gateway/config.yaml").read_text(encoding="utf-8"))
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.outage = 503
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        for item in config["model_list"]:
            params = item["litellm_params"]
            params["api_base"] = f"http://127.0.0.1:{server.server_port}/v1"
            params["api_key"] = os.environ[params["api_key"].split("/")[-1]]
        router = Router(model_list=config["model_list"], **config["router_settings"])
        result = await asyncio.wait_for(
            router.acompletion(
                model="lead", messages=[{"role": "user", "content": "ping"}]
            ),
            40,
        )
        assert result.choices[0].message.content == "backup"
        assert [status for _, status, _ in seen] == [503, 503, 200], seen
        print("Direct Router 503 OK", seen)
        await proxy_smoke(config, server)
    finally:
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    if "--client" in sys.argv:
        asyncio.run(client(sys.argv[2]))
    else:
        with tempfile.TemporaryDirectory() as directory:
            old = Path.cwd()
            try:
                os.chdir(directory)
                asyncio.run(main())
            finally:
                os.chdir(old)
