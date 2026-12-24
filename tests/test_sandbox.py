import asyncio
import base64
import sqlite3
import threading
from types import SimpleNamespace
from uuid import uuid4

import pytest

from harness.sandbox import MAX_FILE, JobResult, OutcomeUnknown, Pool, SandboxError
from harness.sandbox_docker import CreationUnknown, DockerProvider, _decode


class Controlled:
    def __init__(self):
        self.instance = uuid4().hex
        self.boxes = {}
        self.created = self.closed = 0
        self.executed = []
        self.removed = []
        self.create_entered = threading.Event()
        self.create_gate = threading.Event()
        self.create_gate.set()
        self.executing = threading.Event()
        self.execute_gate = threading.Event()
        self.execute_gate.set()
        self.stopping = threading.Event()
        self.fail_destroy = self.fail_create = False

    def open(self):
        pass

    def close(self):
        self.closed += 1

    def inventory(self):
        return list(self.boxes.values())

    def create_lease(self, labels):
        self.created += 1
        self.create_entered.set()
        assert self.create_gate.wait(5)
        if self.fail_create:
            raise RuntimeError("private daemon detail")
        box = SimpleNamespace(id=str(self.created), labels=labels)
        self.boxes[box.id] = box
        return box

    def start(self, box):
        box.started = True

    def healthy(self, box):
        return box.started

    def execute(self, box, files, script, args, *, outputs=(), interpreter="python"):
        box.interpreter = interpreter
        self.executed.append((box.id, files))
        self.executing.set()
        assert self.execute_gate.wait(5)
        return JobResult(0, "ok", outputs={name: files["in.csv"] for name in outputs})

    def destroy(self, box):
        self.stopping.set()
        if self.fail_destroy:
            raise RuntimeError
        self.removed.append(box.id)
        del self.boxes[box.id]


async def reached(event):
    assert await asyncio.to_thread(event.wait, 3)


@pytest.mark.asyncio
@pytest.mark.parametrize("interpreter", ["python", "sh"])
async def test_cancel_waiter_and_repeated_cancel_drain_before_reuse(interpreter):
    env = Controlled()
    env.capabilities = {"python", "sh"}
    pool = Pool(env, 1)
    await pool.open()
    env.execute_gate.clear()
    try:
        first = asyncio.create_task(pool.run({}, b"true", [], interpreter=interpreter))
        await reached(env.executing)
        assert env.boxes["1"].interpreter == interpreter
        waiter = asyncio.create_task(pool.run({}, b"", []))
        await asyncio.sleep(0)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        first.cancel()
        await reached(env.stopping)
        first.cancel()
        second = asyncio.create_task(pool.run({}, b"", []))
        await asyncio.sleep(0)
        assert env.created == pool.occupied == 1
        assert not first.done()
        env.execute_gate.set()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert (await second).released
        assert env.removed == ["1", "2"]
    finally:
        env.execute_gate.set()
        await pool.close()


@pytest.mark.asyncio
async def test_shell_validates_before_acquiring_and_python_stays_available():
    env = Controlled()
    pool = Pool(env, 1)
    await pool.open()
    try:
        with pytest.raises(SandboxError, match="sh"):
            await pool.run({}, b"true", [], interpreter="sh")
        env.capabilities = {"python", "sh"}
        for script, args, interpreter in [
            (b" ", [], "sh"),
            (b"true\0false", [], "sh"),
            (b"true", ["arg"], "sh"),
            (b"true", [], "/bin/bash"),
        ]:
            with pytest.raises(ValueError):
                await pool.run({}, script, args, interpreter=interpreter)
        with pytest.raises(ValueError):
            await pool.run({}, b"true", [], interpreter="sh", outputs=[".job.sh"])
        assert not env.executed and not env.removed
        env.capabilities = {"python"}
        assert (await pool.run({}, b"pass", [])).released
        assert env.removed == ["1"]
    finally:
        await pool.close()


