"""Локальные HTTP-регрессии dashboard browser mode без сети и БД."""
from __future__ import annotations

import http.client
import json
from pathlib import Path
import sys
import threading
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from xingchi_dashboard import create_server


EMAIL = "browser@example.invalid"


class FakeRepository:
    def __init__(self) -> None:
        self.rows = [{"email": EMAIL, "stage": "complete", "password": "private", "api_key": "sk-private"}]

    def accounts(self):
        return list(self.rows)

    def find(self, email):
        return next((row for row in self.rows if row["email"] == email), None)


class FakeManager:
    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.job = {
            "id": "browser-job", "kind": "register", "status": "waiting", "total": 1,
            "done": 0, "failed": 0, "waiting": 1, "pending": 0, "running": 0,
            "execution_mode": "browser", "error": "browser-private-error",
            "opaque": "private-cookie-or-token",
        }

    def jobs(self):
        return [dict(self.job)]

    def status(self, job_id):
        result = dict(self.job)
        result["id"] = job_id
        result["items"] = [{"id": "item", "email": EMAIL, "status": "waiting", "error": "private-token"}]
        return result

    def browser_status(self):
        return {
            "execution_mode": "browser", "engine": "camoufox", "status": "ready",
            "active_contexts": 1,
            "cookie": "private-cookie", "access_token": "private-token",
        }

    def start(self, kind, **options):
        self.calls.append(("start", kind, options))
        return "browser-job"

    def resume(self, job_id, **options):
        self.calls.append(("resume", job_id, options))
        return job_id

    def stop(self, job_id):
        self.calls.append(("stop", job_id, {}))


class DashboardBrowserTests(unittest.TestCase):
    def setUp(self) -> None:
        self.repo = FakeRepository()
        self.manager = FakeManager()
        self.server = create_server(self.repo, manager=self.manager, port=0)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.origin = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2)

    def request(self, method, path, body=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=3)
        try:
            headers = {"Origin": self.origin, "X-CSRF-Token": self.server.session_token}
            raw = None
            if body is not None:
                raw = json.dumps(body)
                headers["Content-Type"] = "application/json"
            connection.request(method, path, body=raw, headers=headers)
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def test_browser_start_accepts_mode_without_manual_token(self) -> None:
        status, result = self.request("POST", "/api/jobs", {
            "kind": "register", "execution_mode": "browser", "count": 1,
        })
        self.assertEqual((status, result), (202, {"id": "browser-job"}))
        self.assertEqual(self.manager.calls, [("start", "register", {"execution_mode": "browser", "count": 1})])

    def test_browser_resume_does_not_accept_or_forward_manual_token(self) -> None:
        status, result = self.request("POST", "/api/jobs/browser-job/resume", {})
        self.assertEqual((status, result), (202, {"id": "browser-job"}))
        self.assertEqual(self.manager.calls, [("resume", "browser-job", {})])

    def test_job_and_browser_status_are_safe_allowlisted_dtos(self) -> None:
        status, result = self.request("GET", "/api/jobs/browser-job")
        self.assertEqual(status, 200)
        self.assertEqual(result["execution_mode"], "browser")
        self.assertNotIn("opaque", result)
        self.assertNotIn("private-token", json.dumps(result))
        self.assertNotIn("access_token", json.dumps(result))

        status, result = self.request("GET", "/api/browser/status")
        self.assertEqual(status, 200)
        self.assertEqual(result, {
            "execution_mode": "browser", "engine": "camoufox", "status": "ready",
            "active_contexts": 1,
        })

    def test_browser_mode_rejects_manual_token_in_resume_body(self) -> None:
        status, result = self.request("POST", "/api/jobs/browser-job/resume", {"captcha_token": "manual-secret"})
        self.assertEqual(status, 400)
        self.assertEqual(self.manager.calls, [])
        self.assertNotIn("manual-secret", json.dumps(result))


if __name__ == "__main__":
    unittest.main()
