"""Pure validation and normalization for RouterGuard ESP8266 telemetry."""
from __future__ import annotations

import ipaddress
import math
import re


SCHEMA = "routerguard.esp8266.v1"
_SOURCE_ID = re.compile(r"esp8266-[a-fA-F0-9]{6,16}\Z")
_SAFE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}\Z")


class TelemetryValidationError(ValueError):
    pass


def validate_observation(value: object) -> dict:
    """Validate one newline-delimited firmware record; reject malformed values."""
    if not isinstance(value, dict):
        raise TelemetryValidationError("Telemetry line must be a JSON object")
    if value.get("schema") != SCHEMA:
        raise TelemetryValidationError("Unsupported ESP8266 telemetry schema")

    source_id = value.get("source_id")
    if not isinstance(source_id, str) or not _SOURCE_ID.fullmatch(source_id):
        raise TelemetryValidationError("source_id must identify an ESP8266 source")
    network_id = value.get("network_id")
    if not isinstance(network_id, str) or not network_id.strip() or len(network_id) > 80 or any(ord(c) < 32 for c in network_id):
        raise TelemetryValidationError("network_id must be a non-empty label up to 80 characters")

    cycle_id = value.get("cycle_id")
    device_id = value.get("device_id")
    if not isinstance(cycle_id, str) or not _SAFE_ID.fullmatch(cycle_id):
        raise TelemetryValidationError("cycle_id is invalid")
    if not isinstance(device_id, str) or not _SAFE_ID.fullmatch(device_id):
        raise TelemetryValidationError("device_id is invalid")
    device_name = value.get("device_name")
    if not isinstance(device_name, str) or not device_name.strip() or len(device_name) > 80 or any(ord(c) < 32 for c in device_name):
        raise TelemetryValidationError("device_name must be a non-empty label up to 80 characters")

    address = value.get("address")
    if address is not None:
        if not isinstance(address, str):
            raise TelemetryValidationError("address must be an IPv4 string or null")
        try:
            address = str(ipaddress.IPv4Address(address))
        except ipaddress.AddressValueError as exc:
            raise TelemetryValidationError("address must be a valid IPv4 address") from exc
    elif device_id != "esp8266":
        raise TelemetryValidationError("Only the ESP8266 status record may omit its address")

    online = value.get("online")
    if not isinstance(online, bool):
        raise TelemetryValidationError("online must be a boolean")
    sent = value.get("probes_sent")
    received = value.get("probes_received")
    if isinstance(sent, bool) or not isinstance(sent, int) or not 0 <= sent <= 4:
        raise TelemetryValidationError("probes_sent must be an integer from 0 to 4")
    if isinstance(received, bool) or not isinstance(received, int) or not 0 <= received <= sent:
        raise TelemetryValidationError("probes_received must be between 0 and probes_sent")
    if sent and online != (received > 0):
        raise TelemetryValidationError("online must agree with the ping reply count")

    latency = value.get("latency_ms")
    if latency is not None:
        if isinstance(latency, bool) or not isinstance(latency, (int, float)) or not math.isfinite(latency) or not 0 <= latency <= 60000:
            raise TelemetryValidationError("latency_ms must be a finite value from 0 to 60000, or null")
        latency = float(latency)
    if (received > 0) != (latency is not None):
        raise TelemetryValidationError("latency_ms must be present only when a ping reply was received")

    rssi = value.get("rssi_dbm")
    if rssi is not None and (isinstance(rssi, bool) or not isinstance(rssi, int) or not -127 <= rssi <= 0):
        raise TelemetryValidationError("rssi_dbm must be an integer from -127 to 0, or null")

    return {
        "schema": SCHEMA,
        "source_id": source_id,
        "network_id": network_id.strip(),
        "cycle_id": cycle_id,
        "device_id": device_id,
        "device_name": device_name.strip(),
        "address": address,
        "online": online,
        "latency_ms": latency,
        "probes_sent": sent,
        "probes_received": received,
        "rssi_dbm": rssi,
    }
