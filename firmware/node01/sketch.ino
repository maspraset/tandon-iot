// Node 1: tandon bawah dan pompa (ESP32 di Wokwi)
// Proteksi L0 berjalan di task FreeRTOS sendiri, terpisah dari jaringan, sehingga tetap aktif saat offline.
#include <WiFi.h>
#include <WiFiClientSecure.h>
#include <MQTT.h>
#include <ArduinoJson.h>
#include <Preferences.h>
#include <sys/time.h>
#include <esp_timer.h>
#include <psa/crypto.h>                        // antarmuka kripto yang sama di core ESP32 3.x dan 4.x
#include <mbedtls/base64.h>
#include "secrets.h"                           // NODE_ID, MQTT_HOST, MQTT_PASS, CA_CERT, GW_PUBKEY_PEM

#define FW_VERSION "2.2.0"
#define TOPIC(kind) "tandon/gw01/" NODE_ID "/" kind
const char TOPIC_TELEMETRY[] = TOPIC("telemetry"), TOPIC_EVENT[] = TOPIC("event"), TOPIC_STATUS[] = TOPIC("status");
const char TOPIC_ACK[] = TOPIC("ack"), TOPIC_CMD[] = TOPIC("cmd"), TOPIC_PING[] = TOPIC("ping"), TOPIC_PONG[] = TOPIC("pong");

// ---------- Pin dan ambang (Bab 1.3.2 dan 4.1.1) ----------
const uint8_t PIN_TRIG = 5, PIN_ECHO = 18, PIN_AMPS = 34, PIN_PUMP = 26;
const float TANK_CM = 100, DIST_MIN_CM = 2, DIST_MAX_CM = 110;
const float DRY_PCT = 15, DRY_CLEAR_PCT = 25;  // kerja kering: pasang < 15%, lepas >= 25%
const float AMPS_LOW = 1.2f, AMPS_HIGH = 3.9f; // 40% dan 130% dari 3,0 A
const uint32_t INRUSH_MS = 2000, UNDER_MS = 2000, OVER_MS = 1000, TTL_MAX_S = 10;
enum Lockout : uint8_t { NONE = 0, LOCK_LEVEL = 1, LOCK_CURRENT = 2 };

void onSensorFault(float cm);
void onSensorOk();

struct Event { char type[18]; char detail[12]; float level; float amps; uint32_t up; };
struct CmdMsg { char json[640]; };

SemaphoreHandle_t stateLock;                   // melindungi keadaan L0 dari task jaringan
QueueHandle_t eventQ, cmdQ;
struct Guard { Guard() { xSemaphoreTakeRecursive(stateLock, portMAX_DELAY); } ~Guard() { xSemaphoreGiveRecursive(stateLock); } };

WiFiClientSecure net;                          // seluruh byte MQTT melewati TLS
MQTTClient mqtt(1024);
Preferences prefs;
psa_key_id_t gwKey = 0, sessionKey = 0;

uint32_t bootId = 0, seqNo = 0, lastCmdSeq = 0;
uint32_t telemetryMs = 5000, lastTelemetryMs = 0, lastSyncMs = 0, retryAtMs = 0, retryWaitMs = 1000;
float lastSentLevel = -100, rttMs = -1;
volatile bool sendNow = false;                 // minta telemetri segera setelah aktuator berubah

// Jam simulasi Wokwi melambat atau berhenti bila komputer sibuk, jadi jam node diselaraskan ke jam gateway
// tepat sebelum setiap telemetri lewat ping/pong: titik tengah perjalanan ping dianggap bersamaan dengan cap
// waktu gateway. Di antara dua ping, jam node diteruskan dengan perkiraan laju simulasi (clockRate).
int64_t syncUs = 0; double syncMs = 0, clockRate = 1; bool pinging = false, resend = false; uint32_t lastPingMs = 0;
uint64_t nowMs() {
  if (syncUs) return (uint64_t)(syncMs + (esp_timer_get_time() - syncUs) / 1000.0 * clockRate);
  timeval tv; gettimeofday(&tv, nullptr);
  return (uint64_t)tv.tv_sec * 1000 + tv.tv_usec / 1000;
}
void syncClock(int64_t sentUs, double gatewayMs) {
  int64_t trip = esp_timer_get_time() - sentUs, mid = sentUs + trip / 2;
  if (sentUs <= 0 || trip < 0 || trip > 5000000 || gatewayMs <= 0) return;
  if (syncUs && mid > syncUs) {
    double r = (gatewayMs - syncMs) / ((mid - syncUs) / 1000.0);
    clockRate = (r > 0.9 && r < 2.0) ? 0.7 * clockRate + 0.3 * r : 1.0;   // di luar itu: simulasi sempat berhenti
  }
  syncUs = mid; syncMs = gatewayMs; lastSyncMs = millis(); pinging = false;
  rttMs = trip / 1000.0 * clockRate;
}

