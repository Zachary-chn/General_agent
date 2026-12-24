"""Graph-private storage. A model can read a virtual path but cannot choose
where it is published. Only ordinary tools use the result store. Deep Agents
owns the history format, and P2 continues to own all delegation outputs.
"""

import hashlib
import json
import os
import re
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from threading import RLock
from uuid import uuid4

from deepagents.backends.protocol import (
    BackendProtocol,
    EditResult,
    FileDownloadResponse,
    WriteResult,
)
from langchain_core.messages import AIMessage, ToolMessage

from .files import MAX_FILE, safe

HISTORY = "/conversation_history/"
RESULTS = "/large_tool_results/"
_MANAGED = {
    "read_file",
    "read_output",
    "background_task",
    "delegate",
    "memory_search",
    "memory_write",
}
# The name binds the immutable digest to a particular dispatch. The next
# graph invocation may reuse a tool_call_id with entirely different content.
_RESULT_NAME = re.compile(r"[\da-f]{24}-([\da-f]{64})")
# BackendProtocol runs sync file operations in executor threads. The lock is
# shared by re-opened instances (one service process per data directory).
_LOCK = RLock()
_SPAN = ContextVar("history_span", default=None)


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _publish(path, data):
    tmp = path.with_name("." + uuid4().hex + ".tmp")
    try:
        with tmp.open("xb") as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


class HistoryBackend(BackendProtocol):
    """Deep Agents 0.7.49 downloads raw history and appends with a full edit.

    Reject generic SDK tool eviction, which would otherwise replace paging
    or delegation receipts with pointers lacking the original protocol.
    """

    def __init__(self, artifacts):
        self.artifacts = artifacts
        key = _json([artifacts.run_id, artifacts.root.parent.name, artifacts.root.name])
        self.session_id = "session_" + _sha(key.encode())[:32]

    @contextmanager
    def span(self, messages):
        """Carry source IDs through BackendProtocol's asyncio.to_thread calls."""
        token = _SPAN.set([msg.id for msg in messages])
        try:
            yield
        finally:
            _SPAN.reset(token)

    def _section(self, section):
        # SDK 0.7.49 generates a new timestamp on every retry. Tie the
        # archive receipt to source IDs and content in the same atomic file.
        ids = _SPAN.get()
        if ids is None:
            return section.encode(), None
        body = re.sub(r"\A## Summarized at [^\n]*\n\n", "", section)
        origin = _sha(_json([self.session_id, ids, _sha(body.encode())]).encode())
        marker = f"<!-- relay:{origin} -->\n\n".encode()
        return section.encode() + marker, marker

    def download_files(self, paths):
        replies = []
        for name in paths:
            try:
                with _LOCK:
                    raw = self.artifacts.history_path(name).read_bytes()
                replies.append(FileDownloadResponse(path=name, content=raw))
            except (OSError, ValueError):
                replies.append(FileDownloadResponse(path=name, error="file_not_found"))
        return replies

    def write(self, file_path, content):
        try:
            with _LOCK:
                path = self.artifacts.history_path(file_path)
                raw, marker = self._section(content)
                if not path.exists():
                    _publish(path, raw)
                else:
                    current = path.read_bytes()
                    if current != raw and not (marker and current.endswith(marker)):
                        return WriteResult(error="History already exists")
            return WriteResult(path=file_path)
        except (OSError, ValueError):
            return WriteResult(error="Private history write unavailable")

    def edit(self, file_path, old_string, new_string, replace_all=False):
        if replace_all or not old_string or not new_string.startswith(old_string):
            return EditResult(error="History is append-only")
        try:
            with _LOCK:
                path = self.artifacts.history_path(file_path)
                current = path.read_bytes()
                section, marker = self._section(new_string[len(old_string) :])
                if current == new_string.encode() or (
                    marker and current.endswith(marker)
                ):
                    return EditResult(path=file_path, occurrences=0)
                if current != old_string.encode():
                    return EditResult(error="History changed")
                _publish(path, current + section)
            return EditResult(path=file_path, occurrences=1)
        except (OSError, ValueError):
            return EditResult(error="Private history append unavailable")


