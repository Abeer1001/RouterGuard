"""RouterGuard local monitoring server. Python standard library only."""
from __future__ import annotations

import datetime as dt
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import html
import ipaddress
import json
import os
import platform
import re
import socket
import sqlite3
import subprocess
import threading
import time
import urllib.parse
import uuid
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import assistant as rag
from esp8266.telemetry import validate_observation

ROOT = Path(__file__).resolve().parent
DB_PATH = Path(os.environ.get("ROUTERGUARD_DB", ROOT / "data" / "routerguard.sqlite3"))
WEB = ROOT / "web"
LOCK = threading.RLock()
STOP = threading.Event()
WORKER: threading.Thread | None = None
UTC = dt.timezone.utc


def now():
    return dt.datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


@contextmanager
def connect():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(DB_PATH, timeout=10)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    try:
        with db:
            yield db
    finally:
        db.close()


def initialize():
    with connect() as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY,value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS targets(id INTEGER PRIMARY KEY AUTOINCREMENT,name TEXT NOT NULL,address TEXT NOT NULL UNIQUE,type TEXT NOT NULL CHECK(type IN ('gateway','ip','dns')),enabled INTEGER NOT NULL DEFAULT 1,created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS measurements(id INTEGER PRIMARY KEY AUTOINCREMENT,target_id INTEGER NOT NULL REFERENCES targets(id) ON DELETE CASCADE,checked_at TEXT NOT NULL,success INTEGER NOT NULL,latency_ms REAL,reason TEXT);
        CREATE INDEX IF NOT EXISTS idx_measurements_time ON measurements(checked_at);
        CREATE INDEX IF NOT EXISTS idx_measurements_target_time ON measurements(target_id,checked_at);
        CREATE TABLE IF NOT EXISTS incidents(id TEXT PRIMARY KEY,target_id INTEGER NOT NULL REFERENCES targets(id),started_at TEXT NOT NULL,detected_at TEXT NOT NULL,recovered_at TEXT,cause TEXT NOT NULL,confidence TEXT NOT NULL,status TEXT NOT NULL DEFAULT 'active',notes TEXT NOT NULL DEFAULT '',created_at TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS idx_incidents_state ON incidents(status,started_at);
        CREATE TABLE IF NOT EXISTS actions(id INTEGER PRIMARY KEY AUTOINCREMENT,incident_id TEXT NOT NULL REFERENCES incidents(id) ON DELETE CASCADE,action TEXT NOT NULL,note TEXT NOT NULL DEFAULT '',created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS reports(id TEXT PRIMARY KEY,start_at TEXT NOT NULL,end_at TEXT NOT NULL,created_at TEXT NOT NULL,path TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS rag_documents(id INTEGER PRIMARY KEY AUTOINCREMENT,filename TEXT NOT NULL UNIQUE,sha256 TEXT NOT NULL,source_url TEXT,content TEXT NOT NULL,indexed_at TEXT NOT NULL,embedding_model TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS rag_chunks(id INTEGER PRIMARY KEY AUTOINCREMENT,document_id INTEGER NOT NULL REFERENCES rag_documents(id) ON DELETE CASCADE,chunk_index INTEGER NOT NULL,content TEXT NOT NULL,embedding_model TEXT NOT NULL,embedding BLOB NOT NULL,UNIQUE(document_id,chunk_index,embedding_model));
        CREATE INDEX IF NOT EXISTS idx_rag_chunks_model ON rag_chunks(embedding_model,document_id);
        CREATE TABLE IF NOT EXISTS esp8266_observations(id INTEGER PRIMARY KEY AUTOINCREMENT,source_id TEXT NOT NULL,network_id TEXT NOT NULL,cycle_id TEXT NOT NULL,device_id TEXT NOT NULL,device_name TEXT NOT NULL,address TEXT,checked_at TEXT NOT NULL,online INTEGER NOT NULL,latency_ms REAL,probes_sent INTEGER NOT NULL,probes_received INTEGER NOT NULL,rssi_dbm INTEGER,UNIQUE(source_id,network_id,cycle_id,device_id));
        CREATE INDEX IF NOT EXISTS idx_esp8266_observations_source_time ON esp8266_observations(source_id,network_id,checked_at DESC);
        CREATE INDEX IF NOT EXISTS idx_esp8266_observations_device_time ON esp8266_observations(source_id,network_id,device_id,checked_at DESC);
        """)
        defaults = {"interval": "30", "timeout": "2", "threshold": "3", "timezone": "Asia/Calcutta", "running": "false", "assistant_chat_model": rag.DEFAULT_CHAT_MODEL, "assistant_embedding_model": rag.DEFAULT_EMBED_MODEL}
        for k, v in defaults.items():
            db.execute("INSERT OR IGNORE INTO settings VALUES(?,?)", (k, v))
        if not db.execute("SELECT 1 FROM targets LIMIT 1").fetchone():
            gateway = discover_gateway()
            rows = [("Default gateway", gateway or "", "gateway", int(bool(gateway))), ("Cloudflare public endpoint", "1.1.1.1", "ip", 1), ("Google public endpoint", "8.8.8.8", "ip", 1), ("DNS resolution", "example.com", "dns", 1)]
            db.executemany("INSERT INTO targets(name,address,type,enabled,created_at) VALUES(?,?,?,?,?)", [(*r, now()) for r in rows])


def discover_gateway():
    if platform.system() == "Windows":
        try:
            out = subprocess.run(["route", "print", "-4", "0.0.0.0"], capture_output=True, text=True, timeout=3, check=False).stdout
            for line in out.splitlines():
                m = re.match(r"\s*0\.0\.0\.0\s+([\d.]+)\s+", line)
                if m and m.group(1) != "0.0.0.0":
                    return m.group(1)
        except (OSError, subprocess.TimeoutExpired):
            pass
    return None


def discover_lan_devices():
    """Find responding hosts on a small, directly connected private IPv4 subnet."""
    try:
        result = subprocess.run(["arp", "-a"], capture_output=True, text=True, timeout=5, check=False)
    except (OSError, subprocess.TimeoutExpired) as e:
        return {"devices": [], "method": "arp-cache", "message": f"Could not read the local neighbor table: {e}"}
    if result.returncode != 0 and not result.stdout.strip():
        return {"devices": [], "method": "arp-cache", "message": result.stderr.strip() or "The local neighbor table is unavailable."}
    local_addresses = set()
    if platform.system() == "Windows":
        local_addresses = set(re.findall(r"(?im)^\s*Interface:\s*(\d{1,3}(?:\.\d{1,3}){3})", result.stdout))
    devices = _parse_arp_neighbors(result.stdout, local_addresses)
    subnet, interface_ip = discover_private_subnet()
    ping_replies = set()
    if subnet:
        candidates = [str(ip) for ip in subnet.hosts() if str(ip) != interface_ip]
        if candidates:
            with ThreadPoolExecutor(max_workers=min(len(candidates), 64), thread_name_prefix="RouterGuard-discovery") as pool:
                checks = pool.map(lambda address: (address, probe(address, "ip", 0.4)[0]), candidates)
                ping_replies = {address for address, ok in checks if ok}
        try:
            refreshed = subprocess.run(["arp", "-a"], capture_output=True, text=True, timeout=5, check=False)
            devices.update(_parse_arp_neighbors(refreshed.stdout, local_addresses))
        except (OSError, subprocess.TimeoutExpired):
            pass
    for address in ping_replies:
        devices.setdefault(address, {"address": address, "mac": "Unavailable", "entry_type": "ping reply"})
    with connect() as db:
        configured = {r[0] for r in db.execute("SELECT address FROM targets")}
    for device in devices.values():
        device["configured"] = device["address"] in configured
        device["ping_replied"] = device["address"] in ping_replies
        device["name"] = f"LAN device {device['address']}"
    label = str(subnet) if subnet else "not detected"
    return {"devices": sorted(devices.values(), key=lambda item: tuple(int(part) for part in item["address"].split("."))), "method": "local-subnet-ping-and-arp", "subnet": label, "message": f"Checked the directly connected private subnet {label}. Devices that block ping may still appear in the ARP table; hotspot client isolation can prevent discovery."}


def _parse_arp_neighbors(output, local_addresses):
    devices = {}
    row = re.compile(r"(?im)^\s*(\d{1,3}(?:\.\d{1,3}){3})\s+([0-9a-f]{2}(?:[:-][0-9a-f]{2}){5})\s+(dynamic|static)\s*$")
    for address, mac, entry_type in row.findall(output):
        parsed = ipaddress.ip_address(address)
        compact_mac = mac.lower().replace(":", "-")
        if not parsed.is_private or parsed.is_multicast or parsed.is_unspecified or parsed.is_loopback or address in local_addresses or compact_mac == "00-00-00-00-00-00" or int(compact_mac[:2], 16) & 1:
            continue
        devices[address] = {"address": address, "mac": compact_mac, "entry_type": entry_type.lower()}
    return devices


def discover_private_subnet():
    """Only allow active discovery on an on-link private subnet of at most 256 addresses."""
    if platform.system() != "Windows":
        return None, None
    try:
        result = subprocess.run(["route", "print", "-4"], capture_output=True, text=True, timeout=5, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None, None
    lines = result.stdout.splitlines()
    default_interface = None
    for line in lines:
        cols = line.split()
        if len(cols) >= 5 and cols[0] == "0.0.0.0" and cols[2].lower() != "on-link":
            default_interface = cols[3]
            break
    for line in lines:
        cols = line.split()
        if len(cols) < 5 or cols[2].lower() != "on-link":
            continue
        if default_interface and cols[3] != default_interface:
            continue
        try:
            network = ipaddress.IPv4Network(f"{cols[0]}/{cols[1]}", strict=False)
            local_ip = ipaddress.IPv4Address(cols[3])
        except ValueError:
            continue
        if network.is_private and network.num_addresses <= 256 and local_ip in network and not local_ip.is_loopback:
            return network, str(local_ip)
    return None, None


def settings():
    with connect() as db:
        return {r["key"]: r["value"] for r in db.execute("SELECT key,value FROM settings")}


def probe(address, kind, timeout):
    start = time.perf_counter()
    if kind == "dns":
        try:
            socket.getaddrinfo(address, None, type=socket.SOCK_STREAM)
            return True, round((time.perf_counter() - start) * 1000, 2), None
        except socket.gaierror as e:
            return False, None, f"DNS resolution failed: {e}"
        except OSError as e:
            return False, None, f"DNS probe error: {e}"
    command = ["ping", "-n", "1", "-w", str(int(timeout * 1000)), address] if platform.system() == "Windows" else ["ping", "-c", "1", "-W", str(max(1, int(timeout))), address]
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=timeout + 1, check=False)
        output = result.stdout + result.stderr
        if result.returncode != 0:
            return False, None, "Ping failed or timed out" if not output.strip() else output.strip()[-300:]
        match = re.search(r"(?:time[=<]|time\s*[=<])\s*(\d+(?:[.,]\d+)?)\s*ms", output, re.I)
        latency = float(match.group(1).replace(",", ".")) if match else round((time.perf_counter() - start) * 1000, 2)
        return True, latency, None
    except subprocess.TimeoutExpired:
        return False, None, f"Ping exceeded {timeout:g}s timeout"
    except OSError as e:
        return False, None, f"Unable to run ping: {e}"


def classify(db, target_id):
    target = db.execute("SELECT type FROM targets WHERE id=?", (target_id,)).fetchone()
    latest = {r["id"]: r for r in db.execute("""SELECT t.id,t.type,m.success FROM targets t LEFT JOIN measurements m ON m.id=(SELECT id FROM measurements WHERE target_id=t.id ORDER BY checked_at DESC,id DESC LIMIT 1) WHERE t.enabled=1""")}
    others = [r for i, r in latest.items() if i != target_id and r["success"] is not None]
    if target and target["type"] == "dns" and any(r["type"] == "ip" and r["success"] for r in others):
        return "Possible DNS issue", "medium"
    gateway = next((r for r in latest.values() if r["type"] == "gateway"), None)
    public = [r for r in latest.values() if r["type"] == "ip"]
    if gateway and gateway["success"] and len(public) >= 2 and all(not r["success"] for r in public):
        return "Possible ISP or upstream issue", "medium"
    if gateway and not gateway["success"] and public and all(not r["success"] for r in public):
        return "Possible local router, Wi-Fi, power, or LAN issue", "low"
    return "Inconclusive; target-specific failure or ICMP filtering is possible", "low"


def refresh_incident_assessments():
    """Reassess open incidents after a complete probe cycle has fresh cross-target evidence."""
    with connect() as db:
        rows = db.execute("SELECT id,target_id FROM incidents WHERE status!='resolved'").fetchall()
        for incident in rows:
            cause, confidence = classify(db, incident["target_id"])
            db.execute("UPDATE incidents SET cause=?,confidence=? WHERE id=?", (cause, confidence, incident["id"]))


def record(target, checked, ok, latency, reason):
    with connect() as db:
        db.execute("INSERT INTO measurements(target_id,checked_at,success,latency_ms,reason) VALUES(?,?,?,?,?)", (target["id"], checked, int(ok), latency, reason))
        consecutive = db.execute("SELECT success FROM measurements WHERE target_id=? ORDER BY id DESC LIMIT ?", (target["id"], int(settings().get("threshold", 3)))).fetchall()
        threshold = int(settings().get("threshold", 3))
        if not ok and len(consecutive) >= threshold and all(not r[0] for r in consecutive):
            active = db.execute("SELECT id FROM incidents WHERE target_id=? AND status!='resolved'", (target["id"],)).fetchone()
            if not active:
                failures = db.execute("SELECT checked_at FROM measurements WHERE target_id=? AND success=0 ORDER BY id DESC LIMIT ?", (target["id"], threshold)).fetchall()
                start = failures[-1][0]
                cause, conf = classify(db, target["id"])
                db.execute("INSERT INTO incidents VALUES(?,?,?,?,NULL,? ,?,'active','',?)", (uuid.uuid4().hex[:12], target["id"], start, checked, cause, conf, now()))
        if ok:
            db.execute("UPDATE incidents SET recovered_at=?,status='resolved' WHERE target_id=? AND status!='resolved'", (checked, target["id"]))


def probe_targets(targets, timeout):
    """Probe enabled targets concurrently using the existing probe and record paths."""
    if not targets:
        return 0
    with ThreadPoolExecutor(max_workers=min(len(targets), 32), thread_name_prefix="RouterGuard-probe") as pool:
        results = pool.map(lambda target: (target, *probe(target["address"], target["type"], timeout)), targets)
        for target, ok, latency, reason in results:
            record(target, now(), ok, latency, reason)
    return len(targets)


def monitor_loop():
    while not STOP.is_set():
        cfg = settings()
        try:
            with connect() as db:
                targets = [dict(r) for r in db.execute("SELECT * FROM targets WHERE enabled=1 ORDER BY id")]
            if not STOP.is_set():
                probe_targets(targets, max(0.5, min(float(cfg.get("timeout", 2)), 10)))
            refresh_incident_assessments()
        except Exception as e:
            print(f"RouterGuard monitoring cycle error: {e}", flush=True)
        STOP.wait(max(5, min(int(cfg.get("interval", 30)), 3600)))


def start_worker():
    global WORKER
    with LOCK:
        if WORKER is not None and WORKER.is_alive(): return False
        STOP.clear()
        WORKER = threading.Thread(target=monitor_loop, name="RouterGuard-monitor", daemon=True)
        WORKER.start()
        with connect() as db: db.execute("UPDATE settings SET value='true' WHERE key='running'")
        return True


def stop_worker():
    STOP.set()
    with LOCK:
        if WORKER is not None and WORKER.is_alive(): WORKER.join(timeout=2)
        with connect() as db: db.execute("UPDATE settings SET value='false' WHERE key='running'")


def iso_delta(start, end):
    try: return max(0, (dt.datetime.fromisoformat(end.replace("Z", "+00:00")) - dt.datetime.fromisoformat(start.replace("Z", "+00:00"))).total_seconds())
    except (ValueError, TypeError): return 0


def stats(start=None, end=None):
    with connect() as db:
        params=[]; where=""
        if start: where += " AND checked_at>=?"; params.append(start)
        if end: where += " AND checked_at<=?"; params.append(end)
        rows=db.execute("SELECT success,latency_ms,checked_at FROM measurements WHERE 1=1"+where, params).fetchall()
        good=sum(r["success"] for r in rows); bad=len(rows)-good
        lat=[r["latency_ms"] for r in rows if r["latency_ms"] is not None]
        incidents=db.execute("SELECT * FROM incidents WHERE 1=1"+(" AND started_at>=?" if start else "")+(" AND started_at<=?" if end else ""), ([start] if start else [])+([end] if end else [])).fetchall()
        # Keep per-target incident evidence, but union overlapping periods for
        # aggregate outage counts, downtime, and recovery time to avoid counting
        # the same correlated interruption once per failed target.
        periods=sorted((i["started_at"],i["recovered_at"] or now(),bool(i["recovered_at"])) for i in incidents)
        groups=[]
        for began,ended,recovered_flag in periods:
            if groups and began<=groups[-1]["end"]:
                groups[-1]["end"] = ended if iso_delta(ended,groups[-1]["end"])>0 else groups[-1]["end"]
                groups[-1]["all_recovered"] = groups[-1]["all_recovered"] and recovered_flag
            else:
                groups.append({"start":began,"end":ended,"all_recovered":recovered_flag})
        recovered=[iso_delta(g["start"],g["end"]) for g in groups if g["all_recovered"]]
        last=db.execute("SELECT checked_at FROM measurements ORDER BY id DESC LIMIT 1").fetchone()
        return {"measurements":len(rows),"successes":good,"failures":bad,"availability":round(good/len(rows)*100,3) if rows else None,"avg_latency_ms":round(sum(lat)/len(lat),2) if lat else None,"packet_loss_pct":round(bad/len(rows)*100,2) if rows else None,"incidents":len(groups),"active_incidents":sum(not g["all_recovered"] for g in groups),"target_incident_records":len(incidents),"mttr_seconds":round(sum(recovered)/len(recovered),1) if recovered else None,"last_probe":last[0] if last else None,"observed_downtime_seconds":sum(iso_delta(g["start"],g["end"]) for g in groups)}


def snapshot():
    cfg=settings()
    with connect() as db:
        targets=[]
        for t in db.execute("SELECT * FROM targets ORDER BY id"):
            latest=db.execute("SELECT * FROM measurements WHERE target_id=? ORDER BY id DESC LIMIT 1",(t["id"],)).fetchone()
            history=db.execute("SELECT success FROM measurements WHERE target_id=? ORDER BY id DESC LIMIT 12",(t["id"],)).fetchall()
            counts=db.execute("SELECT COUNT(*) AS total,COALESCE(SUM(success),0) AS successes FROM measurements WHERE target_id=?",(t["id"],)).fetchone()
            fails=0
            for h in history:
                if h["success"]: break
                fails+=1
            targets.append({**dict(t),"enabled":bool(t["enabled"]),"latest":dict(latest) if latest else None,"consecutive_failures":fails,"history":[int(h["success"]) for h in reversed(history)],"measurements":counts["total"],"packet_loss_pct":round((counts["total"]-counts["successes"])/counts["total"]*100,2) if counts["total"] else None,"availability_pct":round(counts["successes"]/counts["total"]*100,2) if counts["total"] else None})
        incidents=[dict(i) for i in db.execute("SELECT i.*,t.name AS target_name,t.address AS target_address FROM incidents i JOIN targets t ON t.id=i.target_id ORDER BY i.started_at DESC LIMIT 200")]
        activity=[dict(a) for a in db.execute("SELECT a.*,i.target_id,t.name AS target_name FROM actions a JOIN incidents i ON i.id=a.incident_id JOIN targets t ON t.id=i.target_id ORDER BY a.id DESC LIMIT 30")]
        series=[dict(r) for r in db.execute("SELECT m.id,m.checked_at,m.success,m.latency_ms,m.reason,t.name AS target_name,t.type FROM measurements m JOIN targets t ON t.id=m.target_id ORDER BY m.id DESC LIMIT 500")][::-1]
        esp_observations=[dict(r) for r in db.execute("SELECT * FROM esp8266_observations ORDER BY checked_at DESC,id DESC LIMIT 250")]
        for observation in esp_observations:
            sent=observation["probes_sent"]
            observation["packet_loss_pct"]=round((sent-observation["probes_received"])/sent*100,2) if sent else None
            observation["online"]=bool(observation["online"])
        esp_sources=[]
        for source in db.execute("SELECT source_id,network_id,MAX(checked_at) AS last_seen,COUNT(DISTINCT device_id) AS device_count FROM esp8266_observations GROUP BY source_id,network_id ORDER BY source_id,network_id"):
            item=dict(source)
            latest_agent=db.execute("SELECT online,checked_at FROM esp8266_observations WHERE source_id=? AND network_id=? AND device_id='esp8266' ORDER BY checked_at DESC,id DESC LIMIT 1",(source["source_id"],source["network_id"])).fetchone()
            item["agent_online"]=bool(latest_agent["online"]) if latest_agent else False
            item["agent_checked_at"]=latest_agent["checked_at"] if latest_agent else None
            esp_sources.append(item)
        return {"product":"RouterGuard — Network Intelligence Platform","settings":cfg,"running":bool(WORKER and WORKER.is_alive()),"targets":targets,"incidents":incidents,"activity":activity,"measurements":series,"stats":stats(),"esp8266":{"sources":esp_sources,"observations":esp_observations}}


class Handler(BaseHTTPRequestHandler):
    server_version="RouterGuard/1.0"
    def log_message(self, fmt, *args): print(f"[{now()}] {self.address_string()} {fmt % args}", flush=True)
    def send_json(self, value, status=200):
        raw=json.dumps(value, ensure_ascii=False).encode()
        self.send_response(status); self.send_header("Content-Type","application/json; charset=utf-8"); self.send_header("Content-Length",str(len(raw))); self.send_header("Cache-Control","no-store"); self.end_headers(); self.wfile.write(raw)
    def body(self):
        n=int(self.headers.get("Content-Length",0));
        if n>1_500_000: raise ValueError("Request body too large")
        return json.loads(self.rfile.read(n) or b"{}")
    def do_OPTIONS(self):
        self.send_response(204); self.send_header("Access-Control-Allow-Origin","http://127.0.0.1:5173"); self.send_header("Access-Control-Allow-Methods","GET,POST,PUT,DELETE,OPTIONS"); self.send_header("Access-Control-Allow-Headers","Content-Type"); self.end_headers()
    def do_GET(self):
        path=urllib.parse.urlparse(self.path).path
        try:
            if path=="/api/health": return self.send_json({"ok":True,"product":"RouterGuard","database":str(DB_PATH),"time":now()})
            if path=="/api/openapi.json":
                return self.send_json({"openapi":"3.1.0","info":{"title":"RouterGuard — Network Intelligence Platform API","version":"1.0.0","description":"Local-only router telemetry, incident, reliability, and reporting API."},"servers":[{"url":"http://127.0.0.1:8000"}],"paths":{
                    "/api/health":{"get":{"summary":"Application and database health"}},"/api/dashboard":{"get":{"summary":"Current dashboard data"}},"/api/telemetry/esp8266":{"get":{"summary":"Read ESP8266 source telemetry"},"post":{"summary":"Ingest validated ESP8266 serial telemetry"}},"/api/discovery":{"get":{"summary":"Discover responding devices on the directly connected private IPv4 subnet"}},"/api/settings":{"get":{"summary":"Read settings"},"put":{"summary":"Update validated monitoring settings"}},"/api/targets":{"get":{"summary":"List network targets"},"post":{"summary":"Create a validated target"}},"/api/targets/{id}":{"put":{"summary":"Update a target"},"delete":{"summary":"Remove an unused target"}},"/api/measurements":{"get":{"summary":"Read stored probe history"}},"/api/monitor/start":{"post":{"summary":"Start the single monitoring worker"}},"/api/monitor/stop":{"post":{"summary":"Stop monitoring"}},"/api/monitor/probe":{"post":{"summary":"Run one immediate probe cycle"}},"/api/incidents":{"get":{"summary":"List persisted incidents"}},"/api/incidents/{id}":{"get":{"summary":"Read incident evidence and actions"}},"/api/incidents/{id}/acknowledge":{"post":{"summary":"Acknowledge an incident"}},"/api/incidents/{id}/resolve":{"post":{"summary":"Resolve an incident"}},"/api/incidents/{id}/notes":{"post":{"summary":"Add a persisted operator note"}},"/api/sla":{"get":{"summary":"Calculate observed reliability metrics"}},"/api/reports":{"get":{"summary":"List generated reports"},"post":{"summary":"Generate an HTML report"}},"/api/reports/{id}":{"get":{"summary":"Download generated HTML report"}},"/api/assistant/status":{"get":{"summary":"Check local Ollama and RAG index status"}},"/api/assistant/documents":{"get":{"summary":"List indexed knowledge documents"}},"/api/assistant/ingest":{"post":{"summary":"Chunk and embed a local text document"}},"/api/assistant/ingest-builtin":{"post":{"summary":"Index bundled RouterGuard networking guides"}},"/api/assistant/chat":{"post":{"summary":"Answer using retrieved documents and structured monitoring evidence"}},"/api/assistant/documents/{id}":{"delete":{"summary":"Remove a document and its vector chunks"}}}})
            if path=="/api/docs":
                doc=b'<!doctype html><meta charset=utf-8><title>RouterGuard API</title><style>body{font:16px system-ui;max-width:900px;margin:40px auto;color:#182438}code{background:#f1f3f7;padding:3px 6px;border-radius:4px}li{margin:10px}</style><h1>RouterGuard API</h1><p>Local API reference. OpenAPI JSON: <a href="/api/openapi.json">/api/openapi.json</a></p><ul><li>GET <code>/api/health</code>, <code>/api/dashboard</code>, <code>/api/telemetry/esp8266</code> (GET/POST), <code>/api/settings</code>, <code>/api/targets</code>, <code>/api/measurements</code>, <code>/api/incidents</code>, <code>/api/sla</code>, <code>/api/reports</code></li><li>GET <code>/api/assistant/status</code>, <code>/api/assistant/documents</code></li><li>PUT <code>/api/settings</code>, <code>/api/targets/{id}</code></li><li>POST <code>/api/monitor/start</code>, <code>/api/monitor/stop</code>, <code>/api/monitor/probe</code>, <code>/api/targets</code>, <code>/api/reports</code>, <code>/api/assistant/chat</code>, <code>/api/assistant/ingest</code>, <code>/api/assistant/ingest-builtin</code></li><li>POST <code>/api/incidents/{id}/acknowledge</code>, <code>/resolve</code>, <code>/notes</code></li><li>DELETE <code>/api/targets/{id}</code>, <code>/api/assistant/documents/{id}</code></li></ul><p>All services bind to localhost. Requests use JSON. Invalid inputs return a JSON error and a 4xx status.</p>'
                self.send_response(200); self.send_header("Content-Type","text/html; charset=utf-8"); self.send_header("Content-Length",str(len(doc))); self.end_headers(); self.wfile.write(doc); return
            if path=="/api/dashboard": return self.send_json(snapshot())
            if path=="/api/telemetry/esp8266": return self.send_json(snapshot()["esp8266"])
            if path=="/api/settings": return self.send_json(settings())
            if path=="/api/discovery": return self.send_json(discover_lan_devices())
            if path=="/api/assistant/status": return self.send_json(rag.model_status(connect))
            if path=="/api/assistant/documents": return self.send_json(rag.list_documents(connect))
            if path=="/api/targets":
                with connect() as db: return self.send_json([dict(r) for r in db.execute("SELECT * FROM targets ORDER BY id")])
            if path=="/api/measurements":
                q=urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query); limit=min(int(q.get("limit",[500])[0]),5000)
                with connect() as db: return self.send_json([dict(r) for r in db.execute("SELECT m.*,t.name AS target_name FROM measurements m JOIN targets t ON t.id=m.target_id ORDER BY m.id DESC LIMIT ?",(limit,))])
            if path=="/api/incidents": return self.send_json(snapshot()["incidents"])
            if path=="/api/sla":
                q=urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query); return self.send_json(stats(q.get("start",[None])[0],q.get("end",[None])[0]))
            if path.startswith("/api/incidents/"):
                ident=path.rsplit("/",1)[-1]
                with connect() as db:
                    inc=db.execute("SELECT i.*,t.name AS target_name,t.address AS target_address FROM incidents i JOIN targets t ON t.id=i.target_id WHERE i.id=?",(ident,)).fetchone()
                    if not inc: return self.send_json({"error":"Incident not found"},404)
                    measurements=[dict(r) for r in db.execute("SELECT * FROM measurements WHERE target_id=? AND checked_at>=? AND checked_at<=? ORDER BY id",(inc["target_id"],inc["started_at"],inc["recovered_at"] or now()))]
                    actions=[dict(r) for r in db.execute("SELECT * FROM actions WHERE incident_id=? ORDER BY id",(ident,))]
                    return self.send_json({"incident":dict(inc),"measurements":measurements,"actions":actions})
            if path.startswith("/api/reports/"):
                ident=path.rsplit("/",1)[-1]
                with connect() as db: row=db.execute("SELECT path FROM reports WHERE id=?",(ident,)).fetchone()
                if not row or not Path(row["path"]).is_file(): return self.send_json({"error":"Report not found"},404)
                raw=Path(row["path"]).read_bytes(); self.send_response(200); self.send_header("Content-Type","text/html; charset=utf-8"); self.send_header("Content-Disposition",f'attachment; filename="routerguard-report-{ident}.html"'); self.send_header("Content-Length",str(len(raw))); self.end_headers(); self.wfile.write(raw); return
            if path=="/api/reports":
                with connect() as db: return self.send_json([dict(r) for r in db.execute("SELECT id,start_at,end_at,created_at FROM reports ORDER BY created_at DESC")])
            if path=="/" or not path.startswith("/api/"):
                file=WEB/ ("index.html" if path=="/" else path.lstrip("/"))
                if not file.resolve().is_relative_to(WEB.resolve()) or not file.is_file(): return self.send_json({"error":"Not found"},404)
                typ="text/html" if file.suffix==".html" else "text/javascript" if file.suffix==".js" else "text/css" if file.suffix==".css" else "application/octet-stream"
                raw=file.read_bytes(); self.send_response(200); self.send_header("Content-Type",typ+"; charset=utf-8"); self.send_header("Content-Length",str(len(raw))); self.end_headers(); self.wfile.write(raw); return
            self.send_json({"error":"Not found"},404)
        except (ValueError,sqlite3.Error) as e: self.send_json({"error":str(e)},400)
    def do_POST(self):
        path=urllib.parse.urlparse(self.path).path
        try:
            body=self.body()
            if path=="/api/telemetry/esp8266":
                observation=validate_observation(body)
                checked=now()
                with connect() as db:
                    cur=db.execute("INSERT OR IGNORE INTO esp8266_observations(source_id,network_id,cycle_id,device_id,device_name,address,checked_at,online,latency_ms,probes_sent,probes_received,rssi_dbm) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",(observation["source_id"],observation["network_id"],observation["cycle_id"],observation["device_id"],observation["device_name"],observation["address"],checked,int(observation["online"]),observation["latency_ms"],observation["probes_sent"],observation["probes_received"],observation["rssi_dbm"]))
                    row=db.execute("SELECT id,checked_at FROM esp8266_observations WHERE source_id=? AND network_id=? AND cycle_id=? AND device_id=?",(observation["source_id"],observation["network_id"],observation["cycle_id"],observation["device_id"])).fetchone()
                return self.send_json({"stored":bool(cur.rowcount),"id":row["id"],"source_id":observation["source_id"],"network_id":observation["network_id"],"device_id":observation["device_id"],"checked_at":row["checked_at"]},201 if cur.rowcount else 200)
            if path=="/api/monitor/start": start_worker(); return self.send_json({"running":True})
            if path=="/api/monitor/stop": stop_worker(); return self.send_json({"running":False})
            if path=="/api/monitor/probe":
                with connect() as db: targets=[dict(r) for r in db.execute("SELECT * FROM targets WHERE enabled=1")]
                cfg=settings()
                probed=probe_targets(targets,max(.5,min(float(cfg.get("timeout",2)),10)))
                refresh_incident_assessments()
                return self.send_json({"probed":probed})
            if path=="/api/assistant/chat":
                return self.send_json(rag.answer(connect, body.get("messages")))
            if path=="/api/assistant/ingest":
                filename=body.get("filename"); content=body.get("content")
                if not isinstance(filename,str) or not isinstance(content,str): return self.send_json({"error":"Provide a document filename and UTF-8 text content"},422)
                result=rag.ingest_document(connect,filename,content)
                return self.send_json(result,201)
            if path=="/api/assistant/ingest-builtin":
                return self.send_json({"documents":rag.ingest_builtins(connect)},201)
            if path=="/api/targets":
                name=str(body.get("name","")).strip(); address=str(body.get("address","")).strip(); kind=body.get("type")
                if not name or len(name)>80 or kind not in ("gateway","ip","dns"): return self.send_json({"error":"Name and a valid target type are required"},422)
                if kind in ("ip","gateway"):
                    try: ipaddress.ip_address(address)
                    except ValueError: return self.send_json({"error":"Enter a valid IPv4 or IPv6 address"},422)
                elif not re.fullmatch(r"(?=.{1,253}$)(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)(?:\.(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?))*",address): return self.send_json({"error":"Enter a valid DNS hostname"},422)
                with connect() as db:
                    cur=db.execute("INSERT INTO targets(name,address,type,enabled,created_at) VALUES(?,?,?,?,?)",(name,address,kind,int(body.get("enabled",True)),now()))
                    return self.send_json({"id":cur.lastrowid,"name":name,"address":address,"type":kind,"enabled":bool(body.get("enabled",True))},201)
            if path=="/api/reports":
                start=str(body.get("start", (dt.datetime.now(UTC)-dt.timedelta(days=30)).date().isoformat()+"T00:00:00Z")); end=str(body.get("end",now()))
                if iso_delta(start,end)<=0: return self.send_json({"error":"End must be after start"},422)
                data=stats(start,end)
                with connect() as db: inc=[dict(r) for r in db.execute("SELECT i.*,t.name target_name,t.address target_address FROM incidents i JOIN targets t ON t.id=i.target_id WHERE started_at>=? AND started_at<=? ORDER BY started_at",(start,end))]
                ident=uuid.uuid4().hex[:12]; out=ROOT/"reports"/f"{ident}.html"; out.parent.mkdir(exist_ok=True)
                pct=f"{data['availability']:.3f}%" if data["availability"] is not None else "Unavailable (no measurements)"
                trs="".join(f"<tr><td>{html.escape(i['target_name'])}</td><td>{html.escape(i['started_at'])}</td><td>{html.escape(i['recovered_at'] or 'Ongoing')}</td><td>{html.escape(i['cause'])}</td><td>{html.escape(i['confidence'])}</td></tr>" for i in inc)
                doc=f"<!doctype html><meta charset=utf-8><title>RouterGuard — Network Intelligence Platform report</title><style>body{{font:16px system-ui;max-width:1000px;margin:40px auto;color:#17243b}}table{{border-collapse:collapse;width:100%}}td,th{{padding:10px;border-bottom:1px solid #ddd;text-align:left}}.warning{{background:#fff4d2;padding:14px}}</style><h1>RouterGuard — Network Intelligence Platform</h1><h2>Observed monitoring report</h2><p>Period: {html.escape(start)} — {html.escape(end)}</p><p>Generated: {now()}</p><h3>Availability: {pct}</h3><p>Observed measurements: {data['measurements']}; successful: {data['successes']}; failed: {data['failures']}. Availability is successful probes divided by recorded probes in this period; gaps are excluded.</p><p>Detected incidents: {data['incidents']}; observed incident downtime: {data['observed_downtime_seconds']} seconds; MTTR: {data['mttr_seconds'] if data['mttr_seconds'] is not None else 'Unavailable'} seconds.</p><div class=warning>Observed availability is not contractual SLA compliance. The business target is 99.5%; over 30 days it represents 216 minutes only when the full period is eligible service time and no exclusions apply. ICMP filtering and missing observations can affect these results.</div><h3>Incident evidence</h3><table><tr><th>Target</th><th>Start</th><th>Recovery</th><th>Assessment</th><th>Confidence</th></tr>{trs or '<tr><td colspan=5>No incidents recorded in this period.</td></tr>'}</table><p>RouterGuard — Real-Time Router Telemetry, Anomaly Detection &amp; Root Cause Analysis</p>"
                out.write_text(doc,encoding="utf-8")
                with connect() as db: db.execute("INSERT INTO reports VALUES(?,?,?,?,?)",(ident,start,end,now(),str(out)))
                return self.send_json({"id":ident,"download":f"/api/reports/{ident}","created_at":now()},201)
            if path.startswith("/api/incidents/"):
                bits=path.strip("/").split("/"); ident=bits[2]; action=bits[3] if len(bits)>3 else ""
                if action not in ("acknowledge","resolve","notes"): return self.send_json({"error":"Unknown incident action"},404)
                with connect() as db:
                    row=db.execute("SELECT id FROM incidents WHERE id=?",(ident,)).fetchone()
                    if not row: return self.send_json({"error":"Incident not found"},404)
                    note=str(body.get("note", ""))[:2000]
                    if action=="acknowledge": db.execute("UPDATE incidents SET status='acknowledged' WHERE id=? AND status='active'",(ident,)); event="acknowledged"
                    elif action=="resolve": db.execute("UPDATE incidents SET status='resolved',recovered_at=COALESCE(recovered_at,?) WHERE id=?",(now(),ident)); event="resolved"
                    else: event="note added"
                    db.execute("INSERT INTO actions(incident_id,action,note,created_at) VALUES(?,?,?,?)",(ident,event,note,now()))
                    if action=="notes": db.execute("UPDATE incidents SET notes=notes||? WHERE id=?",("\n"+note if note else "",ident))
                return self.send_json({"ok":True,"action":event})
            self.send_json({"error":"Not found"},404)
        except sqlite3.IntegrityError as e: self.send_json({"error":"Duplicate target address or invalid relationship: "+str(e)},409)
        except rag.AssistantError as e: self.send_json({"error":str(e)},e.status)
        except (ValueError,TypeError,sqlite3.Error) as e: self.send_json({"error":str(e)},400)
    def do_PUT(self):
        path=urllib.parse.urlparse(self.path).path
        try:
            b=self.body()
            if path=="/api/settings":
                constraints={"interval":(5,3600),"timeout":(1,10),"threshold":(1,20)}
                with connect() as db:
                    for key,(lo,hi) in constraints.items():
                        if key in b:
                            val=int(b[key])
                            if not lo<=val<=hi: return self.send_json({"error":f"{key} must be between {lo} and {hi}"},422)
                            db.execute("INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",(key,str(val)))
                    if "timezone" in b:
                        tz=str(b["timezone"]).strip()
                        if not tz or len(tz)>80: return self.send_json({"error":"Timezone label is required"},422)
                        if not re.fullmatch(r"(?:UTC|[A-Za-z0-9_+-]+(?:/[A-Za-z0-9_+-]+)+)",tz): return self.send_json({"error":"Enter an IANA timezone such as Asia/Calcutta or America/New_York"},422)
                        try: ZoneInfo(tz)
                        except (ZoneInfoNotFoundError, ValueError):
                            # Some Windows Python installs lack the optional IANA
                            # database. The browser has its own timezone database.
                            if tz != "UTC" and "/" not in tz: return self.send_json({"error":"Enter an IANA timezone such as Asia/Calcutta or America/New_York"},422)
                        db.execute("INSERT INTO settings VALUES('timezone',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",(tz,))
                    for key in ("assistant_chat_model", "assistant_embedding_model"):
                        body_key = "assistantChatModel" if key == "assistant_chat_model" else "assistantEmbeddingModel"
                        if body_key in b:
                            model = str(b[body_key]).strip()
                            if not re.fullmatch(r"[A-Za-z0-9_.-]+(?::[A-Za-z0-9_.-]+)?", model) or len(model)>100:
                                return self.send_json({"error":"Model names may contain letters, digits, dot, underscore, hyphen, and one optional tag separated by a colon."},422)
                            db.execute("INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",(key,model))
                return self.send_json(settings())
            m=re.fullmatch(r"/api/targets/(\d+)",path)
            if m:
                tid=int(m.group(1)); name=str(b.get("name","")).strip(); address=str(b.get("address","")).strip(); kind=b.get("type")
                if not name or kind not in ("gateway","ip","dns"): return self.send_json({"error":"Name and valid target type are required"},422)
                if kind in ("gateway","ip"):
                    try: ipaddress.ip_address(address)
                    except ValueError: return self.send_json({"error":"Enter a valid IP address"},422)
                elif not re.fullmatch(r"(?=.{1,253}$)(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)(?:\.(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?))*",address): return self.send_json({"error":"Enter a valid DNS hostname"},422)
                with connect() as db:
                    cur=db.execute("UPDATE targets SET name=?,address=?,type=?,enabled=? WHERE id=?",(name,address,kind,int(bool(b.get("enabled",True))),tid))
                    if not cur.rowcount: return self.send_json({"error":"Target not found"},404)
                return self.send_json({"ok":True})
            self.send_json({"error":"Not found"},404)
        except sqlite3.IntegrityError as e: self.send_json({"error":"Duplicate target address: "+str(e)},409)
        except (ValueError,sqlite3.Error) as e: self.send_json({"error":str(e)},400)
    def do_DELETE(self):
        doc_match=re.fullmatch(r"/api/assistant/documents/(\d+)",urllib.parse.urlparse(self.path).path)
        if doc_match:
            try:
                if not rag.delete_document(connect,int(doc_match.group(1))): return self.send_json({"error":"Document not found"},404)
                return self.send_json({"ok":True})
            except sqlite3.Error as e: return self.send_json({"error":str(e)},400)
        m=re.fullmatch(r"/api/targets/(\d+)",urllib.parse.urlparse(self.path).path)
        if not m: return self.send_json({"error":"Not found"},404)
        try:
            with connect() as db:
                tid=int(m.group(1));
                target=db.execute("SELECT type FROM targets WHERE id=?",(tid,)).fetchone()
                if target and target["type"]=="gateway": return self.send_json({"error":"The gateway target is protected. Disable it instead of deleting it."},409)
                if db.execute("SELECT 1 FROM incidents WHERE target_id=? LIMIT 1",(tid,)).fetchone(): return self.send_json({"error":"Target has incident history and cannot be deleted. Disable it instead."},409)
                cur=db.execute("DELETE FROM targets WHERE id=?",(tid,))
                if not cur.rowcount: return self.send_json({"error":"Target not found"},404)
            self.send_json({"ok":True})
        except sqlite3.Error as e: self.send_json({"error":str(e)},400)


def main():
    initialize()
    port = int(os.environ.get("PORT", os.environ.get("ROUTERGUARD_PORT", "8000")))
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    server.daemon_threads=True
    print(f"RouterGuard — Network Intelligence Platform listening on port {port}")
    print(f"SQLite database: {DB_PATH}")
    try: server.serve_forever()
    except KeyboardInterrupt: print("Stopping RouterGuard…")
    finally: stop_worker(); server.server_close()


if __name__=="__main__": main()