// ---------- Level: HC-SR04 5 Hz, moving average N=5 ----------
volatile float levelRaw = 0, levelAvg = 0;
volatile bool sensorFault = false;
float win[5]; uint8_t winN = 0, winI = 0, badCount = 0, goodCount = 0;

float readDistanceCm() {
  digitalWrite(PIN_TRIG, LOW);  delayMicroseconds(2);
  digitalWrite(PIN_TRIG, HIGH); delayMicroseconds(10);
  digitalWrite(PIN_TRIG, LOW);
  uint32_t us = pulseIn(PIN_ECHO, HIGH, 30000);
  return us == 0 ? -1.0f : us / 58.0f;         // -1 = tidak ada gema
}

void queueEvent(const char* type, const char* detail, float amps) {
  Event e{}; strlcpy(e.type, type, sizeof e.type); strlcpy(e.detail, detail, sizeof e.detail);
  e.level = levelAvg; e.amps = amps; e.up = millis();
  xQueueSend(eventQ, &e, 0);
}

// Mengembalikan true bila pembacaan sah. Fault setelah 3 pembacaan buruk, pulih setelah 3 pembacaan baik.
bool updateLevel(float cm) {
  if (cm < DIST_MIN_CM || cm > DIST_MAX_CM) {
    goodCount = 0;
    if (badCount < 3 && ++badCount == 3) { sensorFault = true; onSensorFault(cm); }
    return false;
  }
  badCount = 0;
  levelRaw = constrain((TANK_CM - cm) * 100.0f / TANK_CM, 0.0f, 100.0f);
  win[winI] = levelRaw; winI = (winI + 1) % 5; if (winN < 5) winN++;
  float s = 0; for (uint8_t i = 0; i < winN; i++) s += win[i];
  levelAvg = s / winN;
  if (sensorFault && ++goodCount >= 3) { sensorFault = false; goodCount = 0; onSensorOk(); }
  return true;
}

// ---------- L0 Node 1: pompa dengan lease, lockout level, lockout arus ----------
volatile Lockout lockout = NONE;
volatile bool pumpOn = false;
volatile uint32_t pumpOnMs = 0, leaseUntilMs = 0;
volatile float pumpAmps = 0;
uint8_t lowCount = 0; uint32_t underMs = 0, overMs = 0;

void setPump(bool on, uint32_t ttlS) {
  Guard g;
  digitalWrite(PIN_PUMP, on ? HIGH : LOW);
  if (on) { leaseUntilMs = millis() + ttlS * 1000; if (!pumpOn) { pumpOnMs = millis(); underMs = overMs = 0; } }
  if (on != pumpOn) { pumpOn = on; sendNow = true; Serial.printf("[L0] pompa %s up_ms=%lu\n", on ? "ON" : "OFF", (unsigned long)millis()); }
}

void trip(Lockout kind, const char* type, const char* detail) {
  uint32_t tDetect = millis();
  setPump(false, 0);
  uint32_t tRelay = millis();
  lockout = kind;
  if (kind == LOCK_CURRENT) prefs.putUChar("lock", LOCK_CURRENT);      // persisten di NVS
  Serial.printf("[L0] %s t_detect=%lu t_relay=%lu\n", type, (unsigned long)tDetect, (unsigned long)tRelay);
  queueEvent(type, detail, pumpAmps); sendNow = true;
}

