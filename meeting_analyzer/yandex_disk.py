import asyncio
import re
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import httpx

from .media import MAX_BYTES, SUFFIXES, VideoError

API = "https://cloud-api.yandex.net/v1/disk/public/resources"
PUBLIC_HOSTS = {"disk.yandex.ru", "disk.yandex.com", "yadi.sk"}
DOWNLOAD_DOMAINS = ("disk.yandex.ru", "disk.yandex.com", "disk.yandex.net")


class DiskUnavailable(Exception):
    pass


def public_key(value: str) -> str:
    try:
        url = urlsplit(value.strip())
    except ValueError:
        raise VideoError("Проверьте ссылку на Яндекс Диск.") from None
    if (
        len(value) > 2048 or url.scheme != "https" or url.netloc not in PUBLIC_HOSTS
        or not re.fullmatch(r"/[id]/[A-Za-z0-9_-]+/?", url.path)
    ):
        raise VideoError("Вставьте публичную HTTPS-ссылку на видео с Яндекс Диска.")
    return f"https://{url.netloc}{url.path.rstrip('/')}"


def download_url(value: str) -> str:
    try:
        url = urlsplit(value)
        host = url.hostname or ""
        if (
            url.scheme == "https" and url.netloc == host
            and (host == "mds.storage.yandex.net"
                 or any(host == domain or host.endswith("." + domain) for domain in DOWNLOAD_DOMAINS))
        ):
            return value
    except ValueError:
        pass
    raise DiskUnavailable("Яндекс Диск вернул неожиданный адрес скачивания.")


def check_status(response: httpx.Response) -> None:
    if response.status_code in {401, 403, 404, 410}:
        raise VideoError("Видео недоступно. Проверьте публичную ссылку и разрешение на скачивание.")
    response.raise_for_status()


async def download_video(key: str, target: Path) -> str:
    """Download a public Yandex Disk file to a caller-owned staging path."""
    try:
        async with asyncio.timeout(90), httpx.AsyncClient(
            timeout=httpx.Timeout(20, connect=10), follow_redirects=False
        ) as client:
            response = await client.get(API, params={"public_key": key, "fields": "name,size,type"})
            check_status(response)
            metadata = response.json()
            if metadata.get("type") != "file":
                raise VideoError("Нужна публичная ссылка на отдельное видео, а не на папку.")
            filename = str(metadata.get("name") or "").replace(chr(92), "/").rsplit("/", 1)[-1]
            if Path(filename).suffix.lower() not in SUFFIXES or len(filename) > 255:
                raise VideoError("По ссылке должен быть файл MP4 или WebM.")
            if isinstance(metadata.get("size"), int) and metadata["size"] > MAX_BYTES:
                raise VideoError("Размер записи превышает 100 МБ.")

            response = await client.get(API + "/download", params={"public_key": key})
            check_status(response)
            href = response.json().get("href")
            if not isinstance(href, str):
                raise DiskUnavailable("Яндекс Диск не выдал ссылку на скачивание.")

            for _ in range(5):
                async with client.stream("GET", download_url(href)) as response:
                    if response.is_redirect:
                        href = urljoin(href, response.headers["location"])
                        continue
                    check_status(response)
                    length = response.headers.get("content-length", "")
                    if length.isdecimal() and int(length) > MAX_BYTES:
                        raise VideoError("Размер записи превышает 100 МБ.")
                    size = 0
                    with target.open("xb") as file:
                        async for chunk in response.aiter_bytes(chunk_size=65536):
                            size += len(chunk)
                            if size > MAX_BYTES:
                                raise VideoError("Размер записи превышает 100 МБ.")
                            file.write(chunk)
                    if not size:
                        raise VideoError("Яндекс Диск вернул пустой файл.")
                    return filename
            raise DiskUnavailable("Яндекс Диск вернул слишком много перенаправлений.")
    except (TimeoutError, httpx.TimeoutException):
        raise DiskUnavailable("Яндекс Диск не ответил вовремя. Повторите импорт.") from None
    except (httpx.HTTPError, ImportError, KeyError, ValueError, AttributeError):
        raise DiskUnavailable("Не удалось скачать видео с Яндекс Диска. Проверьте соединение и ссылку.") from None
