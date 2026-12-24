"""Per-operation sandbox inputs, durable export staging and publication."""

import asyncio
import hashlib
import json
from contextlib import contextmanager
from contextvars import ContextVar

from langchain_core.messages import ToolMessage
from langchain_core.tools import tool
from pydantic import BaseModel, ConfigDict

from .files import MAX_FILE, safe
from .sandbox import MAX_FILES, MAX_TOTAL, Interpreter, OutcomeUnknown, SandboxError
from .store import Conflict
from .usage import RunStop

_current = ContextVar("sandbox_operation")


class SkillRequest(BaseModel):
    """Keep the public args field verbatim. Inferred schemas rename it v__args."""

    model_config = ConfigDict(extra="forbid")
    path: str
    args: list[str]
    inputs: list[str] | None = None
    outputs: list[str] | None = None


class ShellRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    command: str
    inputs: list[str] | None = None
    outputs: list[str] | None = None


@contextmanager
def bind_job(operation):
    """Set by P1 inside the operation lock, never supplied by the model."""
    token = _current.set((operation["id"], operation["call"]))
    try:
        yield
    finally:
        _current.reset(token)


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _read(path):
    if not path.is_file() or path.is_symlink() or path.stat().st_nlink != 1:
        raise ValueError("需要普通文件，禁止链接")
    with path.open("rb") as stream:
        data = stream.read(MAX_FILE + 1)
    if len(data) > MAX_FILE:
        raise ValueError("文件超出大小限制")
    return data


def _version(space, name):
    path = space.path(name)
    return _sha(_read(path)) if path.exists() else "absent"


def _check_names(inputs, outputs):
    names = [*inputs, *outputs]
    if len(names) > MAX_FILES or len({safe(n).casefold() for n in names}) != len(names):
        raise ValueError("文件清单超限或重名。请为输出选用独立名称。")


def _validate_exports(files, outputs):
    if set(files) != set(outputs):
        return "incomplete_or_unexpected_output"
    if any(
        not isinstance(data, bytes) or len(data) > MAX_FILE for data in files.values()
    ):
        return "invalid_output"
    if sum(map(len, files.values())) > MAX_TOTAL:
        return "oversized_batch"
    return ""


