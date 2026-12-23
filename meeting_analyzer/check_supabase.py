"""Read-only preflight for the Pro worker."""
import os
import re

import httpx

from .settings import load_environment


def check(client: httpx.Client):
    for table, columns in (
        ("meetings", "id,digest,filename,source,created_at"),
        ("meeting_results", "meeting_id,engine,model,status,transcript,summary,error,transcription_cost"),
        ("meeting_jobs", "id,status,source,storage_path,yandex_url,started_at"),
        ("meeting_worker", "id,last_seen_at"),
    ):
        response = client.get(f"/rest/v1/{table}", params={"select": columns, "limit": 0})
        if response.raise_for_status().json() != []:
            raise ValueError
        print(f"OK  {table}")

    bucket = client.get("/storage/v1/bucket/meeting-uploads").raise_for_status().json()
    if not isinstance(bucket, dict) or not (
        bucket.get("id") == "meeting-uploads" and bucket.get("public") is False
        and str(bucket.get("file_size_limit")) == "50000000"
        and sorted(bucket.get("allowed_mime_types") or []) == ["video/mp4", "video/webm"]
    ):
        raise SystemExit("Проверьте приватность, размер и форматы файлов в meeting-uploads.")
    print("OK  meeting-uploads (закрытое, 50 МБ, MP4/WebM)")


def supabase_client():
    load_environment()
    url = os.getenv("SUPABASE_URL", "").strip().rstrip("/")
    key = os.getenv("SUPABASE_SECRET_KEY", "").strip()
    if not re.fullmatch(r"https://[a-z0-9-]+\.supabase\.co", url):
        raise SystemExit("Укажите SUPABASE_URL в .env.local в формате https://<проект>.supabase.co")
    if not key.startswith("sb_secret_") or not key.isascii() or not key.isprintable() or " " in key:
        raise SystemExit("Проверьте SUPABASE_SECRET_KEY в .env.local. Нужен ключ sb_secret_…")
    return httpx.Client(base_url=url, headers={"apikey": key}, timeout=20)


def main():
    try:
        with supabase_client() as client:
            check(client)
    except httpx.HTTPStatusError as exc:
        code = exc.response.status_code
        hint = {
            401: "Проверьте ключ и адрес проекта.",
            403: "Проверьте права доступа к ресурсу.",
            404: "Проверьте Data API, таблицы и хранилище проекта.",
        }.get(code, "Проверьте схему и доступность проекта.")
        raise SystemExit(f"HTTP {code} {exc.request.url.path}. {hint}") from None
    except httpx.RequestError:
        raise SystemExit("Нет соединения с Supabase. Проверьте адрес проекта и сеть.") from None
    except (TypeError, ValueError):
        raise SystemExit("Неожиданный ответ Supabase. Проверьте настройки проекта.") from None
    print("Проверка Supabase пройдена.")


if __name__ == "__main__":
    main()
