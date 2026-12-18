"""Read JSONL telemetry from an ESP8266 and submit it to RouterGuard locally."""
from __future__ import annotations

import json
import urllib.error
import urllib.request

from esp8266.telemetry import validate_observation


def submit_observation(api_url: str, observation: dict, timeout: float = 5.0) -> dict:
    body = json.dumps(observation, separators=(",", ":")).encode("utf-8")
    request = urllib.request.Request(
        api_url.rstrip("/") + "/api/telemetry/esp8266",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            result = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:300]
        raise RuntimeError(f"RouterGuard rejected telemetry ({exc.code}): {detail}") from exc
    return result


def process_line(line: bytes | str, api_url: str) -> dict:
    if isinstance(line, bytes):
        line = line.decode("utf-8", errors="strict")
    if len(line) > 2048:
        raise ValueError("Serial telemetry line exceeds 2048 bytes")
    try:
        raw = json.loads(line)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid telemetry JSON: {exc.msg}") from exc
    observation = validate_observation(raw)
    return submit_observation(api_url, observation)


def consume_serial_port(port: str, baud: int, api_url: str) -> None:
    """Consume until serial I/O fails; caller owns reconnect/backoff behavior."""
    import serial

    with serial.Serial(port=port, baudrate=baud, timeout=1, write_timeout=2) as connection:
        print(f"ESP8266 collector connected to {port} at {baud} baud", flush=True)
        while True:
            line = connection.readline()
            if not line:
                continue
            if line.lstrip().startswith(b"#"):
                print(line.decode("utf-8", errors="replace").strip(), flush=True)
                continue
            try:
                result = process_line(line, api_url)
                print(f"Stored {result['source_id']} / {result['network_id']} / {result['device_id']} @ {result['checked_at']}", flush=True)
            except (UnicodeDecodeError, ValueError, RuntimeError, urllib.error.URLError) as exc:
                print(f"Rejected or undelivered serial record: {exc}", flush=True)
