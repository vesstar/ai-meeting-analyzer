import unittest
from datetime import datetime, timezone
from uuid import uuid4

import httpx

from meeting_analyzer.worker import BUCKET, clean_abandoned, upload_path, VideoError


class CleanupTests(unittest.TestCase):
    def test_upload_path_matches_engine_and_extension(self):
        path = "a" * 64 + "-local.mp4"
        job = dict(id=str(uuid4()), engine="local", filename="renamed.MP4", storage_path=path)
        self.assertEqual(upload_path(job), path)
        self.assertEqual(upload_path(dict(job, storage_path=job["id"]+".mp4")), job["id"]+".mp4")
        for invalid in [dict(job, engine="openai"), dict(job, filename="video.webm")]:
            with self.assertRaises(VideoError):
                upload_path(invalid)

    def test_only_expired_unclaimed_uploads_are_removed(self):
        stale = "2020-01-01T00:00:00Z"
        recent = datetime.now(timezone.utc).isoformat()
        orphan = f"{uuid4()}.mp4"
        queued = "a" * 64 + "-openai.webm"
        abandoned = "b" * 64 + "-local.mp4"
        items = [
            {"name": orphan, "created_at": stale},
            {"name": abandoned, "created_at": stale},
            {"name": queued, "created_at": stale},
            {"name": f"{uuid4()}.mp4", "created_at": recent},
            {"name": "private.mp4", "created_at": stale},
        ]
        removed = []

        def respond(req):
            if req.method == "POST":
                return httpx.Response(200, json=items)
            if req.method == "GET":
                match = req.url.params["storage_path"] == "eq." + queued
                return httpx.Response(200, json=[{"id": "job"}] if match else [])
            self.assertEqual(req.method, "DELETE")
            removed.append(req.url.path)
            return httpx.Response(200)

        with httpx.Client(base_url="https://test.invalid", transport=httpx.MockTransport(respond)) as client:
            clean_abandoned(client)
        self.assertEqual(removed, [BUCKET + orphan, BUCKET + abandoned])

    def test_failed_queue_lookup_never_deletes(self):
        def respond(req):
            if req.method == "POST":
                return httpx.Response(200, json=[
                    {"name": f"{uuid4()}.mp4", "created_at": "2020-01-01T00:00:00Z"}
                ])
            self.assertEqual(req.method, "GET")
            return httpx.Response(503)

        with httpx.Client(base_url="https://test.invalid", transport=httpx.MockTransport(respond)) as client:
            with self.assertRaises(httpx.HTTPStatusError):
                clean_abandoned(client)
