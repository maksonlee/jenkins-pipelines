"""Offline tests of the HTTP 503 retries of the shared Play API client; no network and no waiting."""

import io
import unittest
import urllib.error
from unittest import mock

from tests.play.test_play_tools import APP, UPLOAD, play_api

EDIT = APP + "/edits/edit-1"


class PlayApiRetryTest(unittest.TestCase):
    def setUp(self):
        self.requests = []
        self.answers = []
        for patcher in (
            mock.patch.object(play_api.urllib.request, "urlopen", side_effect=self.answer),
            mock.patch("sys.stderr", new_callable=io.StringIO),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.object(play_api.time, "sleep")
        self.sleep = patcher.start()
        self.addCleanup(patcher.stop)

    def answer(self, request, timeout):
        self.requests.append((request.get_method(), request.full_url, request.data))
        status = self.answers.pop(0)
        if status == 200:
            return io.BytesIO(b'{"ok": true}')
        raise urllib.error.HTTPError(request.full_url, status, "error", {}, io.BytesIO(b"Google detail"))

    def waits(self):
        return [call.args[0] for call in self.sleep.call_args_list]

    def test_a_request_that_can_be_repeated_is_sent_again_after_503(self):
        for method, data in (("GET", None), ("PUT", {"title": "T"}), ("PATCH", {"title": "T"}), ("DELETE", None)):
            with self.subTest(method):
                self.requests.clear()
                self.sleep.reset_mock()
                self.answers[:] = [503, 503, 200]
                self.assertEqual(play_api.request_json(method, EDIT + "/listings/fr-FR", token="t", data=data), {"ok": True})
                self.assertEqual(len(self.requests), 3)
                self.assertEqual(len(set(self.requests)), 1)
                self.assertEqual(self.waits(), list(play_api.RETRY_DELAYS[:2]))

    def test_a_lasting_503_still_fails_with_its_status(self):
        attempts = len(play_api.RETRY_DELAYS) + 1
        self.answers[:] = [503] * attempts
        with self.assertRaisesRegex(SystemExit, r"PUT .* failed: HTTP 503\nGoogle detail") as failure:
            play_api.request_json("PUT", EDIT + "/tracks/alpha", token="t", data={})
        self.assertEqual(play_api.safe_api_error(failure.exception), "HTTP 503, reason=unknown.")
        self.assertEqual(len(self.requests), attempts)
        self.assertEqual(self.waits(), list(play_api.RETRY_DELAYS))

    def test_a_post_is_never_sent_twice(self):
        for url in (EDIT + ":commit", APP + "/dataSafety", UPLOAD + "/edits/edit-1/bundles?uploadType=media",
                    UPLOAD + "/edits/edit-1/listings/fr-FR/phoneScreenshots?uploadType=media"):
            with self.subTest(url):
                self.requests.clear()
                self.answers[:] = [503, 200]
                with self.assertRaisesRegex(SystemExit, "failed: HTTP 503"):
                    play_api.request_json("POST", url, token="t", data=b"data")
                self.assertEqual(len(self.requests), 1)
        self.sleep.assert_not_called()

    def test_other_errors_are_not_retried(self):
        for status in (400, 401, 403, 404, 409, 429, 500):
            with self.subTest(status):
                self.requests.clear()
                self.answers[:] = [status, 200]
                with self.assertRaisesRegex(SystemExit, f"failed: HTTP {status}"):
                    play_api.request_json("DELETE", EDIT, token="t")
                self.assertEqual(len(self.requests), 1)
        self.sleep.assert_not_called()

    def test_an_edit_that_is_gone_when_its_delete_is_repeated_counts_as_deleted(self):
        self.answers[:] = [503, 404]
        self.assertEqual(play_api.request_json("DELETE", EDIT, token="t"), {})
        self.answers[:] = [503, 404]
        with self.assertRaisesRegex(SystemExit, "failed: HTTP 404"):
            play_api.request_json("GET", EDIT, token="t")


if __name__ == "__main__":
    unittest.main()