@pytest.mark.asyncio
async def test_shell_missing_exit_code_never_returns_output():
    env = Controlled()
    env.capabilities = {"python", "sh"}
    env.execute = lambda *a, **kw: JobResult(None, outputs={"out": b"partial"})
    pool = Pool(env, 1)
    await pool.open()
    try:
        with pytest.raises(OutcomeUnknown):
            await pool.run({}, b"true", [], interpreter="sh", outputs=["out"])
        assert env.removed == ["1"] and pool.occupied == 0
    finally:
        await pool.close()


def test_shell_stages_script_verbatim_and_does_not_retry_unknown_exit():
    provider = DockerProvider("image", "test")
    provider.capabilities = {"python", "sh"}
    staged, launches = [], []

    def stage(argv):
        staged.append((argv[-2], base64.b64decode(argv[-1], validate=True)))
        return SimpleNamespace(exit_code=0)

    def stream(box, argv, limit):
        launches.append(argv)
        if len(launches) == 1:
            return 9, b"ok", b"diagnostic", True
        raise OSError("private daemon details")

    box = SimpleNamespace(exec_run=stage)
    provider._stream = stream
    command = b'printf "%s" "$HOME" | sort > out\nexit 9'
    result = provider.execute(
        box, {"a b": b"input"}, command, [], outputs=["out"], interpreter="sh"
    )
    assert staged == [("a b", b"input"), (".job.sh", command)]
    assert len(launches) == 1 and launches[0][-1] == "sh"
    assert command.decode() not in " ".join(launches[0])
    assert result.exit_code == 9 and result.truncated and not result.outputs
    assert (result.stdout, result.stderr) == ("ok", "diagnostic")
    with pytest.raises(OutcomeUnknown, match="未确认"):
        provider.execute(box, {}, command, [], interpreter="sh")
    assert len(launches) == 2


@pytest.mark.asyncio
async def test_late_creation_on_close_and_failed_create():
    env = Controlled()
    pool = Pool(env, 1)
    await pool.open()
    await pool.run({}, b"", [])
    env.fail_create = True
    with pytest.raises(SandboxError, match="^沙盒执行失败$"):
        await pool.run({}, b"", [])
    assert pool.occupied == 0
    env.fail_create = False
    env.create_entered.clear()
    env.create_gate.clear()
    task = asyncio.create_task(pool.run({}, b"", []))
    try:
        await reached(env.create_entered)
        task.cancel()
        closing = asyncio.create_task(pool.close())
        await asyncio.sleep(0)
        assert not closing.done()
        env.create_gate.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        await closing
        assert env.removed == ["1", "3"]
        assert env.executed == [("1", {})]
        assert env.closed == 1
    finally:
        env.create_gate.set()
        await pool.close()


@pytest.mark.asyncio
async def test_quarantine_blocks_capacity_until_reconciled(tmp_path):
    env = Controlled()
    db = tmp_path / "runs.sqlite"
    pool = Pool(env, 1, queue_timeout=0.03, interval=0.01, db=db)
    await pool.open()
    previous = next(iter(pool._slots.values()))
    env.fail_destroy = True
    try:
        result = await pool.run(
            {"in.csv": b"a"}, b"", [], outputs=["out.csv"], operation_id="op"
        )
        assert result.outputs == {"out.csv": b"a"} and not result.released
        assert result.lease_id == previous.lease_id
        with pytest.raises(TimeoutError):
            await pool.run({}, b"", [])
        assert env.created == pool.occupied == 1
        env.fail_destroy = False
        maintainer = asyncio.create_task(pool.maintain())
        async with asyncio.timeout(3):
            while env.created < 2:
                await asyncio.sleep(0.005)
        pool.stop.set()
        await maintainer
        assert not await pool._retire(previous)
        assert env.removed == ["1"] and pool.occupied == 1
    finally:
        await pool.close()
    conn = sqlite3.connect(db)
    try:
        assert conn.execute(
            "SELECT generation,operation_id,state FROM sandbox_leases ORDER BY generation"
        ).fetchall() == [(1, "op", "released"), (2, None, "released")]
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_exclusive_owner_restart_and_unknown_instance(tmp_path, caplog):
    env = Controlled()
    db = tmp_path / "runs.sqlite"
    old = Pool(env, 1, db=db)
    await old.open()
    try:
        with pytest.raises(SandboxError, match="占用"):
            await Pool(env, 1, db=db).open()
        assert not env.removed and not env.closed
        env.fail_destroy = True
    finally:
        await old.close()
    env.fail_destroy = False
    env.boxes["unknown"] = SimpleNamespace(id="unknown", labels=env.boxes["1"].labels)
    replacement = Pool(env, 2, db=db)
    await replacement.open()
    try:
        assert "归属不明" in caplog.text
        assert env.removed == ["1"]
        assert set(env.boxes) == {"2", "unknown"}
        assert replacement.occupied == 2
    finally:
        await replacement.close()
    assert set(env.boxes) == {"unknown"}