// Dipanggil setiap 200 ms; trip memakai pembacaan mentah, bukan moving average.
void checkDryRun(float rawPct, float amps) {
  lowCount = (rawPct < DRY_PCT) ? min(lowCount + 1, 3) : 0;
  bool under = pumpOn && millis() - pumpOnMs > INRUSH_MS && amps < AMPS_LOW;
  underMs = under ? underMs + 200 : 0;
  if (lockout == NONE && lowCount >= 3)      trip(LOCK_LEVEL, "dry_run", "level");
  if (lockout == NONE && underMs > UNDER_MS) trip(LOCK_CURRENT, "dry_run", "arus");
  if (lockout == LOCK_LEVEL && levelAvg >= DRY_CLEAR_PCT) {
    lockout = NONE; sendNow = true;
    Serial.println("[L0] lockout level dilepas"); queueEvent("recovered", "level", amps);
  }
}

// Dipanggil setiap 100 ms.
void checkOverCurrent(float amps) {
  bool over = pumpOn && millis() - pumpOnMs > INRUSH_MS && amps > AMPS_HIGH;
  overMs = over ? overMs + 100 : 0;
  if (lockout == NONE && overMs > OVER_MS) trip(LOCK_CURRENT, "over_current", "arus");
}

void onSensorFault(float cm) {
  setPump(false, 0); sendNow = true;
  Serial.printf("[L0] sensor_fault jarak=%.1f cm, pompa OFF\n", cm);
  queueEvent("sensor_fault", cm < 0 ? "tanpa gema" : "rentang", pumpAmps);
}
void onSensorOk() { sendNow = true; Serial.println("[L0] sensor pulih"); queueEvent("recovered", "sensor", pumpAmps); }

void taskL0(void*) {
  TickType_t wake = xTaskGetTickCount();
  for (bool levelTurn = true;; levelTurn = !levelTurn) {
    float amps = analogRead(PIN_AMPS) * 5.0f / 4095.0f;                // potensiometer, skala 0-5 A
    float cm = levelTurn ? readDistanceCm() : 0;
    {
      Guard g;
      pumpAmps = amps;
      if (levelTurn && updateLevel(cm)) checkDryRun(levelRaw, amps);
      checkOverCurrent(amps);
      if (pumpOn && (int32_t)(millis() - leaseUntilMs) >= 0) {
        Serial.printf("[L0] lease expired up_ms=%lu\n", (unsigned long)millis());
        setPump(false, 0);
      }
    }
    vTaskDelayUntil(&wake, pdMS_TO_TICKS(100));
  }
}

// ---------- Kunci sesi dan perintah terautentikasi (HMAC-SHA256) ----------
char sealedKey[360] = "";                      // kunci sesi terenkripsi untuk gateway (Base64); aslinya hanya di RAM

psa_key_id_t importKey(psa_key_type_t type, psa_key_usage_t use, psa_algorithm_t alg, const uint8_t* data, size_t n) {
  psa_key_attributes_t a = PSA_KEY_ATTRIBUTES_INIT; psa_key_id_t id = 0;
  psa_set_key_type(&a, type); psa_set_key_usage_flags(&a, use); psa_set_key_algorithm(&a, alg);
  return psa_import_key(&a, data, n, &id) == PSA_SUCCESS ? id : 0;
}

// Kunci publik RSA-2048 gateway: PEM -> DER; 24 byte pertama adalah kepala SubjectPublicKeyInfo.
bool loadGatewayKey() {
  const char* b = strstr(GW_PUBKEY_PEM, "KEY-----"); const char* e = strstr(GW_PUBKEY_PEM, "-----END");
  uint8_t der[320]; size_t n = 0;
  if (!b || !e || psa_crypto_init() != PSA_SUCCESS) return false;
  b += 8;
  if (mbedtls_base64_decode(der, sizeof der, &n, (const uint8_t*)b, e - b) != 0 || n != 294) return false;
  gwKey = importKey(PSA_KEY_TYPE_RSA_PUBLIC_KEY, PSA_KEY_USAGE_ENCRYPT, PSA_ALG_RSA_OAEP(PSA_ALG_SHA_256), der + 24, n - 24);
  return gwKey != 0;
}

