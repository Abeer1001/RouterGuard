#include <ESP8266WiFi.h>
#include <ESP8266Ping.h>
extern "C" {
#include <ping.h>
}
#include "config.h"

static const uint32_t TELEMETRY_INTERVAL_MS = 30000;
static const uint32_t LAN_SWEEP_INTERVAL_MS = 300000;
static const uint32_t RECONNECT_INTERVAL_MS = 10000;
static const uint8_t PING_BATCH_SIZE = 8;
static const uint32_t BATCH_TIMEOUT_MS = 3000;

struct AsyncProbe {
  ping_option option;
  IPAddress address;
  volatile bool done;
  volatile bool online;
  volatile uint16_t latencyMs;
};

static AsyncProbe lanBatch[PING_BATCH_SIZE];
static volatile uint8_t outstandingProbes = 0;
static String sourceId;
static String bootId;
static uint32_t cycleNumber = 0;
static uint32_t lastTelemetryAt = 0;
static uint32_t lastLanSweepAt = 0;
static uint32_t lastReconnectAt = 0;

uint32_t ipToNumber(const IPAddress& ip) {
  return (static_cast<uint32_t>(ip[0]) << 24) |
         (static_cast<uint32_t>(ip[1]) << 16) |
         (static_cast<uint32_t>(ip[2]) << 8) |
         static_cast<uint32_t>(ip[3]);
}

IPAddress numberToIp(uint32_t value) {
  return IPAddress((value >> 24) & 0xff, (value >> 16) & 0xff,
                   (value >> 8) & 0xff, value & 0xff);
}

String makeCycleId() {
  ++cycleNumber;
  return bootId + "-" + String(cycleNumber);
}

void printJsonString(const String& value);

void emitObservation(const String& cycleId, const String& deviceId,
                     const String& deviceName, const IPAddress* address,
                     bool online, int latencyMs, uint8_t sent,
                     uint8_t received, int rssiDbm) {
  Serial.print(F("{\"schema\":\"routerguard.esp8266.v1\",\"source_id\":"));
  printJsonString(sourceId);
  Serial.print(F(",\"network_id\":")); printJsonString(NETWORK_ID);
  Serial.print(F(",\"cycle_id\":")); printJsonString(cycleId);
  Serial.print(F(",\"device_id\":")); printJsonString(deviceId);
  Serial.print(F(",\"device_name\":")); printJsonString(deviceName);
  Serial.print(F(",\"address\":"));
  if (address) { Serial.print('"'); Serial.print(address->toString()); Serial.print('"'); }
  else Serial.print(F("null"));
  Serial.print(F(",\"online\":")); Serial.print(online ? F("true") : F("false"));
  Serial.print(F(",\"latency_ms\":"));
  if (latencyMs >= 0) Serial.print(latencyMs); else Serial.print(F("null"));
  Serial.print(F(",\"probes_sent\":")); Serial.print(sent);
  Serial.print(F(",\"probes_received\":")); Serial.print(received);
  Serial.print(F(",\"rssi_dbm\":"));
  if (rssiDbm <= 0 && rssiDbm >= -127) Serial.print(rssiDbm); else Serial.print(F("null"));
  Serial.println('}');
}

void printJsonString(const String& value) {
  Serial.print('"');
  for (size_t i = 0; i < value.length(); ++i) {
    const char c = value[i];
    if (c == '"' || c == '\\') { Serial.print('\\'); Serial.print(c); }
    else if (c == '\n') Serial.print(F("\\n"));
    else if (c == '\r') Serial.print(F("\\r"));
    else if (c == '\t') Serial.print(F("\\t"));
    else if (static_cast<uint8_t>(c) >= 0x20) Serial.print(c);
  }
  Serial.print('"');
}

void emitSelfStatus(const String& cycleId) {
  const bool connected = WiFi.status() == WL_CONNECTED;
  IPAddress local = WiFi.localIP();
  emitObservation(cycleId, "esp8266", "ESP8266 monitor",
                  connected ? &local : nullptr, connected, -1, 0, 0,
                  connected ? WiFi.RSSI() : 1);
}

void emitPingResult(const String& cycleId, const String& deviceId,
                    const String& deviceName, const IPAddress& address) {
  const bool received = Ping.ping(address, 1);
  emitObservation(cycleId, deviceId, deviceName, &address, received,
                  received ? Ping.averageTime() : -1, 1, received ? 1 : 0,
                  WiFi.RSSI());
}

void onAsyncPing(void* optionPointer, void* responsePointer) {
  ping_option* option = static_cast<ping_option*>(optionPointer);
  ping_resp* response = static_cast<ping_resp*>(responsePointer);
  AsyncProbe* probe = static_cast<AsyncProbe*>(option->reverse);
  probe->online = response->ping_err != -1;
  probe->latencyMs = probe->online ? static_cast<uint16_t>(response->resp_time) : 0;
  probe->done = true;
  if (outstandingProbes > 0) --outstandingProbes;
}

