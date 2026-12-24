"""One-shot Linux containers. Stage script bytes, launch fixed interpreters."""

import base64
import json
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Literal

from .files import MAX_FILE

MAX_TOTAL = 8_000_000
MAX_FILES = 32
MAX_DIAGNOSTIC = 65_536
Interpreter = Literal["python", "sh"]


class SandboxError(RuntimeError):
    """A public error without SDK payloads, local paths or staged data."""


class CreationUnknown(SandboxError):
    """The daemon may have created a box without returning its ID."""


class OutcomeUnknown(SandboxError):
    """The interpreter may have run but its exit status is unavailable."""


def check_interpreter(interpreter: Interpreter, script, args, capabilities):
    if interpreter not in ("python", "sh"):
        raise ValueError("不支持的沙盒解释器")
    if interpreter not in capabilities:
        raise SandboxError(f"镜像缺少解释器 {interpreter}")
    if interpreter == "sh" and (args or not script.strip() or b"\0" in script):
        raise ValueError("Shell 仅接受非空、无 NUL 的脚本，不接受额外参数")


@dataclass(frozen=True)
class JobResult:
    exit_code: int
    stdout: str = ""
    stderr: str = ""
    outputs: dict[str, bytes] = field(default_factory=dict)
    truncated: bool = False
    released: bool = True
    lease_id: str = ""
    error: str = ""


# No custom entrypoint, health check or sidecar may run in this PID namespace.
_INIT = """
import signal, time
signal.signal(signal.SIGCHLD, signal.SIG_IGN)
time.sleep(1800)
"""

_PROBE = """
import importlib, json, subprocess
found = ['python']
try:
    shell = subprocess.run(['/bin/sh', '-s'], input=b'exit 37\\n', timeout=2,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
except (OSError, subprocess.SubprocessError):
    pass
else:
    if shell.returncode == 37:
        found.append('sh')
for module in ['duckdb', 'openpyxl']:
    try:
        importlib.import_module(module)
    except Exception:
        continue
    found.append(module)
print(json.dumps(found))
"""

_STAGE = """
import base64, sys
with open(sys.argv[1], 'ab') as f:
    f.write(base64.b64decode(sys.argv[2], validate=True))
"""

# Close inherited pipes from children in the job's process group. A detached
# descendant still holding a pipe triggers the outer timeout. The export step
# also checks for detached descendants which closed the pipes themselves.
_RUN = """
import os, subprocess, sys
if sys.argv[1] == 'sh':
    command = ['/bin/sh', '/tmp/.job.sh']
elif sys.argv[1] == 'python':
    command = [sys.executable, '-I', '/tmp/.job.py', *sys.argv[2:]]
else:
    sys.exit(126)
p = subprocess.Popen(command, start_new_session=True, stdin=subprocess.DEVNULL)
try:
    rc = p.wait(timeout=12)
except subprocess.TimeoutExpired:
    rc = 124
try:
    os.killpg(p.pid, 9)
except ProcessLookupError:
    pass
sys.exit(rc if rc >= 0 else 128-rc)
"""

# A separate, trusted exec checks quiescence before opening any file. Be
# conservative about disappearing processes. Reject the entire set on error.
_EXPORT = """
import os, stat, sys, time
for attempt in range(20):
    if all(not p.isdecimal() or int(p) in (1, os.getpid()) for p in os.listdir('/proc')):
        break
    time.sleep(.01)
else:
    sys.exit(10)
limit, remaining = map(int, sys.argv[1:3])
out = sys.stdout.buffer
for name in sys.argv[3:]:
    try:
        st = os.lstat(name)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            sys.exit(11)
        if st.st_size > min(limit, remaining):
            sys.exit(12)
        with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as f:
            if not os.path.samestat(st, os.fstat(f.fileno())):
                sys.exit(11)
            out.write(st.st_size.to_bytes(4, 'big'))
            left = st.st_size
            while left:
                data = f.read(min(left, 65536))
                if not data:
                    sys.exit(13)
                out.write(data)
                remaining -= len(data)
                left -= len(data)
            if f.read(1):
                sys.exit(13)
    except OSError:
        sys.exit(13)
"""


def _decode(data: bytes, names) -> dict[str, bytes]:
    """Length-prefixed bytes in request order, never paths supplied by a job."""
    files = {}
    pos = total = 0
    for name in names:
        if pos + 4 > len(data):
            raise SandboxError("导出数据不完整")
        size = int.from_bytes(data[pos : pos + 4], "big")
        pos += 4
        total += size
        if size > MAX_FILE or total > MAX_TOTAL or pos + size > len(data):
            raise SandboxError("导出数据无效或超过限额")
        files[name] = data[pos : pos + size]
        pos += size
    if pos != len(data):
        raise SandboxError("导出数据长度不匹配")
    return files