// Sekali per boot: buat kunci sesi acak, lalu enkripsi untuk gateway. Label OAEP mengikatnya ke node dan
// boot ini, jadi hanya gateway yang bisa membukanya dan kiriman lama tidak bisa dipakai ulang.
bool makeSession() {
  uint32_t t0 = micros();
  char label[40]; uint8_t secret[32], sealed[256]; size_t n = 0;
  snprintf(label, sizeof label, "%s|%lu", NODE_ID, (unsigned long)bootId);
  esp_fill_random(secret, sizeof secret);
  psa_status_t st = psa_asymmetric_encrypt(gwKey, PSA_ALG_RSA_OAEP(PSA_ALG_SHA_256), secret, sizeof secret,
                                           (const uint8_t*)label, strlen(label), sealed, sizeof sealed, &n);
  if (st != PSA_SUCCESS) { Serial.printf("[SEC] enkripsi kunci sesi gagal: %d\n", (int)st); return false; }
  sessionKey = importKey(PSA_KEY_TYPE_HMAC, PSA_KEY_USAGE_VERIFY_MESSAGE, PSA_ALG_HMAC(PSA_ALG_SHA_256), secret, sizeof secret);
  memset(secret, 0, sizeof secret);
  if (!sessionKey || mbedtls_base64_encode((uint8_t*)sealedKey, sizeof sealedKey, &n, sealed, sizeof sealed) != 0) return false;
  Serial.printf("[SEC] kunci sesi dibuat, dienkripsi RSA-2048 untuk gateway, us=%lu\n", (unsigned long)(micros() - t0));
  return true;
}

bool verifyCmd(const char* p, const char* macB64) {
  uint32_t t0 = micros();
  uint8_t mac[33]; size_t n = 0;
  if (!sessionKey || mbedtls_base64_decode(mac, sizeof mac, &n, (const uint8_t*)macB64, strlen(macB64)) != 0 || n != 32) return false;
  bool ok = psa_mac_verify(sessionKey, PSA_ALG_HMAC(PSA_ALG_SHA_256), (const uint8_t*)p, strlen(p), mac, n) == PSA_SUCCESS;
  Serial.printf("[CMD] MAC %s verify_us=%lu up_ms=%lu\n", ok ? "sah" : "TIDAK SAH", (unsigned long)(micros() - t0), (unsigned long)millis());
  return ok;
}

void sendAck(uint32_t seq, const char* result, const char* reason) {
  char b[200];
  snprintf(b, sizeof b, "{\"cmd_seq\":%lu,\"result\":\"%s\"%s%s%s,\"pump\":\"%s\",\"up_ms\":%lu}", (unsigned long)seq, result,
           reason ? ",\"reason\":\"" : "", reason ? reason : "", reason ? "\"" : "", pumpOn ? "ON" : "OFF", (unsigned long)millis());
  mqtt.publish(TOPIC_ACK, b, false, 1);
  Serial.printf("[ACK] seq=%lu %s %s\n", (unsigned long)seq, result, reason ? reason : "");
}

