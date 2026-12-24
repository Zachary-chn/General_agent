"""Owned Mem0 OSS instances. Providers and credentials come from the host."""

import asyncio
import inspect
import os
from contextlib import asynccontextmanager
from pathlib import Path


def build_mem0(config: dict, root: Path):
    """Keep embedded databases per project. Never load a model-provided config."""
    os.environ.setdefault("MEM0_TELEMETRY", "False")
    os.environ.setdefault("MEM0_DIR", str(root / "mem0"))
    from mem0 import AsyncMemory

    folder = root / "mem0"
    folder.mkdir(parents=True, exist_ok=True)
    options = dict(config)
    options.setdefault("history_db_path", str(folder / "history.sqlite"))
    vector = dict(options.get("vector_store") or {})
    if vector.get("provider", "qdrant") == "qdrant":
        settings = dict(vector.get("config") or {})
        if not any(settings.get(key) for key in ("host", "url", "client", "path")):
            settings["path"] = str(folder / "vectors")
        dims = (options.get("embedder") or {}).get("config", {}).get("embedding_dims")
        if dims:
            settings.setdefault("embedding_model_dims", dims)
        options["vector_store"] = {"provider": "qdrant", "config": settings}
    return AsyncMemory.from_config(options)


async def close_mem0(engine):
    # In mem0ai 2.2.1 AsyncMemory.close only closes SQLite. Explicitly
    # release the vector client (embedded Qdrant holds a directory lock).
    seen = set()
    for owner in [engine, engine.vector_store, engine.embedding_model, engine.llm]:
        client = owner if owner is engine else getattr(owner, "client", None)
        close = getattr(client, "close", None)
        if close is not None and id(client) not in seen:
            seen.add(id(client))
            result = await asyncio.to_thread(close)
            if inspect.isawaitable(result):
                await result


@asynccontextmanager
async def memory_engine(root: Path, enabled: bool, provided, config):
    if provided is not None and config is not None:
        raise ValueError("Specify only one of mem0 or mem0_config")
    if not enabled or provided is not None:
        yield provided if enabled else None
        return
    if config is None and (path := os.getenv("MEM0_CONFIG")):
        import json

        config = json.loads(Path(path).read_text(encoding="utf-8"))
    if config is None:
        yield None
        return

    creation = asyncio.create_task(asyncio.to_thread(build_mem0, config, root))
    try:
        engine = await asyncio.shield(creation)
    except asyncio.CancelledError:
        await close_mem0(await creation)
        raise
    try:
        yield engine
    finally:
        await close_mem0(engine)
