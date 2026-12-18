import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import server
from esp8266.telemetry import SCHEMA, TelemetryValidationError, validate_observation


def sample_observation():
    return {
        "schema": SCHEMA,
        "source_id": "esp8266-abcdef",
        "network_id": "Network X",
        "cycle_id": "boot1234-1",
        "device_id": "lan-192-168-50-2",
        "device_name": "LAN device 192.168.50.2",
        "address": "192.168.50.2",
        "online": True,
        "latency_ms": 4,
        "probes_sent": 1,
        "probes_received": 1,
        "rssi_dbm": -61,
    }


class Esp8266IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp.name) / "routerguard.sqlite3"
        self.db_patch = patch.object(server, "DB_PATH", self.db_path)
        self.db_patch.start()
        server.initialize()
        self.http = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        self.thread = threading.Thread(target=self.http.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.http.server_port}"

    def tearDown(self):
        self.http.shutdown()
        self.http.server_close()
        self.thread.join(timeout=2)
        self.db_patch.stop()
        self.temp.cleanup()

    def post_observation(self, payload):
        request = urllib.request.Request(
            self.base + "/api/telemetry/esp8266",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        return urllib.request.urlopen(request, timeout=3)

    def test_valid_esp_data_is_stored_separately_from_network_a(self):
        response = self.post_observation(sample_observation())
        result = json.loads(response.read())
        self.assertEqual(response.status, 201)
        self.assertEqual(result["network_id"], "Network X")
        with server.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM measurements").fetchone()[0], 0)
            row = db.execute("SELECT source_id,network_id,device_id,online,latency_ms FROM esp8266_observations").fetchone()
            self.assertEqual(tuple(row), ("esp8266-abcdef", "Network X", "lan-192-168-50-2", 1, 4.0))

    def test_invalid_serial_payload_is_rejected_without_writing(self):
        payload = sample_observation()
        payload["probes_received"] = 2
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.post_observation(payload)
        self.assertEqual(error.exception.code, 400)
        with server.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM esp8266_observations").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM measurements").fetchone()[0], 0)

    def test_existing_dashboard_fields_remain_and_esp_section_is_additive(self):
        with urllib.request.urlopen(self.base + "/api/dashboard", timeout=3) as response:
            dashboard = json.loads(response.read())
        for key in ("targets", "measurements", "incidents", "stats", "running"):
            self.assertIn(key, dashboard)
        self.assertEqual(dashboard["esp8266"], {"sources": [], "observations": []})

    def test_validator_rejects_inconsistent_probe(self):
        payload = sample_observation()
        payload["online"] = False
        with self.assertRaises(TelemetryValidationError):
            validate_observation(payload)


if __name__ == "__main__":
    unittest.main()