void onCmd(JsonDocument& env) {
  const char* p = env["p"]; const char* mac = env["mac"];
  JsonDocument c;
  if (!p || !mac || !verifyCmd(p, mac)) {      // perintah sesi lama gagal di sini karena kuncinya sudah berganti
    bool old = p && !deserializeJson(c, p) && c["boot"].is<uint32_t>() && c["boot"].as<uint32_t>() != bootId;
    sendAck(0, "rejected", old ? "STALE_BOOT" : "MAC_INVALID"); return;
  }
  if (deserializeJson(c, p)) { sendAck(0, "rejected", "BAD_JSON"); return; }
  if (strcmp(c["node"] | "", NODE_ID) != 0) return;                    // bukan untuk node ini
  uint32_t seq = c["seq"].as<uint32_t>();
  if (c["boot"].as<uint32_t>() != bootId) { sendAck(seq, "rejected", "STALE_BOOT"); return; }
  if (seq <= lastCmdSeq)                  { sendAck(seq, "rejected", "REPLAY");     return; }
  lastCmdSeq = seq;
  const char* cmd = c["cmd"] | ""; const char* state = c["state"] | "";
  if (strcmp(cmd, "pump") == 0) {
    uint32_t asked = c["ttl_s"] | 0, ttl = min<uint32_t>(asked, TTL_MAX_S);   // TTL ditegakkan di L0
    bool on = strcmp(state, "ON") == 0;
    const char* deny = nullptr;
    {
      Guard g;                                                         // ack dikirim setelah kunci dilepas
      if (on) deny = lockout != NONE ? "LOCKOUT" : sensorFault ? "FAULT" : nullptr;
      if (!deny) setPump(on, ttl);
    }
    if (deny) sendAck(seq, "rejected", deny); else sendAck(seq, "ok", asked > TTL_MAX_S ? "TTL_CLAMPED" : nullptr);
    return;
  }
  if (strcmp(cmd, "reset_lockout") == 0) {
    {
      Guard g;
      if (lockout == LOCK_CURRENT) { lockout = NONE; prefs.remove("lock"); sendNow = true; Serial.println("[L0] lockout arus dilepas"); }
    }
    if (lockout != NONE) sendAck(seq, "rejected", "LOCKOUT"); else sendAck(seq, "ok", nullptr);
    return;
  }
  if (strcmp(cmd, "set_interval") == 0) {
    telemetryMs = constrain(c["ms"] | 5000, 200, 60000);
    Serial.printf("[CMD] interval telemetri %lu ms\n", (unsigned long)telemetryMs);
    sendAck(seq, "ok", nullptr); return;
  }
  if (strcmp(cmd, "reboot") == 0) {
    sendAck(seq, "ok", nullptr); Serial.println("[CMD] restart"); delay(300); ESP.restart();
  }
  sendAck(seq, "rejected", "UNKNOWN_CMD");
}

// Callback MQTT hanya menyalin pesan; publish di dalam callback dapat mengunci pustaka.
void onMessage(MQTTClient*, char topic[], char bytes[], int length) {
  if (strcmp(topic, TOPIC_PONG) == 0) {
    JsonDocument d;
    if (!deserializeJson(d, (const char*)bytes, length)) { syncClock(d["us"].as<int64_t>(), d["t"].as<double>()); confirmSent(d["us"].as<int64_t>()); }
    return;
  }
  static CmdMsg m;
  if (length <= 0 || length >= (int)sizeof m.json) return;
  memcpy(m.json, bytes, length); m.json[length] = 0;
  xQueueSend(cmdQ, &m, 0);
}

// ---------- Koneksi ----------
bool connectBroker() {
  net.setCACert(CA_CERT);                      // verifikasi sertifikat broker, tanpa setInsecure()
  mqtt.begin(MQTT_HOST, 8883, net);
  mqtt.onMessageAdvanced(onMessage);
  mqtt.setKeepAlive(8);                        // broker memutus node yang diam setelah 1,5 x 8 = 12 s
  mqtt.setTimeout(5000);
  mqtt.setWill(TOPIC_STATUS, "{\"state\":\"offline\"}", true, 1);
  if (!mqtt.connect(NODE_ID, NODE_ID, MQTT_PASS)) {
    char err[96] = ""; net.lastError(err, sizeof err);
    Serial.printf("[NET] gagal: mqtt=%d kode=%d %s\n", (int)mqtt.lastError(), (int)mqtt.returnCode(), err);
    return false;
  }
  Serial.println("[TLS] sertifikat broker terverifikasi (CA: Tandon IoT CA)");
  return mqtt.subscribe(TOPIC_CMD, 1) && mqtt.subscribe(TOPIC_PONG, 0);
}

