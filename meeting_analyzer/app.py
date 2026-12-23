from contextlib import asynccontextmanager
from pathlib import Path
from uuid import uuid4

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .media import MAX_BYTES, SUFFIXES, VideoError
from .meetings import Meetings, lock_server
from .settings import ENGINES, MODELS, ROOT, load_environment
from .summary import SummaryError
from .yandex_disk import DiskUnavailable, download_video, public_key


@asynccontextmanager
async def lifespan(app):
    load_environment()
    directory = ROOT / ".work"
    with lock_server(directory):
        app.state.meetings = Meetings(directory)
        try:
            yield
        finally:
            await run_in_threadpool(app.state.meetings.close)


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1", "[::1]"])


@app.get("/")
def home():
    return FileResponse(Path(__file__).with_name("index.html"))


@app.get("/api/meetings")
def list_meetings(request: Request):
    return request.app.state.meetings.list()


@app.get("/api/meetings/{meeting_id}")
def get_meeting(request: Request, meeting_id: str):
    result = request.app.state.meetings.get(meeting_id)
    if result is None:
        raise HTTPException(404, "Встреча не найдена.")
    return result


@app.delete("/api/meetings/{meeting_id}")
def delete_meeting(request: Request, meeting_id: str):
    result = request.app.state.meetings.delete(meeting_id)
    if result == "missing":
        raise HTTPException(404, "Встреча не найдена.")
    if result == "processing":
        raise HTTPException(409, "Дождитесь завершения обработки встречи.")
    return {"id": meeting_id}


@app.post("/api/meetings", status_code=202)
async def upload(
    request: Request, filename: str, model: str, engine: str = "local",
    meeting_id: str | None = None, content_type: str = Header(default="")
):
    if content_type != "application/octet-stream":
        raise HTTPException(415, "Отправьте один файл MP4 или WebM.")
    filename = filename.replace("\\", "/").rsplit("/", 1)[-1]
    suffix = Path(filename).suffix.lower()
    if suffix not in SUFFIXES or len(filename) > 255:
        raise HTTPException(400, "Выберите один файл MP4 или WebM.")
    if model not in MODELS:
        raise HTTPException(400, "Выберите одну из двух моделей для конспекта.")
    if engine not in ENGINES:
        raise HTTPException(400, "Выберите движок расшифровки.")
    length = request.headers.get("content-length")
    if length and length.isdecimal() and int(length) > MAX_BYTES:
        raise HTTPException(413, "Размер записи превышает 100 МБ.")

    meetings = request.app.state.meetings
    path = meetings.scratch / f"upload-{uuid4().hex}{suffix}"
    handed_off = False
    try:
        size = 0
        with path.open("xb") as file:
            async for chunk in request.stream():
                size += len(chunk)
                if size > MAX_BYTES:
                    raise HTTPException(413, "Размер записи превышает 100 МБ.")
                file.write(chunk)
        handed_off = True
        return await run_in_threadpool(meetings.submit, path, filename, model, engine, meeting_id)
    except VideoError as exc:
        raise HTTPException(400, str(exc)) from exc
    except OSError as exc:
        raise HTTPException(503, "Не удалось записать видео. Проверьте свободное место и повторите.") from exc
    finally:
        if not handed_off:
            path.unlink(missing_ok=True)


class DiskImport(BaseModel):
    url: str
    model: str
    engine: str = "local"


@app.post("/api/meetings/yandex-disk", status_code=202)
async def import_yandex_disk(request: Request, item: DiskImport):
    if item.model not in MODELS or item.engine not in ENGINES:
        raise HTTPException(400, "Выберите движок расшифровки и модель конспекта.")

    meetings = request.app.state.meetings
    path = meetings.scratch / f"upload-{uuid4().hex}"
    handed_off = False
    try:
        filename = await download_video(public_key(item.url), path)
        handed_off = True
        return await run_in_threadpool(meetings.submit, path, filename, item.model, item.engine)
    except VideoError as exc:
        raise HTTPException(400, str(exc)) from exc
    except DiskUnavailable as exc:
        raise HTTPException(502, str(exc)) from exc
    except OSError as exc:
        raise HTTPException(503, "Не удалось записать видео. Проверьте свободное место и повторите.") from exc
    finally:
        if not handed_off:
            path.unlink(missing_ok=True)


class RetryRequest(BaseModel):
    model: str
    engine: str = "local"


@app.post("/api/meetings/{meeting_id}/summary", status_code=202)
def retry_summary(request: Request, meeting_id: str, retry: RetryRequest):
    if request.headers.get("content-type", "").split(";", 1)[0].strip() != "application/json":
        raise HTTPException(415, "Неверный формат запроса.")
    try:
        updated = request.app.state.meetings.retry_summary(meeting_id, retry.model, retry.engine)
    except SummaryError as exc:
        raise HTTPException(400, str(exc)) from exc
    if not updated:
        raise HTTPException(409, "Конспект сейчас нельзя запустить повторно. Обновите список встреч.")
    return {"id": meeting_id}
