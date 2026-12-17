from __future__ import annotations

import hashlib
import os
import tempfile
import time
import unittest
from pathlib import Path

from wt_media_agent.local_api.server import LocalApiServer
from wt_media_agent.local_api.state import LocalAgentState
from wt_media_agent.storage.blob_cache import BlobCache


class _DummyBitBrowser:
    def scan_profiles(self): ...
    def create_profile(self, config): ...
    def open_profile(self, profile_id): ...
    def close_profile(self, profile_id): ...
    def update_profile(self, profile_id, config): ...
    def delete_profile(self, profile_id): ...
    def group_list(self): ...


def _make_grant(payload: bytes) -> dict:
    return {
        "url": "https://s3.example/wt-media/video.mp4?sig=1",
        "size": len(payload),
        "sha256": hashlib.sha256(payload).hexdigest(),
    }


class BlobCacheTests(unittest.TestCase):
    def test_hit_hardlinks_and_skips_second_download(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cache = BlobCache(tmp_path / "cache" / "blobs", max_bytes=1024 * 1024)
            payload = b"immutable-publication-video-bytes"
            grant = _make_grant(payload)
            calls = []

            def fake_fetch(_g, target: Path, **_kwargs):
                calls.append(target)
                target.write_bytes(payload)

            target1 = tmp_path / "publications" / "attempt-1" / "video.mp4"
            hit1 = cache.materialize(grant, target1, fetch=fake_fetch)
            self.assertFalse(hit1)
            self.assertEqual(len(calls), 1)
            self.assertEqual(target1.read_bytes(), payload)

            target2 = tmp_path / "publications" / "attempt-2" / "video.mp4"
            hit2 = cache.materialize(grant, target2, fetch=fake_fetch)
            self.assertTrue(hit2)
            self.assertEqual(len(calls), 1)
            self.assertEqual(target2.read_bytes(), payload)
            self.assertTrue(os.path.samefile(target1, target2))

            stats = cache.stats()
            self.assertEqual(stats["count"], 1)
            self.assertEqual(stats["total_bytes"], len(payload))

    def test_evicts_expired_and_lru_without_breaking_hardlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cache = BlobCache(tmp_path / "cache" / "blobs", max_bytes=20, max_age_seconds=60)

            def fetch_bytes(data: bytes):
                def _inner(_g, target: Path, **_kwargs):
                    target.write_bytes(data)
                return _inner

            p1 = b"0123456789"
            p2 = b"abcdefghij"
            p3 = b"klmnopqrst"

            t1 = tmp_path / "runs" / "1.bin"
            g1 = _make_grant(p1)
            cache.materialize(g1, t1, fetch=fetch_bytes(p1))
            b1 = cache.blob_path(g1["sha256"])
            old_time = time.time() - 120
            os.utime(b1, (old_time, old_time))

            t2 = tmp_path / "runs" / "2.bin"
            g2 = _make_grant(p2)
            cache.materialize(g2, t2, fetch=fetch_bytes(p2))
            self.assertFalse(b1.exists())
            self.assertEqual(t1.read_bytes(), p1)
            self.assertTrue(cache.blob_path(g2["sha256"]).exists())

            b2 = cache.blob_path(g2["sha256"])
            older = time.time() - 10
            os.utime(b2, (older, older))
            t3 = tmp_path / "runs" / "3.bin"
            g3 = _make_grant(p3)
            cache.materialize(g3, t3, fetch=fetch_bytes(p3))
            self.assertEqual(cache.stats()["count"], 2)

            cache.max_bytes = 12
            removed, freed = cache.evict()
            self.assertEqual(removed, 1)
            self.assertEqual(freed, 10)
            self.assertFalse(b2.exists())
            self.assertTrue(cache.blob_path(g3["sha256"]).exists())
            self.assertEqual(t2.read_bytes(), p2)

    def test_local_api_blob_cache_stats_and_clear(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cache = BlobCache(tmp_path / "cache" / "blobs")
            payload = b"cover-bytes-12345"
            grant = _make_grant(payload)
            target = tmp_path / "publications" / "a1" / "cover"
            cache.materialize(grant, target, fetch=lambda _g, dst, **_kw: dst.write_bytes(payload))

            api = LocalApiServer(
                LocalAgentState(agent_id="test-agent"),
                bitbrowser=_DummyBitBrowser(),
                blob_cache=cache,
            )
            status, stats_body = api.cache_blobs_stats_response()
            self.assertEqual(status, 200)
            self.assertEqual(stats_body["data"]["count"], 1)
            self.assertEqual(stats_body["data"]["total_bytes"], len(payload))

            status, clear_body = api.cache_blobs_clear_response()
            self.assertEqual(status, 200)
            self.assertEqual(clear_body["data"]["removed_count"], 1)
            self.assertEqual(clear_body["data"]["freed_bytes"], len(payload))
            self.assertEqual(clear_body["data"]["count"], 0)
            self.assertEqual(clear_body["data"]["total_bytes"], 0)
            self.assertEqual(target.read_bytes(), payload)


if __name__ == "__main__":
    unittest.main()
