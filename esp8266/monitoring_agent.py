"""Independent, reconnecting launcher for the optional USB serial collector."""
from __future__ import annotations

import argparse
import time

from esp8266.collector.serial_collector import consume_serial_port


def main() -> None:
    parser = argparse.ArgumentParser(description="Forward ESP8266 USB serial telemetry into RouterGuard")
    parser.add_argument("--port", required=True, help="USB serial port, for example COM5")
    parser.add_argument("--baud", type=int, default=115200)
    parser.add_argument("--api", default="http://127.0.0.1:8000")
    args = parser.parse_args()
    if not 1200 <= args.baud <= 921600:
        parser.error("--baud must be between 1200 and 921600")

    while True:
        try:
            consume_serial_port(args.port, args.baud, args.api)
        except KeyboardInterrupt:
            print("ESP8266 serial collector stopped", flush=True)
            return
        except Exception as exc:
            print(f"ESP8266 serial source unavailable ({exc}); retrying in 5 seconds", flush=True)
            time.sleep(5)


if __name__ == "__main__":
    main()
