"""One local consumer per Supabase project. No inbound network listener."""
import argparse
import asyncio
import re
import shutil
import time
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread

import httpx

from .check_supabase import check, supabase_client
from .media import SUFFIXES, VideoError
from .meetings import lock_server, transcribe_video, video_digest
from .settings import ROOT
from .summary import SummaryError, generate_summary
from .yandex_disk import DiskUnavailable, download_video, public_key

WORK = ROOT / ".work" / "worker"
BUCKET = "/storage/v1/object/meeting-uploads/"
ACTIVE = "in.(downloading,transcribing,summarizing)"
CONTENT_PATH = re.compile(r"([0-9a-f]{64})-(local|openai)\.(mp4|webm)")
LEGACY_PATH = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}\.(mp4|webm)")


def rest(client, method, resource, filters=None, data=None, prefer="return=representation"):
    response = client.request(method, "/rest/v1/" + resource, params=filters, json=data,
                              headers={"Prefer": prefer})
    response.raise_for_status()
    return response.json() if response.content else []


def heartbeat(client):
    rest(client, "POST", "meeting_worker",
         data={"id": True, "last_seen_at": datetime.now(timezone.utc).isoformat()},
         prefer="resolution=merge-duplicates,return=minimal")


def pulse(client, stop):
    while not stop.wait(20):
        try:
            heartbeat(client)
        except httpx.HTTPError:
            print("Не удалось обновить время связи с Supabase.", flush=True)


def upload_path(job):
    # Older uploads use a job UUID. New ones are keyed by file contents and engine.
    suffix = Path(job["filename"] or "").suffix.lower()
    path = job["storage_path"] or ""
    match = CONTENT_PATH.fullmatch(path)
    if match and match[2] == job["engine"] and suffix == "." + match[3]:
        return path
    if suffix not in SUFFIXES or path != job["id"] + suffix:
        raise VideoError("Некорректный путь загрузки. Выберите файл повторно.")
    return job["storage_path"]


def download(client, job, folder):
    target = folder / "video"
    if job["source"] == "yandex":
        name = asyncio.run(download_video(public_key(job["yandex_url"]), target))
    else:
        name = job["filename"]
        with client.stream("GET", BUCKET + upload_path(job)) as response:
            response.raise_for_status()
            with target.open("xb") as out:
                for chunk in response.iter_bytes(65536):
                    if out.tell() + len(chunk) > 50_000_000:
                        raise VideoError("Размер ручной загрузки превышает 50 МБ.")
                    out.write(chunk)
    return name, target.rename(target.with_suffix(Path(name).suffix.lower()))


def update_job(client, job, **changes):
    rows = rest(client, "PATCH", "meeting_jobs", {"id": "eq." + job["id"]}, changes)
    if not rows:
        raise VideoError("Задание удалено.")
    job.update(changes)


def cleanup_upload(client, job):
    if job["storage_path"]:
        response = client.delete(BUCKET + upload_path(job))
        absent = (response.status_code == 400 and
                  response.headers.get("content-type", "").startswith("application/json") and
                  response.json().get("code") == "NoSuchKey")
        if not absent:
            response.raise_for_status()
        update_job(client, job, storage_path=None)


def result_key(job):
    return {"meeting_id": "eq." + job["meeting_id"], "engine": "eq." + job["engine"]}


def reserve(client, job, digest, filename):
    # Unique indexes arbitrate identical content, even across sources.
    rest(client, "POST", "meetings", {"on_conflict": "digest"},
         {"digest": digest, "filename": filename, "source": job["source"]},
         "resolution=ignore-duplicates,return=minimal")
    meeting = rest(client, "GET", "meetings", {"digest": "eq." + digest, "select": "id"})[0]
    update_job(client, job, meeting_id=meeting["id"], filename=filename, yandex_url=None)
    values = dict(model=job["model"], status="processing", error=None)
    inserted = rest(client, "POST", "meeting_results",
                    data=dict(meeting_id=meeting["id"], engine=job["engine"], **values),
                    prefer="resolution=ignore-duplicates,return=representation")
    if inserted:
        return inserted[0]
    retry = rest(client, "PATCH", "meeting_results",
                 {**result_key(job), "status": "eq.error"}, values)
    if retry:
        return retry[0]
    update_job(client, job, status="duplicate")
    return None


def save_result(client, job, **values):
    filters = {**result_key(job), "status": "eq.processing", "select": "meeting_id"}
    if not rest(client, "PATCH", "meeting_results", filters, values):
        raise VideoError("Обработка этой встречи уже завершена или отменена.")


def fail(client, job, message):
    if job["meeting_id"]:
        rest(client, "PATCH", "meeting_results",
             {**result_key(job), "status": "eq.processing"},
             {"status": "error", "error": message}, "return=minimal")
    update_job(client, job, status="error", error=message, yandex_url=None)


def summarize(client, job, transcript):
    summary = generate_summary(transcript, job["model"])
    save_result(client, job, status="ready", summary=summary)


def retry_summary(client):
    # Only check while idle, after recovery. A retry reuses the stored transcript.
    rows = rest(client, "GET", "meeting_results", {
        "status": "eq.processing", "transcript": "not.is.null", "limit": 1,
        "select": "meeting_id,model,engine,transcript",
    })
    if not rows:
        return
    result = rows[0]
    try:
        summarize(client, result, result["transcript"])
    except Exception as exc:
        error = str(exc) if isinstance(exc, SummaryError) else "Не удалось повторить конспект."
        save_result(client, result, status="error", error=error)