class Journal:
    """Durable job identity and staging. All transactions run on the Store loop."""

    def __init__(self, store):
        self.db = store.db
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS sandbox_jobs(
                operation TEXT PRIMARY KEY REFERENCES tool_operations(id),
                manifest TEXT NOT NULL, receipt TEXT
            );
            CREATE TABLE IF NOT EXISTS sandbox_exports(
                operation TEXT REFERENCES sandbox_jobs(operation),
                name TEXT NOT NULL, prior TEXT NOT NULL, expected TEXT NOT NULL,
                staged BLOB, published INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY(operation, name)
            );
        """)

    def get(self, operation):
        return self.db.execute(
            "SELECT receipt FROM sandbox_jobs WHERE operation=?", (operation,)
        ).fetchone()

    def begin(self, operation, manifest):
        with self.db:
            self.db.execute(
                "INSERT INTO sandbox_jobs(operation,manifest) VALUES(?,?)",
                (operation, _json(manifest)),
            )

    def stage(self, operation, receipt, prior, files):
        with self.db:
            self.db.executemany(
                """INSERT INTO sandbox_exports(operation,name,prior,expected,staged)
                   VALUES(?,?,?,?,?)""",
                [
                    (operation, name, prior[name], _sha(data), data)
                    for name, data in files.items()
                ],
            )
            self.db.execute(
                "UPDATE sandbox_jobs SET receipt=? WHERE operation=?",
                (_json(receipt), operation),
            )

    def published(self, operation):
        return dict(
            self.db.execute(
                "SELECT name,expected FROM sandbox_exports WHERE operation=? AND published=1",
                (operation,),
            )
        )

    def settle(self, operation, state):
        # Part of the operation's transaction. Only trusted host reconciliation
        # can clear a sent job, and never once it has a definite receipt.
        if state == "cleared":
            row = self.get(operation)
            if row and row["receipt"] is not None:
                raise Conflict("已有执行结果，不能将脚本标记为未执行")
            self.db.execute("DELETE FROM sandbox_jobs WHERE operation=?", (operation,))
        elif state == "done":
            self.db.execute(
                "UPDATE sandbox_exports SET staged=NULL WHERE operation=?", (operation,)
            )

    def publish(self, operation, workspace, check):
        destination = getattr(workspace, "output_store", workspace)
        rows = self.db.execute(
            "SELECT * FROM sandbox_exports WHERE operation=? ORDER BY name",
            (operation,),
        ).fetchall()
        for row in rows:
            check()
            name = row["name"]
            try:
                actual = _version(destination, name)
                if actual == row["expected"]:
                    # A crash can occur after os.replace and before P2 registration.
                    if getattr(workspace, "on_write", None):
                        workspace.on_write(workspace.outputs())
                elif (
                    not row["published"]
                    and actual == row["prior"]
                    and row["staged"] is not None
                    and _sha(row["staged"]) == row["expected"]
                ):
                    workspace.write(name, row["staged"])
                else:
                    raise ValueError("version conflict")
            except (OSError, ValueError, Conflict) as exc:
                raise RunStop("publication_conflict", target=name) from exc
            with self.db:
                self.db.execute(
                    "UPDATE sandbox_exports SET published=1 WHERE operation=? AND name=?",
                    (operation, name),
                )
        return self.published(operation)


class Execution:
    def __init__(
        self, journal, pool, workspace, skills, scope, check_active, permissions
    ):
        self.permissions = permissions
        self.jobs = journal
        self.pool = pool
        self.workspace = workspace
        self.skills = skills
        self.scope = scope
        self.check_active = check_active

    def _check(self):
        if asyncio.current_task().cancelling():
            raise asyncio.CancelledError
        self.check_active(self.scope)

    def tools(self):
        @tool
        async def run_python(
            code: str, inputs: list[str] | None = None, outputs: list[str] | None = None
        ) -> ToolMessage:
            """Run offline Python in disposable Docker. Only listed flat input files
            are copied. Write new files in cwd and list them in outputs to export.
            Returns exit_code, stdout, stderr, truncation and published hashes."""
            return await self._run(
                code.encode(), [], inputs or [], outputs or [], "python"
            )

        @tool(args_schema=SkillRequest)
        async def run_skill(
            path: str,
            args: list[str],
            inputs: list[str] | None = None,
            outputs: list[str] | None = None,
        ) -> ToolMessage:
            """Run a registered /skills/name/scripts/*.py with argv in Docker.
            Declare flat filenames in inputs and outputs. Only those files transfer."""
            script = self.skills.script(path)
            if (
                inputs is None
                and path == "/skills/table-check/scripts/check.py"
                and len(args) == 1
            ):
                inputs = [args[0]]
            return await self._run(
                script.code,
                args,
                inputs or [],
                outputs or [],
                script.image,
                script.digest,
            )

        @tool(args_schema=ShellRequest)
        async def run_shell(
            command: str,
            inputs: list[str] | None = None,
            outputs: list[str] | None = None,
        ) -> ToolMessage:
            """Run one non-interactive POSIX /bin/sh script in disposable offline Docker.
            Pipes and redirection work within this call. Do not assume Bash, pipefail
            or extra utilities. Only named flat inputs enter cwd. List new cwd files
            in outputs to export on exit 0. No state persists between calls.
            Returns exit_code, stdout, stderr, truncation and published hashes."""
            if "run_shell" not in self.permissions:
                raise ValueError("当前角色无权调用 Shell")
            if not command.strip() or "\0" in command:
                raise ValueError("Shell 命令不能为空或含 NUL")
            return await self._run(
                command.encode(),
                [],
                inputs or [],
                outputs or [],
                "sh",
                interpreter="sh",
            )

        tools = [run_python, run_skill]
        if "run_shell" in self.permissions and "sh" in self.pool.capabilities:
            tools.append(run_shell)
        return tools

    async def _run(
        self,
        code,
        args,
        inputs,
        outputs,
        requirement,
        package=None,
        *,
        interpreter: Interpreter = "python",
    ):
        operation, call = _current.get()
        self._check()
        if inputs and "read_file" not in self.permissions:
            raise ValueError("当前角色无权传入文件")
        if outputs and "write_file" not in self.permissions:
            raise ValueError("当前角色无权导出文件")
        job = self.jobs.get(operation)
        if job is None:
            _check_names(inputs, outputs)
            if (
                len(code) > MAX_FILE
                or len(args) > 128
                or len(_json(args).encode()) > 65536
            ):
                raise ValueError("脚本或参数过长")
            if any("\x00" in arg for arg in args):
                raise ValueError("无效的脚本参数")
            if requirement not in self.pool.capabilities:
                raise ValueError("当前镜像缺少脚本依赖")
            files = {}
            total = 0
            for name in inputs:
                files[name] = _read(self.workspace.path(name))
                total += len(files[name])
                if total > MAX_TOTAL:
                    raise ValueError("输入文件总大小超限")
            destination = getattr(self.workspace, "output_store", self.workspace)
            prior = {name: _version(destination, name) for name in outputs}
            self.jobs.begin(
                operation,
                {
                    "run": self.scope.run,
                    "branch": self.scope.branch,
                    "attempt": self.scope.attempt,
                    "image": self.pool.image,
                    "interpreter": interpreter,
                    "script": _sha(code),
                    "package": package,
                    "inputs": {name: _sha(data) for name, data in files.items()},
                    "outputs": prior,
                    "timeout": self.pool.timeout,
                },
            )
            try:
                result = await self.pool.run(
                    files,
                    code,
                    args,
                    outputs=tuple(outputs),
                    operation_id=operation,
                    requirements=(requirement,),
                    **({"interpreter": interpreter} if interpreter != "python" else {}),
                )
            except OutcomeUnknown:
                raise RunStop("sandbox_outcome_unknown") from None
            except (SandboxError, TimeoutError, ValueError) as exc:
                # The provider did not release any files to the host. Never
                # retry it on checkpoint replay just to obtain diagnostics.
                receipt = {
                    "exit_code": None,
                    "released": None,
                    "error": type(exc).__name__,
                }
                exports = {}
            else:
                error = result.error or ("nonzero_exit" if result.exit_code else "")
                error = error or _validate_exports(result.outputs, outputs)
                exports = {} if error else result.outputs
                receipt = {
                    "exit_code": result.exit_code,
                    "stdout": result.stdout,
                    "stderr": result.stderr,
                    "truncated": result.truncated,
                    "released": result.released,
                    "lease_id": result.lease_id,
                    "error": error,
                }
            self.jobs.stage(operation, receipt, prior, exports)
        elif job["receipt"] is not None:
            receipt = json.loads(job["receipt"])
        else:
            raise RunStop("sandbox_outcome_unknown")

        receipt["published"] = self.jobs.publish(operation, self.workspace, self._check)
        return ToolMessage(
            content=_json(receipt),
            tool_call_id=call,
            status="error" if receipt["error"] else "success",
        )
