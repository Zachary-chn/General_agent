import hashlib
import os
import re
from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar
from fnmatch import fnmatchcase
from io import StringIO
from pathlib import Path
from uuid import uuid4

MAX_FILE = 2_000_000
_EXPECTED_EDIT = ContextVar("expected_edit")
_SNIPPET = 240


def safe(name):
    if (
        not re.fullmatch(r"[\w-][\w. -]{0,119}", name)
        or name.endswith((" ", "."))
        or re.match(r"^(con|prn|aux|nul|com\d|lpt\d)(\.|$)", name, re.IGNORECASE)
    ):
        raise ValueError("文件名必须为单层普通文件")
    return name


class Workspace:
    def __init__(self, root: Path, skills: Path):
        self.root = root
        root.mkdir(exist_ok=True, parents=True)
        self.skills = skills.resolve()

    def path(self, name):
        p = self.root / safe(name)
        if p.is_symlink() or p.resolve().parent != self.root.resolve():
            raise ValueError("不允许链接")
        return p

    def names(self):
        return sorted(
            p.name
            for p in self.root.iterdir()
            if p.is_file() and not p.is_symlink() and not p.name.startswith(".")
        )

    def write(self, name, data):
        p = self.path(name)
        if len(data) > MAX_FILE:
            raise ValueError("文件超过 2 MB")
        tmp = p.with_name("." + uuid4().hex)
        try:
            tmp.write_bytes(data)
            os.replace(tmp, p)
        finally:
            tmp.unlink(missing_ok=True)
        return name

    def read(self, name, offset=0, length=4000):
        if offset < 0 or not 1 <= length <= 8000:
            raise ValueError("分页参数无效")
        p = self.path(name)
        return p.read_text(encoding="utf8")[offset : offset + length]


def matching_names(ws, pattern="*"):
    """Filter the branch's existing flat view. Never interpret a glob as a path."""
    if (
        not isinstance(pattern, str)
        or not 1 <= len(pattern) <= 256
        or pattern in {".", ".."}
        or any(c in pattern for c in ("/", "\\", "\0"))
    ):
        raise ValueError("请提供单层文件名模式")
    return [name for name in ws.names() if fnmatchcase(name, pattern)]


def grep_lines(ws, query, pattern="*", limit=50, ignore_case=False, context_lines=0):
    if not query or "\r" in query or "\n" in query or not 1 <= limit <= 100:
        raise ValueError("请提供非空单行文本，limit 为 1 至 100")
    if not 0 <= context_lines <= 3:
        raise ValueError("context_lines 为 0 至 3")
    matcher = re.compile(re.escape(query), re.IGNORECASE) if ignore_case else None
    rows = []
    remaining = limit
    for name in matching_names(ws, pattern):
        data = ws.path(name).read_bytes()
        if b"\0" in data:
            continue
        try:
            text = data.decode("utf8")
        except UnicodeDecodeError:
            continue
        if not matcher and query not in text:
            continue
        # Only queue lines not already emitted by a preceding match.
        before = deque(maxlen=context_lines)
        after = 0
        for number, line in enumerate(StringIO(text, newline=None), 1):
            if matcher:
                match = matcher.search(line)
                position = match.start() if match else -1
            else:
                position = line.find(query)
            line = line.removesuffix("\n")
            if position < 0:
                if context_lines:
                    context = {
                        "name": name,
                        "line": number,
                        "text": line[:_SNIPPET],
                        "is_match": False,
                    }
                    if after:
                        rows.append(context)
                        after -= 1
                        if not after and not remaining:
                            return rows
                    else:
                        before.append(context)
                continue
            if not remaining:
                return rows
            center = position + len(query) // 2
            start = max(0, min(center - _SNIPPET // 2, len(line) - _SNIPPET))
            hit = {"name": name, "line": number, "text": line[start : start + _SNIPPET]}
            if context_lines:
                rows.extend(before)
                before.clear()
                hit["is_match"] = True
                after = context_lines
            rows.append(hit)
            remaining -= 1
            if not remaining and not after:
                return rows
        if not remaining:
            break
    return rows


def _lf(text):
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _original_offset(text, offset):
    """Map a read_file character offset to the original text before LF folding."""
    for match in re.finditer("\r\n", text):
        if match.start() >= offset:
            break
        offset += 1
    return offset


def prepare_edit(ws, name, old_string, new_string) -> bytes:
    """Calculate exactly the bytes used by both P1 reconciliation and publication."""
    if (
        not isinstance(old_string, str)
        or not old_string
        or not isinstance(new_string, str)
    ):
        raise ValueError("请提供非空的 old_string 和替换文本 new_string")
    text = ws.path(name).read_bytes().decode("utf8")
    if "\0" in text or "\0" in new_string:
        raise ValueError("仅支持编辑 UTF-8 文本文件")
    source, old = _lf(text), _lf(old_string)
    start = source.find(old)
    if start < 0:
        raise ValueError("未找到原文，请重新读取文件")
    if source.find(old, start + 1) >= 0:
        raise ValueError("原文不唯一，请补充上下文")
    end = _original_offset(text, start + len(old))
    start = _original_offset(text, start)
    # Only inserted line breaks inherit a local style. All surrounding bytes stay put.
    newline = re.search(r"\r\n?|\n", text[start:]) or re.search(r"\r\n?|\n", text)
    replacement = _lf(new_string).replace("\n", newline[0] if newline else "\n")
    data = (text[:start] + replacement + text[end:]).encode()
    if len(data) > MAX_FILE:
        raise ValueError("文件超过 2 MB")
    return data


@contextmanager
def bind_edit(expected_sha: str | None):
    token = _EXPECTED_EDIT.set(expected_sha)
    try:
        yield
    finally:
        _EXPECTED_EDIT.reset(token)


def apply_edit(ws, name, old_string, new_string):
    data = prepare_edit(ws, name, old_string, new_string)
    actual = hashlib.sha256(data).hexdigest()
    # Standalone tool calls have no operation record. A bound None fails closed.
    if _EXPECTED_EDIT.get(actual) != actual:
        raise ValueError("文件版本已变化或无法确认，请重新读取后编辑")
    return ws.write(name, data)