class DockerProvider:
    """Synchronous docker-py calls. Pool owns threading and all lease state."""

    def __init__(self, image: str, instance: str):
        self.image = image
        self.instance = instance
        self.client = None
        self.capabilities = frozenset()

    def open(self):
        import docker

        self.client = docker.from_env(timeout=25)
        image = self.client.images.get(self.image)
        if image.attrs.get("Os") != "linux" or image.attrs["Config"].get("Volumes"):
            raise SandboxError("沙盒需要无预设卷的 Linux 镜像")
        self.image = image.id  # pin even if the configured tag is reassigned

    def close(self):
        if self.client is not None:
            self.client.close()

    def inventory(self):
        return self.client.containers.list(
            all=True,
            filters={"label": "relay.pool=" + self.instance},
            ignore_removed=True,
        )

    def create_lease(self, labels):
        from docker.errors import APIError

        try:
            return self._create(labels)
        except APIError as exc:
            if 400 <= exc.status_code < 500 and exc.status_code != 404:
                raise SandboxError("Docker 拒绝创建容器") from None
        except Exception as exc:
            raise CreationUnknown("容器创建结果待核对") from exc
        raise CreationUnknown("容器创建结果待核对")

    def _create(self, labels):
        return self.client.containers.create(
            self.image,
            ["-I", "-c", _INIT],
            entrypoint=["python"],
            healthcheck={"test": ["NONE"]},
            network_mode="none",
            read_only=True,
            user="65534:65534",
            cap_drop=["ALL"],
            security_opt=["no-new-privileges"],
            pids_limit=32,
            mem_limit="192m",
            memswap_limit="192m",
            nano_cpus=500_000_000,
            tmpfs={"/tmp": "rw,nosuid,nodev,noexec,size=32m,mode=1777"},
            working_dir="/tmp",
            environment={"HOME": "/tmp", "OPENBLAS_NUM_THREADS": "1"},
            labels=labels,
        )

    def start(self, box):
        box.start()
        if not self.capabilities:
            probe = box.exec_run(["python", "-I", "-c", _PROBE])
            if probe.exit_code != 0:
                raise SandboxError("沙盒镜像无法执行 Python")
            self.capabilities = frozenset(json.loads(probe.output))

    def healthy(self, box):
        return box.exec_run(["python", "-I", "-c", "pass"]).exit_code == 0

    def destroy(self, box):
        from docker.errors import NotFound

        try:
            box.remove(force=True)
            self.client.containers.get(box.id)
        except NotFound:
            return
        raise SandboxError("无法确认容器已销毁")

    def _stream(self, box, argv, limit):
        api = self.client.api
        ident = api.exec_create(box.id, argv)["Id"]
        stream = api.exec_start(ident, stream=True, demux=True)
        stdout, stderr = bytearray(), bytearray()
        truncated = False
        try:
            for out, err in stream:
                chunk = out or err or b""
                dest = stdout if out else stderr
                truncated |= len(chunk) > limit
                dest.extend(chunk[:limit])
                limit -= min(len(chunk), limit)
        finally:
            with suppress(OSError):
                stream.close()
        info = api.exec_inspect(ident)
        if info["Running"] or info["ExitCode"] is None:
            raise SandboxError("未确认进程退出")
        return info["ExitCode"], bytes(stdout), bytes(stderr), truncated

    def execute(
        self,
        box,
        files,
        script,
        args,
        *,
        outputs=(),
        interpreter: Interpreter = "python",
    ):
        check_interpreter(interpreter, script, args, self.capabilities)
        entry = ".job.sh" if interpreter == "sh" else ".job.py"
        # The archive API cannot stage into tmpfs on a read-only rootfs.
        for name, data in {**files, entry: script}.items():
            for i in range(0, max(1, len(data)), 65_536):
                chunk = base64.b64encode(data[i : i + 65_536]).decode("ascii")
                stage = box.exec_run(["python", "-I", "-c", _STAGE, name, chunk])
                if stage.exit_code != 0:
                    raise SandboxError("传入工作文件失败")
        try:
            code, out, err, cut = self._stream(
                box, ["python", "-I", "-c", _RUN, interpreter, *args], MAX_DIAGNOSTIC
            )
        # After dispatch even an unexpected SDK failure leaves the outcome unknown.
        except Exception:  # noqa: BLE001
            raise OutcomeUnknown("未确认沙盒命令退出状态") from None
        exported, error = {}, ""
        if code == 0 and outputs:
            command = [
                "python",
                "-I",
                "-c",
                _EXPORT,
                str(MAX_FILE),
                str(MAX_TOTAL),
                *outputs,
            ]
            try:
                status, data, extra, overflow = self._stream(
                    box, command, MAX_TOTAL + 4 * len(outputs)
                )
                if status or extra or overflow:
                    error = {
                        10: "未确认写入进程停止",
                        11: "拒绝导出链接或特殊文件",
                        12: "导出文件超过限额",
                        13: "声明的输出缺失或读取失败",
                    }.get(status, "导出失败")
                else:
                    exported = _decode(data, outputs)
            except Exception:  # noqa: BLE001 - preserve exit status on any export error
                error = "导出失败"
        return JobResult(
            code,
            out.decode(errors="replace"),
            err.decode(errors="replace"),
            exported,
            cut,
            error=error,
        )