@pytest.mark.asyncio
async def test_inputs_frozen_before_queue_and_invalid_manifests_rejected():
    env = Controlled()
    pool = Pool(env, 1)
    await pool.open()
    env.execute_gate.clear()
    try:
        for files, outputs in [
            ({"in.csv": b""}, ["IN.csv"]),
            ({}, ["../escape"]),
            ({}, [".job.py"]),
            ({}, ["a", "A"]),
            ({"big": b"x" * (MAX_FILE + 1)}, []),
        ]:
            with pytest.raises(ValueError):
                await pool.run(files, b"", [], outputs=outputs)
        with pytest.raises(SandboxError, match="duckdb"):
            await pool.run({}, b"", [], requirements=["duckdb"])
        assert not env.executed
        initial = asyncio.create_task(pool.run({}, b"", []))
        await reached(env.executing)
        files = {"in.csv": b"original"}
        task = asyncio.create_task(pool.run(files, b"", [], outputs=["out.csv"]))
        await asyncio.sleep(0)
        files["in.csv"] = b"edited"
        env.execute_gate.set()
        await initial
        assert (await task).outputs == {"out.csv": b"original"}
    finally:
        env.execute_gate.set()
        await pool.close()


def test_output_framing_rejects_incomplete_and_unrequested_bytes():
    frame = b"\0\0\0\2ok"
    assert _decode(frame, ["a"]) == {"a": b"ok"}
    for bad in (frame[:-1], frame + frame, b"", b"\xff" * 4):
        with pytest.raises(SandboxError):
            _decode(bad, ["a"])


@pytest.mark.asyncio
async def test_missing_container_id_never_releases_slot():
    env = Controlled()
    pool = Pool(env, 1, queue_timeout=0.03)
    await pool.open()

    def lost_response(labels):
        raise CreationUnknown("未收到 ID")

    try:
        await pool.run({}, b"", [])
        env.create_lease = lost_response
        with pytest.raises(CreationUnknown):
            await pool.run({}, b"", [])
        with pytest.raises(TimeoutError):
            await pool.run({}, b"", [])
        assert pool.occupied == 1
    finally:
        await pool.close()
    assert env.removed == ["1"]


def test_docker_stream_combined_limit_and_close():
    class Stream:
        closed = False

        def __iter__(self):
            yield b"ok", None
            yield None, b"err"
            yield b"extra", None

        def close(self):
            self.closed = True

    stream = Stream()
    provider = DockerProvider("image", "test")
    provider.client = SimpleNamespace(
        api=SimpleNamespace(
            exec_create=lambda *a: {"Id": "cmd"},
            exec_start=lambda *a, **k: stream,
            exec_inspect=lambda *a: {"ExitCode": 3, "Running": False},
        )
    )
    assert provider._stream(SimpleNamespace(id="box"), [], 4) == (3, b"ok", b"er", True)
    assert stream.closed
