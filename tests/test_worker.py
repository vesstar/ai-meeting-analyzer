import unittest
from datetime import datetime, timezone
from uuid import uuid4

import httpx

from meeting_analyzer.worker import BUCKET, clean_abandoned


class CleanupTests(unittest.TestCase):
    def test_only_expired_unclaimed_uploads_are_removed(self):
        stale = "2020-01-01T00:00:00Z"
        recent = datetime.now(timezone.utc).isoformat()
        orphan = f"{uuid4()}.mp4"
        queued = f"{uuid4()}.webm"
        items = [
            {"name": orphan, "created_at": stale},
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
        self.assertEqual(removed, [BUCKET + orphan])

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