def process(client, job, root):
    try:
        with TemporaryDirectory(dir=root, prefix="job-") as scratch:
            folder = Path(scratch)
            name, path = download(client, job, folder)
            digest = video_digest(path)
            match = CONTENT_PATH.fullmatch(job["storage_path"] or "")
            if match and match[1] != digest:
                raise VideoError("Содержимое файла не совпало с отправленным. Повторите загрузку.")
            # Keep the queue key until the result has been reserved.
            result = reserve(client, job, digest, name)
            try:
                cleanup_upload(client, job)
            except httpx.HTTPError:
                print("Очистка Storage отложена.", flush=True)
            if result is None:
                return
            transcript = result["transcript"]
            if transcript is None:
                update_job(client, job, status="transcribing")
                transcript, cost = transcribe_video(path, job["engine"], folder)
                save_result(client, job, transcript=transcript, transcription_cost=cost)
        update_job(client, job, status="summarizing")
        summarize(client, job, transcript)
        update_job(client, job, status="ready")
    except (VideoError, SummaryError, DiskUnavailable) as exc:
        message = str(exc)
        if job["source"] == "yandex" and job["status"] == "downloading":
            message += " Можно скачать видео и загрузить его вручную."
        fail(client, job, message)
    except Exception as exc:
        print("Ошибка обработки:", type(exc).__name__, flush=True)
        fail(client, job, "Сбой обработки. Проверьте соединение и повторите загрузку.")


def recover(client):
    # Single worker only. Never replay an interrupted paid request.
    for job in rest(client, "GET", "meeting_jobs", {"status": ACTIVE}):
        if job["meeting_id"] and rest(client, "GET", "meeting_results",
                                     {**result_key(job), "status": "eq.ready", "select": "meeting_id"}):
            update_job(client, job, status="ready")
        else:
            fail(client, job, "Работа прервана. Повторите загрузку.")


def clean_pending(client):
    for job in rest(client, "GET", "meeting_jobs",
                    {"status": "in.(error,ready,duplicate)", "storage_path": "not.is.null"}):
        try:
            cleanup_upload(client, job)
        except (VideoError, httpx.HTTPError):
            print("Не удалось удалить файл из Storage. Проверьте meeting-uploads.", flush=True)


def clean_abandoned(client):
    """A tab can close after uploading but before creating the queue entry."""
    offset = 0
    cutoff = time.time() - 3 * 3600
    while True:
        page = client.post("/storage/v1/object/list/meeting-uploads", json={
            "prefix": "", "limit": 100, "offset": offset,
            "sortBy": {"column": "name", "order": "asc"},
        }).raise_for_status().json()
        offset += len(page)
        for item in page:
            path = item["name"]
            if not (LEGACY_PATH.fullmatch(path) or CONTENT_PATH.fullmatch(path)):
                continue
            if not item.get("created_at"):
                continue
            created = datetime.fromisoformat(item["created_at"].replace("Z", "+00:00"))
            if not created.tzinfo or created.timestamp() >= cutoff:
                continue
            if not rest(client, "GET", "meeting_jobs", {"storage_path": "eq." + path, "select": "id"}):
                client.delete(BUCKET + path).raise_for_status()
                offset -= 1
        if len(page) < 100:
            return


def run(client):
    for folder in WORK.glob("job-*"):
        if folder.is_dir() and not folder.is_symlink() and folder.resolve().parent == WORK.resolve():
            shutil.rmtree(folder)
    stop = Event()
    thread = Thread(target=pulse, args=(client, stop))
    thread.start()
    reconnect = True
    next_cleanup = 0
    next_sweep = 0
    try:
        while True:
            try:
                if reconnect:
                    recover(client)
                    reconnect = False
                    print("Воркер подключён. Ожидаю задания. Остановка — Ctrl+C.", flush=True)
                if time.monotonic() >= next_cleanup:
                    clean_pending(client)
                    next_cleanup = time.monotonic() + 60
                if time.monotonic() >= next_sweep:
                    next_sweep = time.monotonic() + 1800
                    try:
                        clean_abandoned(client)
                    except (httpx.HTTPError, ValueError, KeyError, TypeError):
                        print("Не удалось проверить незавершённые загрузки.", flush=True)
                jobs = rest(client, "POST", "rpc/claim_meeting_job", data={})
                if jobs:
                    job = jobs[0]
                    print("Получено задание", job["id"], flush=True)
                    process(client, job, WORK)
                    print("Статус:", job["status"], flush=True)
                    if job["status"] == "error":
                        clean_pending(client)
                else:
                    retry_summary(client)
                    time.sleep(5)
            except httpx.HTTPError as exc:
                reconnect = True
                print("Нет связи с Supabase:", type(exc).__name__, "Повтор через 10 с.", flush=True)
                time.sleep(10)
    finally:
        stop.set()
        thread.join()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true", help="Проверить доступ без получения заданий")
    args = parser.parse_args()
    WORK.mkdir(parents=True, exist_ok=True)
    try:
        with lock_server(WORK), supabase_client() as client:
            check(client)
            heartbeat(client)
            if args.check:
                print("Время связи записано. Задания не запускались.")
                return
            run(client)
    except KeyboardInterrupt:
        print("Воркер остановлен.")
    except (RuntimeError, httpx.HTTPError) as exc:
        raise SystemExit(f"Не удалось запустить воркер ({type(exc).__name__}). "
                         "Проверьте подключение и нет ли второго процесса.") from None


if __name__ == "__main__":
    main()
