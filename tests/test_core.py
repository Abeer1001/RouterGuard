import tempfile
import json
import unittest
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import server


class RouterGuardCoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp.name) / "test.sqlite3"
        self.db_patch = patch.object(server, "DB_PATH", self.db_path)
        self.db_patch.start()
        server.initialize()

    def tearDown(self):
        self.db_patch.stop()
        self.temp.cleanup()

    def test_first_run_targets_have_no_fake_measurements(self):
        snap = server.snapshot()
        self.assertEqual(snap["measurements"], [])
        self.assertIsNone(snap["stats"]["availability"])
        self.assertTrue(all(t["latest"] is None for t in snap["targets"]))

    def test_incident_after_consecutive_failures_and_recovery(self):
        with server.connect() as db:
            target = dict(db.execute("SELECT * FROM targets WHERE type='ip' LIMIT 1").fetchone())
        for _ in range(2):
            server.record(target, server.now(), False, None, "mock timeout")
        with server.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM incidents").fetchone()[0], 0)
        server.record(target, server.now(), False, None, "mock timeout")
        with server.connect() as db:
            inc = db.execute("SELECT * FROM incidents WHERE target_id=?", (target["id"],)).fetchone()
            self.assertIsNotNone(inc)
            self.assertEqual(inc["status"], "active")
        server.record(target, server.now(), True, 15.5, None)
        with server.connect() as db:
            inc = db.execute("SELECT * FROM incidents WHERE target_id=?", (target["id"],)).fetchone()
            self.assertEqual(inc["status"], "resolved")
            self.assertIsNotNone(inc["recovered_at"])

    def test_acknowledged_incident_recovers(self):
        with server.connect() as db:
            target = dict(db.execute("SELECT * FROM targets WHERE type='ip' LIMIT 1").fetchone())
        for _ in range(3): server.record(target, server.now(), False, None, "mock timeout")
        with server.connect() as db:
            inc = db.execute("SELECT id FROM incidents WHERE target_id=?", (target["id"],)).fetchone()
            db.execute("UPDATE incidents SET status='acknowledged' WHERE id=?", (inc["id"],))
        server.record(target, server.now(), True, 8.0, None)
        with server.connect() as db:
            self.assertEqual(db.execute("SELECT status FROM incidents WHERE id=?", (inc["id"],)).fetchone()[0], "resolved")

    def test_stats_availability_and_latency(self):
        with server.connect() as db:
            target = dict(db.execute("SELECT * FROM targets WHERE type='ip' LIMIT 1").fetchone())
        server.record(target, server.now(), True, 20.0, None)
        server.record(target, server.now(), False, None, "mock timeout")
        result = server.stats()
        self.assertEqual(result["measurements"], 2)
        self.assertEqual(result["availability"], 50.0)
        self.assertEqual(result["avg_latency_ms"], 20.0)

    def test_overlapping_target_incidents_count_as_one_outage(self):
        start = "2026-10-13T10:00:00Z"
        end = "2026-10-13T10:01:00Z"
        with server.connect() as db:
            targets = db.execute("SELECT id FROM targets WHERE type='ip' LIMIT 2").fetchall()
            for index, target in enumerate(targets):
                db.execute("INSERT INTO incidents(id,target_id,started_at,detected_at,recovered_at,cause,confidence,status,notes,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)", (f"overlap{index}", target["id"], start, start, end, "Possible ISP or upstream issue", "medium", "resolved", "", start))
        result = server.stats()
        self.assertEqual(result["target_incident_records"], 2)
        self.assertEqual(result["incidents"], 1)
        self.assertEqual(result["observed_downtime_seconds"], 60)

    def test_dns_probe_records_timing_and_failure(self):
        with patch.object(server.socket, "getaddrinfo", return_value=[("mock",)]):
            ok, latency, reason = server.probe("example.test", "dns", 1)
        self.assertTrue(ok)
        self.assertIsNotNone(latency)
        self.assertIsNone(reason)
        with patch.object(server.socket, "getaddrinfo", side_effect=server.socket.gaierror("not found")):
            ok, latency, reason = server.probe("bad.invalid", "dns", 1)
        self.assertFalse(ok)
        self.assertIsNone(latency)
        self.assertIn("DNS resolution failed", reason)

    def test_windows_ping_parser(self):
        output = "Reply from 1.1.1.1: bytes=32 time=12ms TTL=57"
        mocked = type("Result", (), {"returncode": 0, "stdout": output, "stderr": ""})()
        with patch.object(server.platform, "system", return_value="Windows"), patch.object(server.subprocess, "run", return_value=mocked) as run:
            ok, latency, reason = server.probe("1.1.1.1", "ip", 2)
        self.assertEqual(run.call_args.args[0][:3], ["ping", "-n", "1"])
        self.assertTrue(ok)
        self.assertEqual(latency, 12.0)
        self.assertIsNone(reason)

    def test_duplicate_worker_prevention(self):
        # Worker construction is patched so this test does not start a real probe loop.
        worker = type("Worker", (), {"is_alive": lambda self: True})()
        with patch.object(server, "WORKER", worker):
            self.assertFalse(server.start_worker())

    def test_api_target_validation_and_report_download(self):
        with patch.object(server, "ROOT", Path(self.temp.name)):
            http = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
            thread = threading.Thread(target=http.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{http.server_port}"
            try:
                with urllib.request.urlopen(base + "/theme.css") as response:
                    self.assertEqual(response.status, 200)
                    self.assertIn("prefers-reduced-motion", response.read().decode())
                with urllib.request.urlopen(base + "/api/openapi.json") as response:
                    schema = json.load(response)
                    self.assertEqual(schema["openapi"], "3.1.0")
                    self.assertIn("/api/assistant/chat", schema["paths"])

                with patch.object(server.rag, "model_status", return_value={"ollama_available":False,"error":"Ollama is unavailable"}):
                    with urllib.request.urlopen(base + "/api/assistant/status") as response:
                        self.assertFalse(json.load(response)["ollama_available"])
                with patch.object(server.rag, "answer", return_value={"answer":"Evidence answer [O1]","sources":[{"ref":"O1","title":"Probe history"}]}):
                    chat = urllib.request.Request(base + "/api/assistant/chat", data=json.dumps({"messages":[{"role":"user","content":"What happened?"}]}).encode(), headers={"Content-Type":"application/json"}, method="POST")
                    with urllib.request.urlopen(chat) as response:
                        self.assertEqual(json.load(response)["answer"], "Evidence answer [O1]")

                bad = urllib.request.Request(base + "/api/targets", data=json.dumps({"name":"bad","address":"not-an-ip","type":"ip"}).encode(), headers={"Content-Type":"application/json"}, method="POST")
                with self.assertRaises(urllib.error.HTTPError) as error:
                    urllib.request.urlopen(bad)
                self.assertEqual(error.exception.code, 422)

                invalid_tz = urllib.request.Request(base + "/api/settings", data=json.dumps({"timezone":"not-a-zone"}).encode(), headers={"Content-Type":"application/json"}, method="PUT")
                with self.assertRaises(urllib.error.HTTPError) as error:
                    urllib.request.urlopen(invalid_tz)
                self.assertEqual(error.exception.code, 422)

                req = urllib.request.Request(base + "/api/reports", data=json.dumps({"start":"2026-10-01T00:00:00Z","end":"2026-10-02T23:59:59Z"}).encode(), headers={"Content-Type":"application/json"}, method="POST")
                with urllib.request.urlopen(req) as response:
                    report = json.load(response)
                    self.assertEqual(response.status, 201)
                with urllib.request.urlopen(base + report["download"]) as response:
                    content = response.read().decode()
                    self.assertEqual(response.status, 200)
                self.assertIn("RouterGuard — Network Intelligence Platform", content)
                self.assertIn("Unavailable (no measurements)", content)
            finally:
                http.shutdown()
                http.server_close()
                thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
