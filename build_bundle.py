"""Build one complete RouterGuard source bundle, including optional ESP8266 support."""
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "dist" / "RouterGuard-Complete-Folder.zip"
FILES = [
    Path("README.md"),
    Path("Start-RouterGuard.ps1"),
    Path("server.py"),
    Path("assistant.py"),
    Path("build_bundle.py"),
    Path(".gitignore"),
    Path("tests/test_core.py"),
    Path("tests/test_assistant.py"),
    Path("tests/test_esp8266.py"),
    Path("knowledge/windows-ping-and-path-troubleshooting.md"),
    Path("knowledge/dns-resolution-troubleshooting.md"),
    Path("knowledge/evidence-based-outage-triage.md"),
    Path("web/index.html"),
    Path("web/app.js"),
    Path("web/style.css"),
    Path("web/theme.css"),
    Path("esp8266/__init__.py"),
    Path("esp8266/telemetry.py"),
    Path("esp8266/monitoring_agent.py"),
    Path("esp8266/requirements.txt"),
    Path("esp8266/collector/__init__.py"),
    Path("esp8266/collector/serial_collector.py"),
    Path("esp8266/firmware/RouterGuardNode/RouterGuardNode.ino"),
    Path("esp8266/firmware/RouterGuardNode/config.example.h"),
]


def main():
    OUT.parent.mkdir(parents=True, exist_ok=True)
    with ZipFile(OUT, "w", compression=ZIP_DEFLATED, compresslevel=9) as archive:
        for relative in FILES:
            source = ROOT / relative
            if not source.is_file():
                raise FileNotFoundError(f"Bundle input is missing: {source}")
            archive.write(source, Path("RouterGuard") / relative)
    print(f"Created {OUT} ({OUT.stat().st_size:,} bytes)")


if __name__ == "__main__":
    main()