class Artifacts:
    def __init__(self, history: Path, *, run_id: str, readable: bool):
        self.root = Path(history)
        # Thread + worker IDs and a full receipt digest can exceed MAX_PATH.
        # Keep the virtual reference unchanged. Do not resolve links here:
        # _path must still see and reject a symlink or junction.
        if os.name == "nt":
            absolute = os.path.abspath(self.root)
            if not absolute.startswith("\\\\?\\"):
                if absolute.startswith("\\\\"):
                    absolute = "UNC\\" + absolute[2:]
                self.root = Path("\\\\?\\" + absolute)
        self.run_id = run_id
        self.readable = readable
        self.backend = HistoryBackend(self)

    def _path(self, prefix, key):
        folder = self.root / prefix.strip("/")
        path = folder / safe(key)
        if any(p.is_symlink() or p.is_junction() for p in (self.root, folder, path)):
            raise ValueError("不允许链接")
        folder.mkdir(parents=True, exist_ok=True)
        if path.resolve().parent != self.root.resolve() / folder.name:
            raise ValueError("无效的私有文件路径")
        return path

    def history_path(self, name):
        if not name.startswith(HISTORY) or not name.endswith(".md"):
            raise ValueError("无效的历史记录请求")
        return self._path(HISTORY, name.removeprefix(HISTORY))

    def _result(self, name):
        key = name.removeprefix(RESULTS)
        match = _RESULT_NAME.fullmatch(key)
        if not name.startswith(RESULTS) or not match:
            raise ValueError("无效的工具结果引用")
        with self._path(RESULTS, key).open("rb") as stream:
            data = stream.read(MAX_FILE + 1)
        if len(data) > MAX_FILE or _sha(data) != match[1]:
            raise ValueError("工具结果校验失败")
        return data

    def verify(self, ref):
        if not self.readable:
            return False
        with _LOCK:
            data = self._result(ref["name"])
            return len(data) == ref["size"] and _sha(data) == ref["sha256"]

    def read(self, name, offset=0, length=4000):
        if not self.readable:
            raise ValueError("无权读取私有文件")
        if offset < 0 or not 1 <= length <= 8000:
            raise ValueError("分页参数无效")
        try:
            with _LOCK:
                if name.startswith(HISTORY):
                    # History can span many calls. Keep memory bounded and
                    # offsets consistent with the SDK's original UTF-8 text.
                    with self.history_path(name).open(
                        encoding="utf8", newline=""
                    ) as stream:
                        skip = offset
                        while skip:
                            chunk = stream.read(min(skip, 65536))
                            if not chunk:
                                break
                            skip -= len(chunk)
                        page = stream.read(length + 1)
                else:
                    page = self._result(name).decode()[offset : offset + length + 1]
        except OSError as exc:
            raise ValueError("私有文件不可用") from exc
        eof = len(page) <= length
        return _json(
            {
                "name": name,
                "offset": offset,
                "content": page[:length],
                "next_offset": None if eof else offset + length,
                "eof": eof,
            }
        )

    def project(self, result: ToolMessage, request, limit=6000) -> ToolMessage:
        """Bound one item's contribution to its batch; never mutate history."""
        call = request.tool_call
        if call["name"] in _MANAGED:
            return result
        last = next(
            (
                m
                for m in reversed(getattr(request, "state", {}).get("messages", []))
                if isinstance(m, AIMessage)
            ),
            None,
        )
        count = max(1, len(last.tool_calls)) if last else 1
        share = max(1, limit // count)
        # Do not trust tool-controlled additional_kwargs as a private receipt.
        extra = dict(result.additional_kwargs)
        extra.pop("relay_offload", None)
        result = result.model_copy(update={"additional_kwargs": extra})
        try:
            blocks = not isinstance(result.content, str)
            text = _json(result.content) if blocks else result.content
            if len(text) <= share:
                return result
            raw = text.encode()
            if not self.readable or len(raw) > MAX_FILE:
                raise ValueError("Result unavailable")
            dispatch = last.response_metadata.get("relay_dispatch") if last else None
            origin = _sha(_json([self.run_id, dispatch, call["id"]]).encode())[:24]
            digest = _sha(raw)
            key = f"{origin}-{digest}"
            with _LOCK:
                path = self._path(RESULTS, key)
                if not path.exists():
                    _publish(path, raw)
                elif self._result(RESULTS + key) != raw:
                    raise ValueError("Result conflict")
        except (OSError, ValueError, TypeError, RecursionError):
            # We have a definite tool return. Delivery failure is distinct
            # from an unknown side effect and never authorizes an automatic retry.
            return result.model_copy(
                update={
                    "content": "工具已返回，但完整结果不可用。请勿因此重复执行有副作用的操作。",
                    "status": "error",
                    "artifact": None,
                }
            )
        kind = "blocks" if blocks else "text"
        if not blocks and text.lstrip().startswith(("{", "[")):
            try:
                json.loads(text)
                kind = "json"
            except (ValueError, RecursionError):
                pass
        ref = {
            "name": RESULTS + key,
            "type": kind,
            "chars": len(text),
            "size": len(raw),
            "sha256": digest,
        }
        extra["relay_offload"] = ref
        preview = {
            "name": ref["name"],
            "type": kind,
            "chars": len(text),
            "read": "read_file(name, offset, length)",
        }
        span = min(256, max(0, (share - len(_json(preview)) - 32) // 2))
        if span and not blocks:
            preview.update(head=text[:span], tail=text[-span:])
            if len(_json(preview)) > share:
                del preview["head"], preview["tail"]
        return result.model_copy(
            update={
                "content": _json(preview),
                "additional_kwargs": extra,
                "artifact": None,
            }
        )

    def collect(self, *, referenced: set[str], before: float):
        """Offline sweep after graph retirement or a complete reference scan.

        The caller must include every reachable checkpoint, receipt and reader.
        No scheduled age-only deletion: a paused graph may live indefinitely.
        """
        removed = []
        with _LOCK:
            for prefix in (RESULTS, HISTORY):
                folder = self._path(prefix, "probe").parent
                for item in folder.iterdir():
                    key = item.name
                    if re.fullmatch(r"\.[a-f0-9]{32}\.tmp", key):
                        # Only unpublished staging files have this name.
                        if (
                            not item.is_symlink()
                            and item.is_file()
                            and item.stat().st_mtime < before
                        ):
                            item.unlink()
                        continue
                    if prefix == RESULTS and not _RESULT_NAME.fullmatch(key):
                        continue
                    if prefix == HISTORY and not re.fullmatch(
                        r"session_[a-f0-9]{32}\.md", key
                    ):
                        continue
                    name = prefix + key
                    if (
                        name not in referenced
                        and self._path(prefix, key).stat().st_mtime < before
                    ):
                        item.unlink()
                        removed.append(name)
        return removed
