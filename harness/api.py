import asyncio
import json
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Header, HTTPException, UploadFile
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from .files import MAX_FILE
from .service import open_service
from .store import ACTIVE, Conflict


class Thread(BaseModel):
    title: str = Field(min_length=1, max_length=100)


class Input(BaseModel):
    prompt: str = Field(min_length=1, max_length=32000)


@asynccontextmanager
async def lifespan(app):
    async with open_service() as service:
        app.state.service = service
        yield


app = FastAPI(lifespan=lifespan)


def service():
    return app.state.service


@app.exception_handler(KeyError)
@app.exception_handler(Conflict)
@app.exception_handler(ValueError)
async def error(request, exc):
    status = (
        404 if isinstance(exc, KeyError) else 409 if isinstance(exc, Conflict) else 400
    )
    return JSONResponse(
        {"detail": "记录不存在" if status == 404 else str(exc)}, status_code=status
    )


@app.get("/metrics")
async def metrics():
    return {
        "model": os.getenv("MODEL", "offline"),
        "active": len(service().tasks),
        "children": service().runtime.scheduler.count,
        "runs": service().store.all(
            "SELECT status,count(*) AS n FROM runs GROUP BY status"
        ),
    }


@app.get("/threads")
async def threads():
    return service().store.all("SELECT * FROM threads ORDER BY created DESC")


@app.post("/threads")
async def create(body: Thread):
    return service().store.thread(body.title)


@app.get("/threads/{tid}/runs")
async def history(tid: str):
    return service().store.history(tid)


@app.post("/threads/{tid}/runs", status_code=202)
async def start(tid: str, body: Input):
    return service().submit(tid, body.prompt)


@app.get("/runs/{rid}")
async def get_run(rid: str):
    return service().store.get("runs", rid)


@app.post("/runs/{rid}/cancel")
async def cancel(rid: str):
    return await service().cancel(rid)


@app.post("/runs/{rid}/resume", status_code=202)
async def resume(rid: str):
    return service().submit((await get_run(rid))["thread"], resume=rid)


@app.get("/runs/{rid}/events")
async def events(rid: str, after: int = 0, last_event_id: int = Header(0)):
    await get_run(rid)

    async def stream(cursor):
        ticks = 0
        while True:
            rows = service().store.events(rid, cursor)
            done = (await get_run(rid))["status"] not in ACTIVE
            for event in rows:
                cursor = event["seq"]
                yield f"id: {cursor}\ndata: {json.dumps(event, ensure_ascii=False)}\n\n"
            if done:
                yield "event: end\ndata: {}\n\n"
                break
            if ticks % 40 == 39:
                yield ": keep-alive\n\n"
            ticks += 1
            await asyncio.sleep(0.25)

    return StreamingResponse(
        stream(max(after, last_event_id)),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/threads/{tid}/files")
async def files(tid: str):
    return service().workspace(tid).names()


@app.post("/threads/{tid}/files")
async def upload(tid: str, file: UploadFile):
    data = await file.read(MAX_FILE + 1)
    ws = service().workspace(tid)
    if ws.path(file.filename).exists():
        raise Conflict("文件已存在，请重命名")
    return ws.write(file.filename, data)


@app.get("/threads/{tid}/files/{name}")
async def download(tid: str, name: str):
    path = service().workspace(tid).path(name)
    if not path.is_file():
        raise HTTPException(404)
    return FileResponse(path, filename=name, media_type="application/octet-stream")