bool startAsyncPing(AsyncProbe& probe, const IPAddress& address) {
  memset(&probe.option, 0, sizeof(probe.option));
  probe.address = address;
  probe.done = false;
  probe.online = false;
  probe.latencyMs = 0;
  probe.option.count = 1;
  probe.option.ip = address;
  probe.option.coarse_time = 1;
  probe.option.recv_function = onAsyncPing;
  probe.option.sent_function = nullptr;
  probe.option.reverse = &probe;
  ++outstandingProbes;
  if (!ping_start(&probe.option)) {
    --outstandingProbes;
    probe.done = true;
    return false;
  }
  return true;
}

void scanLan(const String& cycleId) {
  if (outstandingProbes) {
    Serial.println(F("# RouterGuard LAN sweep skipped: previous probes are still active"));
    return;
  }
  const IPAddress local = WiFi.localIP();
  const IPAddress mask = WiFi.subnetMask();
  const IPAddress gateway = WiFi.gatewayIP();
  const uint32_t maskValue = ipToNumber(mask);
  const uint32_t hostCapacity = (~maskValue) + 1;
  if (hostCapacity > 256 || hostCapacity < 4) {
    Serial.println(F("# RouterGuard LAN sweep skipped: subnet must contain at most 256 addresses"));
    return;
  }
  const uint32_t network = ipToNumber(local) & maskValue;
  const uint32_t broadcast = network | ~maskValue;
  for (uint32_t candidate = network + 1; candidate < broadcast; ) {
    uint8_t count = 0;
    while (candidate < broadcast && count < PING_BATCH_SIZE) {
      IPAddress address = numberToIp(candidate++);
      if (address == local || address == gateway) continue;
      startAsyncPing(lanBatch[count++], address);
    }
    const uint32_t waitStarted = millis();
    while (outstandingProbes && millis() - waitStarted < BATCH_TIMEOUT_MS) {
      delay(10);
      yield();
    }
    if (outstandingProbes) {
      const uint32_t drainStarted = millis();
      while (outstandingProbes && millis() - drainStarted < 1000) { delay(10); yield(); }
      if (outstandingProbes) {
        Serial.println(F("# RouterGuard LAN sweep aborted: ping callbacks did not drain"));
        return;
      }
    }
    for (uint8_t i = 0; i < count; ++i) {
      if (!lanBatch[i].done) {
        lanBatch[i].done = true;
        lanBatch[i].online = false;
      }
      if (lanBatch[i].online) {
        String ip = lanBatch[i].address.toString();
        String deviceId = "lan-";
        for (size_t j = 0; j < ip.length(); ++j) deviceId += ip[j] == '.' ? '-' : ip[j];
        emitObservation(cycleId, deviceId, "LAN device " + ip,
                        &lanBatch[i].address, true, lanBatch[i].latencyMs, 1, 1,
                        WiFi.RSSI());
      }
    }
    yield();
  }
}

void connectWifi() {
  WiFi.persistent(false);
  WiFi.mode(WIFI_STA);
  WiFi.setAutoReconnect(true);
  WiFi.begin(WIFI_SSID, WIFI_PASSWORD);
  lastReconnectAt = millis();
}

void setup() {
  Serial.begin(115200);
  Serial.setDebugOutput(false);
  delay(50);
  char id[24];
  snprintf(id, sizeof(id), "esp8266-%06X", ESP.getChipId());
  sourceId = id;
  char boot[16];
  snprintf(boot, sizeof(boot), "%08X", ESP.random());
  bootId = boot;
  connectWifi();
}

void loop() {
  const uint32_t current = millis();
  if (WiFi.status() != WL_CONNECTED && current - lastReconnectAt >= RECONNECT_INTERVAL_MS) {
    connectWifi();
  }
  if (current - lastTelemetryAt < TELEMETRY_INTERVAL_MS) {
    delay(100);
    return;
  }

  lastTelemetryAt = current;
  const String cycleId = makeCycleId();
  emitSelfStatus(cycleId);
  if (WiFi.status() == WL_CONNECTED) {
    const IPAddress gateway = WiFi.gatewayIP();
    emitPingResult(cycleId, "gateway", "Network X gateway", gateway);
    emitPingResult(cycleId, "internet-1-1-1-1", "Internet endpoint 1.1.1.1", IPAddress(1, 1, 1, 1));
    if (lastLanSweepAt == 0 || current - lastLanSweepAt >= LAN_SWEEP_INTERVAL_MS) {
      lastLanSweepAt = millis();
      scanLan(cycleId);
      emitSelfStatus(makeCycleId());
    }
  }
  lastTelemetryAt = millis();
}