bool ensureConnected() {
  if (mqtt.connected()) return true;
  if (WiFi.status() != WL_CONNECTED || (int32_t)(millis() - retryAtMs) < 0) return false;
  if (bootId == 0) {                           // sekali per start: jam NTP, lalu nomor sesi
    configTime(0, 0, "pool.ntp.org", "time.google.com");
    for (uint8_t i = 0; i < 100 && time(nullptr) < 1700000000; i++) delay(100);
    bootId = esp_random() ^ (uint32_t)time(nullptr);
    if (bootId == 0) bootId = 1;
    Serial.printf("[NET] Wi-Fi %s, jam %s, boot=%lu\n", WiFi.localIP().toString().c_str(),
                  time(nullptr) > 1700000000 ? "sinkron" : "BELUM sinkron", (unsigned long)bootId);
    if (!makeSession()) Serial.println("[SEC] GAGAL membuat kunci sesi; perintah akan ditolak");
  }
  if (!connectBroker()) {
    retryAtMs = millis() + retryWaitMs; retryWaitMs = min<uint32_t>(retryWaitMs * 2, 15000);
    return false;
  }
  retryWaitMs = 1000;
  char b[96]; static char full[480];
  snprintf(b, sizeof b, "{\"state\":\"online\",\"boot\":%lu,\"fw\":\"%s\"}", (unsigned long)bootId, FW_VERSION);
  snprintf(full, sizeof full, "%.*s,\"sk\":\"%s\"}", (int)strlen(b) - 1, b, sealedKey);   // kunci sesi terenkripsi ikut di status
  mqtt.publish(TOPIC_STATUS, full, true, 1);
  Serial.printf("[MQTT] terhubung ke %s:8883 sebagai %s, status %s\n", MQTT_HOST, NODE_ID, b);
  resend = true; pinging = false; sendNow = true;
  return true;
}

// ---------- Telemetri: antrean RAM, supaya koneksi yang putus sesaat tidak menghilangkan pesan ----------
// Telemetri tetap QoS 0. Pesan dikirim hanya setelah pong membuktikan jalur ke gateway hidup, dan baru dihapus
// dari antrean setelah ping berikutnya terjawab. Bila ada ping yang tidak terjawab atau koneksi tersambung ulang,
// pesan yang belum pasti sampai dikirim lagi; gateway membuang duplikat berdasarkan seq.
struct Sample { int64_t us, sentUs; uint64_t ts; uint32_t seq; char body[112]; };
const uint16_t BUF_N = 120;                    // 10 menit pada interval 5 s
const uint32_t CLOCK_FRESH_MS = 250, PONG_WAIT_MS = 1000, HELD_MS = 2000;
Sample buf[BUF_N]; uint16_t bufHead = 0, bufLen = 0, bufSent = 0;

void takeSample() {
  if (bufLen == BUF_N) { bufHead = (bufHead + 1) % BUF_N; bufLen--; if (bufSent) bufSent--; }   // penuh: buang yang tertua
  Sample& s = buf[(bufHead + bufLen++) % BUF_N];
  float level = levelAvg;
  s.us = esp_timer_get_time(); s.ts = nowMs(); s.seq = ++seqNo;
  snprintf(s.body, sizeof s.body, "\"up_ms\":%lu,\"level_pct\":%.1f,\"pump_a\":%.2f,\"pump\":\"%s\",\"lockout\":%s,\"fault\":%s",
           (unsigned long)millis(), level, pumpAmps, pumpOn ? "ON" : "OFF", lockout != NONE ? "true" : "false", sensorFault ? "true" : "false");
  lastSentLevel = level; lastTelemetryMs = millis();
}

void confirmSent(int64_t pingUs) {
  if (resend) { bufSent = 0; resend = false; return; }
  while (bufSent && buf[bufHead].sentUs < pingUs) { bufHead = (bufHead + 1) % BUF_N; bufLen--; bufSent--; }
}

