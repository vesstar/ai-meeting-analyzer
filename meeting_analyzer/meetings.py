import hashlib
import json
import shutil
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from .cloud_speech import transcribe_cloud
from .media import MAX_BYTES, SUFFIXES, VideoError
from .pipeline import process_video
from .settings import ENGINES, MODELS
from .summary import SummaryError, generate_summary


@contextmanager
def lock_server(directory: Path):
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "server.lock").open("a+b") as lock_file:
        try:
            if sys.platform == "win32":
                import msvcrt

                lock_file.seek(0)
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError("Уже запущен сервер с этой папкой данных.") from exc
        yield


def video_digest(path):
    sha = hashlib.sha256()
    size = 0
    with path.open("rb") as file:
        while chunk := file.read(1024 * 1024):
            size += len(chunk)
            if size > MAX_BYTES:
                raise VideoError("Размер записи превышает 100 МБ.")
            sha.update(chunk)
    if not size:
        raise VideoError("Видеофайл пуст.")
    return sha.hexdigest()


def transcribe_video(path, engine, scratch):
    if engine == "openai":
        return transcribe_cloud(path, scratch_dir=scratch)
    if engine == "local":
        return process_video(path, scratch_dir=scratch), None
    raise ValueError("Unknown engine")


class Meetings:
    """Local job queue and repository for a single Lite server process."""

    def __init__(self, directory: Path):
        self.directory = directory
        self.scratch = directory / "media"
        self.scratch.mkdir(parents=True, exist_ok=True)
        with self.database() as db:
            db.execute("BEGIN IMMEDIATE")
            legacy = any(row["name"] == "model" for row in db.execute("PRAGMA table_info(meetings)"))
            if legacy:
                db.execute("ALTER TABLE meetings RENAME TO legacy_meetings")
            db.execute("""
                CREATE TABLE IF NOT EXISTS meetings (
                    id TEXT PRIMARY KEY, digest TEXT NOT NULL UNIQUE,
                    filename TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS meeting_results (
                    meeting_id TEXT NOT NULL REFERENCES meetings(id) ON DELETE CASCADE,
                    engine TEXT NOT NULL, model TEXT NOT NULL, status TEXT NOT NULL,
                    transcript TEXT, summary TEXT, error TEXT, transcription_cost TEXT,
                    PRIMARY KEY (meeting_id, engine)
                )
            """)
            if legacy:
                db.execute("""
                    INSERT INTO meetings (id, digest, filename, created_at)
                    SELECT id, digest, filename, created_at FROM legacy_meetings
                """)
                db.execute("""
                    INSERT INTO meeting_results
                        (meeting_id, engine, model, status, transcript, summary, error)
                    SELECT id, 'local', model, status, transcript, summary, error FROM legacy_meetings
                """)
                db.execute("DROP TABLE legacy_meetings")
            db.execute("""
                UPDATE meeting_results SET status = 'error',
                    error = 'Обработка прервана. Повторите загрузку или создание конспекта.'
                WHERE status = 'processing'
            """)
        # All files in this directory belong to the previous or current local server process.
        for path in self.scratch.iterdir():
            if path.is_dir() and not path.is_symlink() and path.name.startswith("audio-"):
                shutil.rmtree(path)
            elif path.is_file() and path.name.startswith("upload-"):
                path.unlink()
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="meeting")

    @contextmanager
    def database(self):
        db = sqlite3.connect(self.directory / "meetings.sqlite3", timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        try:
            with db:
                yield db
        finally:
            db.close()

    def close(self):
        self.worker.shutdown()

    def list(self):
        with self.database() as db:
            rows = db.execute("""
                SELECT m.id, m.filename, m.created_at,
                    CASE
                        WHEN MAX(r.status = 'processing') THEN 'processing'
                        WHEN MAX(r.status = 'ready') THEN 'ready'
                        ELSE 'error'
                    END AS status
                FROM meetings AS m JOIN meeting_results AS r ON r.meeting_id = m.id
                GROUP BY m.id ORDER BY m.created_at DESC, m.rowid DESC
            """)
            return [dict(row) for row in rows]

    def get(self, meeting_id):
        with self.database() as db:
            db.execute("BEGIN")
            meeting = db.execute(
                "SELECT id, filename, created_at FROM meetings WHERE id = ?", (meeting_id,)
            ).fetchone()
            if meeting is None:
                return None
            rows = db.execute("SELECT * FROM meeting_results WHERE meeting_id = ?", (meeting_id,))
            results = {}
            for row in rows:
                result = dict(row)
                del result["meeting_id"]
                for key in ("transcript", "summary", "transcription_cost"):
                    result[key] = json.loads(result[key]) if result[key] is not None else None
                results[result["engine"]] = result
        return {**dict(meeting), "results": results}

    def delete(self, meeting_id: str):
        with self.database() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute(
                "SELECT 1 FROM meeting_results WHERE meeting_id = ? AND status = 'processing'",
                (meeting_id,),
            ).fetchone():
                return "processing"
            deleted = db.execute("DELETE FROM meetings WHERE id = ?", (meeting_id,)).rowcount
            return "deleted" if deleted else "missing"

    def submit(self, path: Path, filename: str, model: str, engine="local", meeting_id=None):
        """Claim the unique staging path for an upload or download."""
        owned = False
        try:
            if engine not in ENGINES:
                raise VideoError("Выберите движок расшифровки.")
            if model not in MODELS:
                raise VideoError("Выберите одну из двух моделей для конспекта.")
            if Path(filename).suffix.lower() not in SUFFIXES:
                raise VideoError("Выберите один файл MP4 или WebM.")
            digest = video_digest(path)

            with self.database() as db:
                db.execute("BEGIN IMMEDIATE")
                meeting = db.execute("SELECT id FROM meetings WHERE digest = ?", (digest,)).fetchone()
                if meeting_id is not None and (meeting is None or meeting["id"] != meeting_id):
                    raise VideoError("Выберите исходный файл именно этой встречи.")
                if meeting is None:
                    meeting_id = uuid4().hex
                    db.execute(
                        "INSERT INTO meetings (id, digest, filename) VALUES (?, ?, ?)",
                        (meeting_id, digest, filename),
                    )
                else:
                    meeting_id = meeting["id"]

                result = db.execute(
                    "SELECT status, transcript FROM meeting_results WHERE meeting_id = ? AND engine = ?",
                    (meeting_id, engine),
                ).fetchone()
                if result and (result["status"] != "error" or result["transcript"] is not None):
                    return {"id": meeting_id, "status": result["status"], "duplicate": True}
                db.execute("""
                    INSERT INTO meeting_results (meeting_id, engine, model, status)
                    VALUES (?, ?, ?, 'processing')
                    ON CONFLICT(meeting_id, engine) DO UPDATE SET
                        model = excluded.model, status = excluded.status, error = NULL
                """, (meeting_id, engine, model))
            self.enqueue(meeting_id, engine, model, path)
            owned = True
            return {"id": meeting_id, "status": "processing", "duplicate": False}
        finally:
            if not owned:
                path.unlink(missing_ok=True)

    def retry_summary(self, meeting_id: str, model: str, engine="local"):
        if engine not in ENGINES or model not in MODELS:
            raise SummaryError("Выберите движок и модель для конспекта.")
        with self.database() as db:
            updated = db.execute("""
                UPDATE meeting_results SET model = ?, status = 'processing', error = NULL
                WHERE meeting_id = ? AND engine = ? AND status = 'error' AND transcript IS NOT NULL
            """, (model, meeting_id, engine)).rowcount
        if updated:
            self.enqueue(meeting_id, engine, model)
        return bool(updated)

    def enqueue(self, meeting_id, engine, model, path=None):
        try:
            self.worker.submit(self.run, meeting_id, engine, model, path)
        except RuntimeError:
            self.fail(meeting_id, engine, "Сервер завершает работу. Повторите после запуска.")
            raise

    def fail(self, meeting_id, engine, message):
        with self.database() as db:
            db.execute("""
                UPDATE meeting_results SET status = 'error', error = ?
                WHERE meeting_id = ? AND engine = ?
            """, (message, meeting_id, engine))

    def run(self, meeting_id, engine, model, path):
        try:
            if path is not None:
                try:
                    transcript, cost = transcribe_video(path, engine, self.scratch)
                    with self.database() as db:
                        db.execute("""
                            UPDATE meeting_results SET transcript = ?, transcription_cost = ?
                            WHERE meeting_id = ? AND engine = ?
                        """, (json.dumps(transcript, ensure_ascii=False),
                              json.dumps(cost) if cost is not None else None, meeting_id, engine))
                finally:
                    path.unlink(missing_ok=True)
            else:
                transcript = self.get(meeting_id)["results"][engine]["transcript"]
            summary = generate_summary(transcript, model)
            with self.database() as db:
                db.execute("""
                    UPDATE meeting_results SET summary = ?, status = 'ready'
                    WHERE meeting_id = ? AND engine = ?
                """, (json.dumps(summary, ensure_ascii=False), meeting_id, engine))
        except (VideoError, SummaryError) as exc:
            self.fail(meeting_id, engine, str(exc))
        except Exception:
            self.fail(meeting_id, engine, "Сбой обработки. Проверьте зависимости, модели и свободное место, затем повторите.")
