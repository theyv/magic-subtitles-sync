# Copyright (C) 2026 theyv. SPDX-License-Identifier: GPL-2.0-or-later
"""Cloud sync tests with only synthetic PCM, a fake clock and an offline transport."""

import importlib.util
import json
import sys
import tempfile
import unittest
from email.utils import formatdate
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

path = Path(__file__).resolve().parents[1] / "addons/service.magic.subsync/align.py"
spec = importlib.util.spec_from_file_location("align", path)
align = importlib.util.module_from_spec(spec)
spec.loader.exec_module(align)

MATCH = {"transform": {"type": "constant", "confidence": 0.94, "offset_ms": -320}}


def response(status, body=None, headers=None):
    return SimpleNamespace(
        status_code=status, headers=headers or {}, json=Mock(return_value=body)
    )


class Clock:
    wall = 1800000000
    ticks = 24000

    def time(self):
        return self.wall

    def monotonic(self):
        return self.ticks

    def sleep(self, seconds):
        self.wall += seconds
        self.ticks += seconds


class TestQuota(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.profile = Path(temp.name)
        self.clock = align.time = Clock()
        self.http = Mock()
        self.http.post.return_value = response(202, {"job_id": "job-1"})
        self.http.get.return_value = response(200, {"status": "done", "result": MATCH})
        offline = patch.dict(sys.modules, requests=self.http)
        offline.start()
        self.addCleanup(offline.stop)
        self.restart()

    def restart(self):
        self.q = align.budget = align.SyncBudget(self.profile)
        self.state = Path(self.q.path)

    def send(self, index=0, reserve=0, active=lambda: True):
        """Return the match or None. self.failure: why there was no verdict."""
        self.failure = None
        try:
            return align.request(
                16000, index.to_bytes(2, "little") * 160, [(1, 9)], active, reserve
            )
        except align.CloudFailure as failure:
            self.failure = failure.reason

    def test_six_episodes_with_seeks_refinements_and_restarts(self):
        # A regular window every 190 seconds, plus starts, seeks and
        # deliberately excessive refinements. Restart between episodes.
        start = self.clock.time()
        accepted = []
        rejected = 0
        for episode in range(6):
            self.restart()
            schedule = [(0, 2), (570 + 40, 2), (1940, 2)]
            schedule += [(i, 10) for i in range(190, 2700, 190)]
            schedule += [(i, 10) for i in range(300, 2700, 600)]
            for when, reserve in sorted(schedule):
                now = start + episode * 2700 + when
                self.clock.sleep(now - self.clock.time())
                if self.send(now - start, reserve) is None:
                    rejected += 1
                    continue
                accepted.append((now, reserve))
                recent = [r for t, r in accepted if t > now - 3600]
                self.assertLessEqual(len(recent), 28)
                self.assertLessEqual(recent.count(10), 20)
        self.assertGreater(rejected, 0)
        self.assertGreater(len(accepted), 70)
        self.assertEqual(self.http.post.call_count, len(accepted))
        self.assertEqual(self.http.get.call_count, len(accepted))

    def test_reserve_before_upload_and_suppress_duplicates(self):
        def post(url, **kwargs):
            self.assertEqual(len(align.SyncBudget(self.profile).jobs), 1)
            self.assertIsNone(self.send(2))  # No concurrent submission.
            self.assertEqual(url, align.BASE)
            self.assertFalse(kwargs["allow_redirects"])
            self.assertEqual(
                kwargs["files"]["subtitle"][1],
                b"1\n00:00:00,001 --> 00:00:00,009\nDialogue.\n\n",
            )
            return response(202, {"job_id": "job-1"})

        self.http.post.side_effect = post
        self.assertEqual(self.send(), MATCH)
        self.assertFalse(self.http.get.call_args.kwargs["allow_redirects"])
        self.clock.sleep(300)
        self.assertIsNone(self.send())
        self.assertEqual(self.failure, "refused")
        self.http.post.assert_called_once()
        data = json.loads(self.state.read_text())
        self.assertEqual(
            set(data), {"wall", "mono", "jobs", "wait", "hints", "failures"}
        )
        self.assertEqual(list(self.profile.iterdir()), [self.state])

    def test_429_post_and_poll_even_if_cancelled(self):
        for poll in (False, True):
            with self.subTest(poll=poll):
                method = self.http.get if poll else self.http.post
                limited = response(
                    429,
                    {"status": "running"},
                    {"retry-after": "310", "X-RateLimit-Remaining": "0"},
                )
                method.return_value = limited
                self.assertIsNone(
                    self.send(int(poll), active=lambda method=method: not method.called)
                )
                self.assertEqual(self.failure, "limit")
                limited.json.assert_not_called()
                self.assertEqual(self.http.get.call_count, int(poll))
                self.restart()
                self.assertEqual(len(self.q.jobs), 1)
                self.clock.sleep(309)
                self.assertIsNone(self.send(3))
                self.assertEqual(self.http.post.call_count, 1)
                self.clock.sleep(1)
                self.assertTrue(self.q.available(self.q.now()))
                self.clock.sleep(3600)
                self.http.post.return_value = response(202, {"job_id": "job-1"})
                self.http.reset_mock()

    def test_retry_preserves_prior_hint_rolling_cap_and_fallback(self):
        now = self.q.now()
        self.q.observe(
            now,
            200,
            {"X-RateLimit-Remaining": "1", "X-RateLimit-Reset": "900"},
        )
        headers = {"Retry-After": "310", "X-RateLimit-Remaining": "0"}
        self.http.post.return_value = response(429, headers=headers)
        self.assertIsNone(self.send())
        self.restart()
        self.assertFalse(self.q.available(now + 899))
        self.assertTrue(self.q.available(now + 900))
        self.assertFalse(self.q.available(now + 900, reserve=align.LIMIT - 2))
        self.clock.sleep(900)
        headers["Retry-After"] = "invalid"
        self.assertIsNone(self.send(2))
        self.restart()
        self.assertFalse(self.q.available(self.q.now() + 3599))
        self.assertTrue(self.q.available(self.q.now() + 3600))

    def test_retry_date_uses_server_clock_and_stricter_reset(self):
        server = self.clock.time() + 7800
        self.http.post.return_value = response(
            429,
            headers={
                "Date": formatdate(server, usegmt=True),
                "Retry-After": formatdate(server + 550, usegmt=True),
                "X-RateLimit-Reset": str(server + 325),
            },
        )
        self.assertIsNone(self.send())
        self.assertEqual(self.q.resume, self.clock.time() + 550)
        self.clock.sleep(550)
        self.http.post.return_value = response(
            429,
            headers={
                "Retry-After": "100",
                "X-RateLimit-Reset": "900",
            },
        )
        self.assertIsNone(self.send(2))
        self.restart()
        self.assertEqual(self.q.resume, self.clock.time() + 900)
        self.http.get.assert_not_called()

    def test_poll_hints_survive_restart_and_missing_headers(self):
        self.http.get.return_value.headers = {
            "X-Ratelimit-Remaining": "1",
            "X-Ratelimit-Reset": "1200",
        }
        self.assertEqual(self.send(), MATCH)
        self.clock.sleep(30)
        self.restart()
        self.assertIsNone(self.send(1, reserve=1))
        self.assertTrue(self.q.available(self.q.now()))
        self.http.get.return_value.headers = {}
        self.assertEqual(self.send(1), MATCH)
        self.assertEqual(self.http.get.call_count, 2)
        self.assertEqual(self.http.post.call_count, 2)
        self.restart()
        self.assertFalse(self.q.available(self.clock.time() + 1168))
        self.assertTrue(self.q.available(self.clock.time() + 1169))

    def test_zero_on_success_and_smaller_tier(self):
        self.http.post.return_value.headers = {
            "X-RateLimit-Limit": "1",
            "X-RateLimit-Reset": "100",
        }
        self.assertIsNone(self.send())
        self.http.get.assert_not_called()
        self.assertFalse(self.q.available(self.q.now() + 99))
        self.clock.sleep(100)
        self.http.post.return_value.headers = {}
        self.http.get.return_value = response(
            200, {"status": "running"}, {"X-RateLimit-Remaining": "0"}
        )
        self.assertIsNone(self.send(1))
        self.http.get.assert_called_once()
        self.assertFalse(self.q.available(self.q.now() + 3599))

    def test_clock_changes_restart_and_legacy_cooldown(self):
        (self.profile / "retry_after").write_text(str(self.clock.time() + 300))
        self.restart()
        self.assertIsNone(self.send())
        self.http.post.assert_not_called()
        self.clock.sleep(300)
        self.assertEqual(self.send(), MATCH)
        self.clock.wall += 86400
        self.assertIsNone(self.send(1))
        self.restart()
        self.assertEqual(len(self.q.jobs), 1)
        self.clock.wall -= 86400 * 2
        self.clock.ticks = 0
        self.restart()
        self.assertEqual(len(self.q.jobs), 1)
        self.assertFalse(self.q.available(self.q.now()))
        self.clock.sleep(3600)
        self.restart()
        self.assertTrue(self.q.available(self.q.now()))
        self.assertFalse(self.q.jobs)

    def test_bad_state_and_atomic_write_failure(self):
        for raw in (
            "[]",
            "{" * 9000,
            '{"wall": NaN, "mono": 1, "jobs": [], "wait": 0, "hints": [], "failures": 0}',
        ):
            self.state.write_text(raw)
            self.restart()
            self.assertIsNone(self.send())
            self.clock.sleep(90)
            self.restart()
            self.assertEqual(self.q.resume, self.clock.time() + 3510)
            self.clock.sleep(3510)
        original = self.state.read_bytes()
        with patch.object(align.os, "replace", side_effect=OSError):
            self.assertIsNone(self.send())
        self.assertEqual(self.state.read_bytes(), original)
        self.assertEqual(list(self.profile.iterdir()), [self.state])
        self.http.post.assert_not_called()

    def test_cancel_before_post_during_sleep_and_after_poll(self):
        self.assertIsNone(self.send(active=lambda: False))
        self.assertEqual(self.failure, "stopped")
        self.http.post.assert_not_called()
        self.assertFalse(self.q.jobs)
        now = self.clock.time()
        self.assertIsNone(self.send(active=lambda: self.clock.time() == now))
        self.http.get.assert_not_called()
        self.clock.sleep(200)
        self.assertIsNone(self.send(2, active=lambda: not self.http.get.called))
        self.assertEqual(self.http.post.call_count, 2)
        self.http.get.assert_called_once()
        self.restart()
        self.assertEqual(len(self.q.jobs), 2)

    def test_bounded_failures_no_retries(self):
        self.http.post.side_effect = TimeoutError
        for i, wait in enumerate((60, 60, 120, 240, 480, 600, 600)):
            self.assertIsNone(self.send(i))
            self.assertEqual(self.failure, "connection")
            self.restart()
            self.assertEqual(len(self.q.jobs), i + 1)
            self.assertEqual(self.q.resume, self.clock.time() + wait)
            self.clock.sleep(wait - 1)
            self.assertIsNone(self.send(i + 100))
            self.clock.sleep(1)
        self.assertEqual(self.http.post.call_count, 7)
        self.http.get.assert_not_called()
        self.http.post.side_effect = None
        self.assertEqual(self.send(8), MATCH)
        self.assertEqual(self.q.failures, 0)

    def test_pause_that_is_longer_than_between_two_jobs(self):
        """The device takes over in it. It is no sign that the limit is used up."""

        def long():
            self.assertFalse(self.q.spent(self.q.now(), 10))
            return self.q.long_pause(self.q.now()) > 0

        def after(seconds):
            self.clock.sleep(seconds)
            return long()

        self.assertFalse(long())
        self.assertEqual(self.send(), MATCH)
        self.assertFalse(long())
        for cause in ("error", "no match"):
            with self.subTest(cause=cause):
                self.q = align.budget = align.SyncBudget()
                self.http.post.return_value = response(
                    *((500, {}) if cause == "error" else (202, {"job_id": "job-1"}))
                )
                self.http.get.return_value = response(200, {"status": "done"})
                found = []
                for index in range(1, 7):
                    self.assertIsNone(self.send(index))
                    found.append(long())
                    pause = self.q.resume - self.q.now()
                    # It counts to its last second.
                    self.assertEqual(after(pause - 1), found[-1])
                    self.assertFalse(after(1))
                self.assertEqual(found, [False, False, True, True, True, True])
        # Retry-After counts at the first error, and so does what a restart finds.
        self.http.post.return_value = response(503, {}, {"Retry-After": "300"})
        self.restart()
        self.clock.sleep(300)
        self.assertIsNone(self.send(7))
        self.assertTrue(long())
        self.restart()
        self.assertTrue(long())
        self.http.post.return_value = response(500, {})
        for index in range(8, 12):
            self.clock.sleep(self.q.resume - self.q.now())
            self.assertIsNone(self.send(index))
        self.clock.sleep(self.q.resume - self.q.now() - 20)
        self.restart()
        self.assertTrue(long())
        # A restart in the normal pause waits for its end.
        self.clock.sleep(4000)
        self.http.post.return_value = response(202, {"job_id": "job-1"})
        self.http.get.return_value = response(200, {"status": "done", "result": MATCH})
        self.assertEqual(self.send(20), MATCH)
        self.restart()
        self.assertFalse(self.q.available(self.q.now()))
        self.assertFalse(long())

    def test_malformed_redirects_and_poll_deadline(self):
        bad_json = response(200)
        bad_json.json.side_effect = ValueError
        limited = {"Retry-After": "never", "X-Ratelimit-Remaining": []}
        for index, (bad, reason) in enumerate(
            [
                (response(307, {"job_id": "redirect"}), "http-307"),
                (response(202, {"job_id": "../../outside"}), "reply"),
                (response(202, {"job_id": []}), "reply"),
                (response(429, headers=limited), "limit"),
                (bad_json, "reply"),
            ]
        ):
            self.http.post.return_value = bad
            self.assertIsNone(self.send(index))
            self.assertEqual(self.failure, reason)
            self.http.get.assert_not_called()
            self.clock.sleep(600)
        self.http.post.return_value = response(202, {"job_id": "job"})
        done = {"status": "done", "result": MATCH}
        for index, (bad, reason) in enumerate(
            [
                (response(302, done), "http-302"),
                (response(200, {"job_id": "other", **done}), "reply"),
                # Only these two are a verdict on the sample.
                (response(200, {"status": "done", "result": {}}), None),
                (response(200, {"status": "done", "result": None}), None),
                (response(200, {"status": "done", "result": "text"}), "reply"),
                (response(200, {"status": "error"}), "job"),
                (response(200, []), "reply"),
                (bad_json, "reply"),
            ]
        ):
            self.http.get.return_value = bad
            self.assertIsNone(self.send(index + 20))
            self.assertEqual(self.failure, reason)
            self.assertEqual(self.http.get.call_count, index + 1)
            self.clock.sleep(600)
        self.http.get.reset_mock()
        self.http.get.return_value = response(200, {"status": "running"})
        self.assertIsNone(self.send(99))
        self.assertEqual(self.failure, "timeout")
        self.assertEqual(self.http.get.call_count, 25)


if __name__ == "__main__":
    unittest.main()
