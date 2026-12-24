"""Explicit opt-in. Requires Docker and a pre-pulled python:3.12-slim."""

import asyncio
import json
import os
from pathlib import Path
from uuid import uuid4

from harness.sandbox import DockerProvider, Pool


async def check_shell(pool):
    assert "sh" in pool.capabilities, "The smoke image must provide /bin/sh"
    result = await pool.run(
        {"in file": b"b\na\nb\n"},
        b"""
set -e
export RELAY_SMOKE_ONLY=first
sort 'in file' | uniq > sorted
printf 'private' > scratch
sleep 60 &
cd /
""",
        [],
        interpreter="sh",
        outputs=["sorted"],
    )
    assert result.released and result.exit_code == 0 and not result.error
    assert result.outputs == {"sorted": b"a\nb\n"}
    fresh = await pool.run(
        result.outputs,
        b"""
set -e
test "$PWD" = /tmp
test -z "$RELAY_SMOKE_ONLY"
test ! -e scratch
test ! -e 'in file'
cat sorted
printf diagnostic >&2
printf partial > out
exit 7
""",
        [],
        interpreter="sh",
        outputs=["out"],
    )
    assert fresh.released and fresh.exit_code == 7 and not fresh.outputs
    assert fresh.stdout == "a\nb\n" and fresh.stderr == "diagnostic"
    assert fresh.lease_id != result.lease_id

    # Cancel only after the script itself has started, independent of cold start.
    def running():
        return any(
            box.status == "running"
            and box.exec_run(["/bin/sh", "-c", "test -f /tmp/ready"]).exit_code == 0
            for box in pool.provider.inventory()
        )

    job = asyncio.create_task(
        pool.run({}, b": > ready\nsleep 60", [], interpreter="sh", outputs=["ready"])
    )
    try:
        async with asyncio.timeout(10):
            while not await asyncio.to_thread(running):
                assert not job.done()
                await asyncio.sleep(0.1)
    finally:
        job.cancel()
        await asyncio.gather(job, return_exceptions=True)
    assert job.cancelled() and pool.occupied == 0
    assert not await asyncio.to_thread(pool.provider.inventory)


async def check():
    pool = Pool(
        DockerProvider(
            os.getenv("SANDBOX_IMAGE", "python:3.12-slim"), "relay-test-" + uuid4().hex
        ),
        1,
    )
    await pool.open()
    try:
        script = Path("skills/table-check/scripts/check.py").read_bytes()
        value = await pool.run({"a.csv": b"quantity\n1\n2\n"}, script, ["a.csv"])
        assert value.released and value.exit_code == 0
        assert json.loads(value.stdout)["rows"] == 2
        result = await pool.run(
            {"input": b"\0binary\xff"},
            b"""
import os, subprocess, sys
from pathlib import Path
assert os.getuid() == 65534
assert os.listdir('/sys/class/net') == ['lo']
assert os.statvfs('/').f_flag & os.ST_RDONLY
assert not Path('/tmp/a.csv').exists()
assert not Path('/var/run/docker.sock').exists()
assert 'NoNewPrivs:\\t1' in Path('/proc/self/status').read_text()
Path('output').write_bytes(Path('input').read_bytes())
Path('other').write_text('undeclared')
print('diagnostic', file=sys.stderr, flush=True)
print('x' * 70000)
subprocess.Popen([sys.executable, '-I', '-c', 'import time; time.sleep(60)'])
""",
            [],
            outputs=["output"],
        )
        assert result.exit_code == 0 and result.released and not result.error
        assert result.outputs == {"output": b"\0binary\xff"}
        assert result.truncated and "diagnostic" in result.stderr
        for statement in [
            "os.link('ok','bad')",
            "os.symlink('ok','bad')",
            "os.mkdir('bad')",
            "os.mkfifo('bad')",
            "open('bad','wb').truncate(2_000_001)",
        ]:
            script = "import os; open('ok','wb').close(); " + statement
            value = await pool.run({}, script.encode(), [], outputs=["ok", "bad"])
            assert value.exit_code == 0 and value.released
            assert value.error and not value.outputs
        assert pool.occupied == 0
        assert not await asyncio.to_thread(pool.provider.inventory)
        await check_shell(pool)
        print("Docker sandbox smoke passed")
    finally:
        await pool.close()


if __name__ == "__main__":
    asyncio.run(check())