void sendTelemetry() {
  uint32_t now = millis();
  if (bufSent == bufLen) return;
  if (now - lastSyncMs > CLOCK_FRESH_MS) {
    if (pinging && now - lastPingMs < PONG_WAIT_MS) return;
    if (pinging) resend = true;                // ping sebelumnya tidak terjawab
    char p[40]; snprintf(p, sizeof p, "{\"us\":%lld}", (long long)esp_timer_get_time());
    pinging = true; lastPingMs = now;
    mqtt.publish(TOPIC_PING, p, false, 0);
    return;
  }
  Sample& s = buf[(bufHead + bufSent) % BUF_N];
  int64_t age = (esp_timer_get_time() - s.us) / 1000;
  bool held = age > HELD_MS;                   // sempat tertahan: jam dari saat pengambilan, bukan dihitung mundur
  char b[256], rtt[24] = "";
  if (rttMs >= 0) { snprintf(rtt, sizeof rtt, ",\"rtt_ms\":%.1f", rttMs); rttMs = -1; }
  snprintf(b, sizeof b, "{\"seq\":%lu,\"boot\":%lu,\"ts_ms\":%llu,%s%s%s}", (unsigned long)s.seq, (unsigned long)bootId,
           (unsigned long long)(held ? s.ts : nowMs() - (uint64_t)(age * clockRate)), s.body, rtt, held ? ",\"held\":true" : "");
  if (!mqtt.publish(TOPIC_TELEMETRY, b, false, 0)) return;   // QoS 0, terenkripsi di dalam record TLS
  s.sentUs = esp_timer_get_time(); bufSent++;
  if (bufSent < bufLen) lastSyncMs = now - CLOCK_FRESH_MS - 1;   // masih ada antrean: satu pong untuk setiap pesan
  if (telemetryMs >= 1000 || s.seq % 25 == 1) Serial.printf("[TEL] %s\n", b);
}

void drainEvents() {
  Event e;
  while (xQueuePeek(eventQ, &e, 0) == pdTRUE) {
    char b[200];
    snprintf(b, sizeof b, "{\"type\":\"%s\",\"detail\":\"%s\",\"boot\":%lu,\"ts_ms\":%llu,\"up_ms\":%lu,\"level_pct\":%.1f,\"pump_a\":%.2f}",
             e.type, e.detail, (unsigned long)bootId, (unsigned long long)nowMs(), (unsigned long)e.up, e.level, e.amps);
    if (!mqtt.publish(TOPIC_EVENT, b, false, 1)) return;               // belum ada PUBACK: coba lagi nanti
    xQueueReceive(eventQ, &e, 0);
    Serial.printf("[EVT] %s\n", b);
  }
}

void setup() {
  pinMode(PIN_PUMP, OUTPUT); digitalWrite(PIN_PUMP, LOW);               // aman sejak awal: pompa OFF
  pinMode(PIN_TRIG, OUTPUT); pinMode(PIN_ECHO, INPUT);
  Serial.begin(115200);
  stateLock = xSemaphoreCreateRecursiveMutex();
  eventQ = xQueueCreate(16, sizeof(Event));
  cmdQ = xQueueCreate(4, sizeof(CmdMsg));
  prefs.begin("tandon", false);
  if (prefs.getUChar("lock", NONE) == LOCK_CURRENT) { lockout = LOCK_CURRENT; Serial.println("\n[L0] lockout dipulihkan dari NVS"); }
  bool keyOk = loadGatewayKey();
  Serial.printf("\n[%s] firmware %s, kunci publik gateway %s\n", NODE_ID, FW_VERSION, keyOk ? "terbaca" : "GAGAL dibaca");
  xTaskCreatePinnedToCore(taskL0, "L0", 4096, nullptr, 5, nullptr, 1);   // prioritas di atas loop()
  WiFi.mode(WIFI_STA);
  WiFi.begin("Wokwi-GUEST", "", 6);
}

void loop() {
  mqtt.loop();
  uint32_t age = millis() - lastTelemetryMs;
  if (bootId && (sendNow || age >= telemetryMs || (age >= 200 && fabsf(levelAvg - lastSentLevel) >= 2.0f))) { sendNow = false; takeSample(); }
  if (!ensureConnected()) { delay(20); return; }                       // L0 tetap berjalan di task-nya
  static CmdMsg m;
  while (xQueueReceive(cmdQ, &m, 0) == pdTRUE) {
    JsonDocument env;
    if (deserializeJson(env, (const char*)m.json)) sendAck(0, "rejected", "BAD_JSON"); else onCmd(env);
  }
  drainEvents();
  sendTelemetry();
  delay(5);
}
