# RouterGuard — Network Intelligence Platform

**Official project:** Router-Based Data Lake Monitoring and Network Anomaly Detection System  
**Tagline:** Real-Time Router Telemetry, Anomaly Detection & Root Cause Analysis

RouterGuard is a local-first network monitoring dashboard. It records real operating-system ping results and DNS lookup timings to SQLite, detects repeated target failures, preserves incident actions, calculates observed reliability, and produces downloadable HTML reports. The core uses Python's standard library; the optional ESP8266 serial collector uses `pyserial`. No cloud account, Docker, paid API, or frontend package installation is needed.

## Requirements

- Windows 10 or 11
- Python 3.10 or later (Python 3.12 recommended)
- A browser
- Optional local AI assistant: [Ollama for Windows](https://ollama.com/download)

The UI is served by the local Python server, so Node.js and `npm install` are not required. The server binds to `127.0.0.1` only.

The AI Assistant is an optional local feature. It uses Ollama's loopback API, with `qwen3:4b-instruct` for chat and `nomic-embed-text` for document embeddings by default. Install Ollama, then download the models once:

```powershell
ollama pull qwen3:4b-instruct
ollama pull nomic-embed-text
```

Model downloads need internet access; inference and document indexing run locally afterward. Without Ollama, all existing monitoring, incidents, reports, and dashboard features continue to work and the assistant reports that the local model is unavailable.

## Run on Windows

Open PowerShell in this project folder. Each command below has one purpose:

```powershell
py -3 --version
```

This checks that the Python launcher can find Python 3. If `py` is unavailable, install Python from python.org and enable the launcher option, or use `python --version`.

```powershell
py -3 server.py
```

This initializes the local database if needed and starts the API and web server at `http://127.0.0.1:8000`. The first run discovers the Windows default gateway if possible. If discovery fails, the gateway target remains disabled and has no address until you configure it. Other default targets are real public IP endpoints and a DNS hostname; they remain unmeasured until monitoring runs.

Open **http://127.0.0.1:8000** in your browser. Start monitoring from **Live Monitoring**. The first set of checks may take several seconds. Use **Probe now** for a one-time check. Stop the server with `Ctrl+C`; use the dashboard's Stop monitoring button to stop periodic checks while leaving the app open.

Alternatively, launch it from the project folder with `.\Start-RouterGuard.ps1`. The script finds the Python launcher or `python`, runs the server in the current terminal, and reports startup failures.

If `py` is unavailable but Python is on PATH, use:

```powershell
python server.py
```

No separate frontend server is necessary. On another port, set `$env:ROUTERGUARD_PORT = "8100"` in PowerShell before starting, then open the corresponding localhost URL.

## Project structure

```text
server.py          Local HTTP API, monitoring worker, probes, SQLite, incident logic, reports
web/index.html     RouterGuard shell and navigation
web/app.js         API-connected dashboard pages and interactions
web/style.css      Responsive visual styling
web/theme.css      Dashboard theme and assistant presentation
assistant.py       Local Ollama integration, document retrieval, operational evidence
esp8266/           Separate ESP8266 firmware, validated telemetry, and USB collector agent
knowledge/         Bundled networking troubleshooting guides for indexing
tests/             Offline tests for monitoring, incidents, and assistant retrieval
data/              Created at first run; SQLite database
reports/            Created when an HTML report is generated
```

## Data and configuration

The database is `data/routerguard.sqlite3`. Set the `ROUTERGUARD_DB` environment variable to use another SQLite file. Reports are saved in `reports/`. Both are local and persist when the server stops.

Settings are configured from **Settings**. Valid ranges are 5–3600 seconds for probe interval, 1–10 seconds for timeout, and 1–20 consecutive failures for incident detection. The timezone field is a display label; timestamps are stored in UTC and browser-rendered dates use the browser's local timezone. The default label is `Asia/Calcutta`.

In **Network Targets**, add or edit gateway/IP targets and DNS hostnames. On Windows, **Discover devices** checks only the directly connected private IPv4 subnet (up to 256 addresses) and the local ARP neighbor table; select **Monitor device** to add a discovered peer to the existing monitoring engine. Devices that block ping or hotspot client isolation may not appear. RouterGuard monitors devices on your existing Wi-Fi/router or Windows Mobile hotspot; it does not create or replace a Wi-Fi access point. Deleting a target with incident history is rejected; disable it instead. DNS checks measure name-resolution duration separately. Ping commands use bounded timeouts. They do not inspect traffic or user activity.

The dashboard shows a target as unknown before its first measurement, and marks measurements stale when the latest observation is too old. A failed ICMP check may mean filtering or endpoint policy; it does not prove ISP responsibility. Cause assessments remain probable and include confidence. Correlated failures are stored per affected target to preserve evidence rather than merged into a presumed ISP incident.

## Optional ESP8266 Network X source

The ESP8266 is an optional second source. It joins Network X in station mode, checks its Wi-Fi link, gateway, `1.1.1.1`, and reachable IPv4 hosts on its own directly attached subnet, then writes newline-delimited JSON over USB serial. It does not replace or stop the laptop's Network A probe worker. USB collection runs in a separate process; unplugging the board stops Network X updates while the existing RouterGuard server and Network A worker continue.

1. Install the ESP8266 Arduino core and the `ESP8266Ping` library. The firmware uses the core's station API for local IP/subnet information and the ping library for reachability and latency ([ESP8266 station documentation](https://arduino-esp8266.readthedocs.io/en/stable/esp8266wifi/station-class.html), [ESP8266Ping](https://github.com/dancol90/ESP8266Ping)).
2. Open `esp8266/firmware/RouterGuardNode` in Arduino IDE. Copy `config.example.h` to `config.h`, then enter the Network X SSID/password and network label. `config.h` is ignored by Git and is not included in the project ZIP.
3. Select the matching ESP8266 board (for example, NodeMCU 1.0), compile and upload at 115200 baud. Use a data-capable USB cable and note its COM port.
4. Start RouterGuard normally so its existing API is listening at `http://127.0.0.1:8000`.
5. Install the optional collector dependency once: `py -3 -m pip install -r esp8266/requirements.txt`.
6. In a second terminal opened at the project folder, run `py -3 -m esp8266.monitoring_agent --port COM5` (replace `COM5` with the board's actual port).
7. Open **Live Monitoring** or **Overview**. Network X appears in its own ESP8266 panel, separate from Network A.

The serial collector validates each record and posts it to the additive `/api/telemetry/esp8266` endpoint. RouterGuard stores these observations in the new `esp8266_observations` table; it does not add them to or rewrite the existing Network A `measurements` table. The collector is deliberately not started by the RouterGuard server. Stop it or unplug USB to test isolation: Network A monitoring continues independently. Network X scanning is limited to directly attached IPv4 subnets of at most 256 addresses; client isolation or ICMP filtering can hide LAN devices.

## Reports and reliability

Open **Reports**, select dates, and choose **Generate and download**. The generated standalone HTML is stored in `reports/` and available again from the generated reports list.

Observed availability is successful recorded probes divided by all recorded probes in the selected measurement window. Missing observations are excluded; they are not counted as success. Incident records remain target-specific for evidence, while overlapping incident time ranges are unioned for aggregate outage counts, downtime, and MTTR so a correlated failure is not counted once per endpoint. This co-occurrence is evidence, not proof of a shared cause. Incident downtime starts at the first failure in the configured consecutive-failure run and ends at recovery (or the current time). These are observed metrics, not contractual SLA compliance. A 99.5% target corresponds to 216 minutes over 30 days only if the complete period is eligible service time and the contract has no exclusions.

## API

The local JSON API is served from the same origin:

| Method | Endpoint | Purpose |
| --- | --- | --- |
| GET | `/api/health` | Local server/database health |
| GET | `/api/dashboard` | Current targets, measurements, incidents, and metrics |
| GET/POST | `/api/telemetry/esp8266` | Read or ingest source- and network-tagged ESP8266 observations |
| GET/PUT | `/api/settings` | Read and validate persisted settings |
| GET/POST | `/api/targets` | List and create targets |
| PUT/DELETE | `/api/targets/{id}` | Edit or remove a target |
| GET | `/api/measurements?limit=500` | Stored probe history |
| POST | `/api/monitor/start`, `/api/monitor/stop` | Control the single background worker |
| POST | `/api/monitor/probe` | Run and persist one probe for each enabled target |
| GET | `/api/incidents` | Incident list |
| GET | `/api/incidents/{id}` | Incident and supporting measurements/actions |
| POST | `/api/incidents/{id}/acknowledge`, `/resolve`, `/notes` | Persist operator actions |
| GET | `/api/sla?start=...&end=...` | Observed reliability statistics |
| GET/POST | `/api/reports` | List reports or generate a report |
| GET | `/api/reports/{id}` | Download a generated HTML report |

The API accepts JSON, rejects invalid target addresses/settings, uses parameterized SQLite statements, and does not expose command execution. CORS is restricted to the local development frontend origin; the dashboard itself is same-origin. Server logs contain request paths and statuses, not network payloads or credentials.

The assistant endpoints are `GET /api/assistant/status`, `GET /api/assistant/documents`, `POST /api/assistant/chat`, `POST /api/assistant/ingest`, `POST /api/assistant/ingest-builtin`, and `DELETE /api/assistant/documents/{id}`. Document ingestion accepts Markdown, plain text, or HTML up to 1 MB. Chunk vectors and document metadata are stored in additive `rag_documents` and `rag_chunks` tables in the existing SQLite database. Monitoring records remain in their existing tables and are queried directly for each answer. The assistant refuses to answer from absent documents or missing operational observations as if facts were known.

To point RouterGuard at a different local Ollama port, set `$env:ROUTERGUARD_OLLAMA_URL = "http://127.0.0.1:11434"` before launching. Only loopback HTTP endpoints are accepted.

Open the local API reference at `http://127.0.0.1:8000/api/docs`; its OpenAPI document is at `/api/openapi.json`.

## Build the Windows bundle

From PowerShell in the project folder, run:

```powershell
py -3 build_bundle.py
```

This creates one `dist/RouterGuard-Complete-Folder.zip` containing the server, assistant, dashboard, tests, ESP8266 firmware, and optional serial collector. Extract it, open PowerShell in the `RouterGuard` folder, then run `.\Start-RouterGuard.ps1` and visit the localhost URL above. Install Ollama and pull the two models to use the optional assistant. Install `pyserial` only if you use the ESP8266 collector. The database and generated reports are created beside the extracted application on first use.

## Tests and troubleshooting

Run the offline unit tests with:

```powershell
py -3 -m unittest discover -s tests -v
```

The tests use temporary SQLite databases and mocked probes, embeddings, and local-model calls; they do not require Internet access or Ollama. `ping` must be available for real IP/gateway probes (it is included with Windows). DNS resolution uses the operating system resolver. Firewall policy, endpoint ICMP filtering, laptop sleep, and network adapter changes can affect the measurements. The monitor runs only while this local Python process is open.

If port 8000 is occupied, set a different `ROUTERGUARD_PORT` as described above. If the browser shows “Local API unavailable”, confirm the server is running and that the address is `127.0.0.1`. If a gateway is missing, edit the disabled Default gateway target and enter the gateway address shown by `ipconfig`; do not treat it as measured until its first successful probe.

## Privacy and limitations

RouterGuard stores only configured target identifiers, timestamps, probe success/failure, latency, failure reason, incident actions, and generated report metadata. It does not collect browsing history, credentials, packet payloads, or per-user activity. The local dashboard has no authentication; keep it bound to localhost and do not expose the port to an untrusted network. SQLite files and reports are unencrypted and inherit the current Windows account's file permissions.

No physical router SNMP integration is configured by default. Router reachability uses ICMP to the discovered or manually configured gateway. Public IP checks depend on external endpoint reachability, and DNS is measured through the host's configured resolver. Verify those probes on the actual network before using a report in an ISP dispute.
