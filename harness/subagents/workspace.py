import hashlib
import os
import shutil
import tempfile
from pathlib import Path

from ..files import Workspace

MAX_INPUT_BYTES = 8_000_000


def input_versions(workspace, calls, limit):
    """Pin the bytes seen at model dispatch, before tools can mutate any input."""
    versions = {}
    remaining = MAX_INPUT_BYTES * limit
    for call in [c for c in calls if c["name"] == "delegate"][:limit]:
        requested = call["args"].get("files")
        if not isinstance(requested, list) or len(requested) > 64:
            continue
        for name in requested:
            if not isinstance(name, str) or name in versions:
                continue
            versions[name] = None
            try:
                path = workspace.path(name)
                if path.stat().st_size > min(remaining, MAX_INPUT_BYTES):
                    continue
                data = path.read_bytes()
            except (OSError, ValueError):
                continue
            versions[name] = hashlib.sha256(data).hexdigest()
            remaining -= len(data)
    return versions


class TaskSpace(Workspace):
    """Inputs are captured once. Only task-local outputs are mutable."""

    def __init__(
        self,
        root: Path,
        parent: Workspace,
        files: tuple[str, ...],
        *,
        resuming: bool,
        versions: dict,
        on_write=None,
    ):
        self.on_write = on_write
        super().__init__(root / "outputs", parent.skills)
        self.output_store = Workspace(self.root, self.skills)
        dest = root / "inputs"
        if not dest.exists():
            if resuming:
                raise ValueError("Missing inputs for resumed task")
            tmp = Path(tempfile.mkdtemp(dir=root))
            try:
                stage = Workspace(tmp, parent.skills)
                size = 0
                for name in files:
                    source = parent.path(name)
                    size += source.stat().st_size
                    if size > MAX_INPUT_BYTES:
                        raise ValueError("Snapshot exceeds 8 MB")
                    if stage.path(name).exists():
                        raise ValueError("Ambiguous input name")
                    data = source.read_bytes()
                    if hashlib.sha256(data).hexdigest() != versions.get(name):
                        raise ValueError("Input changed after dispatch")
                    stage.write(name, data)
                os.replace(tmp, dest)
            finally:
                if tmp.exists():
                    shutil.rmtree(tmp)
        self.inputs = Workspace(dest, parent.skills)
        if resuming:
            for name in files:
                if hashlib.sha256(
                    self.inputs.path(name).read_bytes()
                ).hexdigest() != versions.get(name):
                    raise ValueError("Changed worker input")

    def path(self, name):
        output = super().path(name)
        return output if output.exists() else self.inputs.path(name)

    def write(self, name, data):
        # Do not dispatch through the merged read view for writes.
        written = self.output_store.write(name, data)
        if self.on_write:
            self.on_write(self.outputs())
        return written

    def names(self):
        # The output shadows its input, including case aliases on Windows.
        visible = {os.path.normcase(name): name for name in self.inputs.names()}
        visible.update((os.path.normcase(name), name) for name in super().names())
        return sorted(visible.values())

    def outputs(self):
        return tuple(super().names())


def read_artifact(root, ledger, run, ident, name=None, offset=0, length=4000):
    row = ledger.get(ident)
    if row["run"] != run or row["status"] not in {"succeeded", "failed", "timeout"}:
        raise KeyError(ident)
    if name is None:
        if offset < 0 or not 1 <= length <= 8000:
            raise ValueError("Invalid page")
        return (row["result"] or "")[offset : offset + length]
    if name not in row["artifacts"]:
        raise KeyError(name)
    return Workspace(root / "workers" / row["id"] / "outputs", root).read(
        name, offset, length
    )
