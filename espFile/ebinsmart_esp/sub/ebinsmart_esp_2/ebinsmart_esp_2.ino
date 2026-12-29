#include <Arduino.h>
#include <SPI.h>
#include <MFRC522.h>
#include <ESP32Servo.h>
#include <WiFi.h>
#include <HTTPClient.h>
#include <ArduinoJson.h>

const char* wifiSsid = "Hien Hau";
const char* wifiPassword = "123456789";
const char* apiBaseUrl = "http://192.168.1.253:5000";
const char* telemetryUrl = "http://192.168.1.253:5000/api/telemetry";

#define SS_PIN 5
#define RST_PIN 22
#define SERVO_PIN 13
#define TRIG_PIN 26
#define ECHO_PIN 25

MFRC522 mfrc522(SS_PIN, RST_PIN);
Servo myServo;

const float binDepthCm = 30.0f;
const float fullDistanceCm = 5.0f;
const String validCardUid = "C7 76 51 64";
const unsigned long sensorIntervalMs = 500;
const unsigned long telemetryIntervalMs = 2000;
const unsigned long accessPollIntervalMs = 1000;
const unsigned long servoOpenDurationMs = 4000;
const unsigned long echoTimeoutUs = 30000;

unsigned long lastSensorReadMs = 0;
unsigned long lastTelemetrySendMs = 0;
unsigned long lastAccessPollMs = 0;
unsigned long lastReconnectAttemptMs = 0;
unsigned long servoCloseAtMs = 0;
float fillPercent = 0.0f;
float distanceCm = -1.0f;
bool hasSensorReading = false;
bool wifiConnectedReported = false;
bool servoIsOpen = false;
bool collectorAuthorized = false;
unsigned long authorizationExpiresAtMs = 0;
String collectorSessionId;
String lastCompletedSessionId;

float readDistanceCm() {
  digitalWrite(TRIG_PIN, LOW);
  delayMicroseconds(2);
  digitalWrite(TRIG_PIN, HIGH);
  delayMicroseconds(10);
  digitalWrite(TRIG_PIN, LOW);

  const unsigned long durationUs = pulseIn(ECHO_PIN, HIGH, echoTimeoutUs);
  if (durationUs == 0) {
    return -1.0f;
  }
  return durationUs * 0.0343f / 2.0f;
}

void readAndLogSensor() {
  distanceCm = readDistanceCm();
  if (distanceCm < 0.0f) {
    hasSensorReading = false;
    Serial.println("Sieu am muc rac: khong nhan duoc tin hieu");
    return;
  }

  const float clampedDistanceCm = constrain(distanceCm, 0.0f, binDepthCm);
  fillPercent = (binDepthCm - clampedDistanceCm) * 100.0f
    / (binDepthCm - fullDistanceCm);
  fillPercent = constrain(fillPercent, 0.0f, 100.0f);
  hasSensorReading = true;

  Serial.print("Khoang cach: ");
  Serial.print(distanceCm, 1);
  Serial.print(" cm | Muc day thung: ");
  Serial.print(fillPercent, 1);
  Serial.println("%");
}

void sendTelemetry() {
  if (WiFi.status() != WL_CONNECTED) {
    Serial.println("Chua co Wi-Fi, tam bo qua gui telemetry.");
    return;
  }

  StaticJsonDocument<192> doc;
  doc["deviceId"] = "fill_sensor";
  if (hasSensorReading) {
    doc["fillPercent"] = roundf(fillPercent * 10.0f) / 10.0f;
  } else {
    doc["fillPercent"] = nullptr;
  }
  doc["rssi"] = WiFi.RSSI();
  doc["deviceIp"] = WiFi.localIP().toString();

  String payload;
  serializeJson(doc, payload);

  HTTPClient http;
  http.setConnectTimeout(1000);
  http.setTimeout(1000);
  if (!http.begin(telemetryUrl)) {
    Serial.println("Khong the khoi tao ket noi telemetry.");
    return;
  }

  http.addHeader("Content-Type", "application/json");
  const int responseCode = http.POST(payload);
  Serial.print("Telemetry HTTP response: ");
  Serial.println(responseCode);
  if (responseCode < 200 || responseCode >= 300) {
    if (responseCode < 0) {
      Serial.println(http.errorToString(responseCode));
    } else {
      Serial.println(http.getString());
    }
  }
  http.end();
}

void pollCollectorAccess() {
  if (WiFi.status() != WL_CONNECTED) {
    return;
  }

  HTTPClient http;
  http.setConnectTimeout(1000);
  http.setTimeout(1000);
  const String pollUrl = String(apiBaseUrl) + "/api/collector-access/poll";
  if (!http.begin(pollUrl)) {
    Serial.println("Khong the khoi tao ket noi kiem tra quyen thu gom.");
    return;
  }

  const int responseCode = http.GET();
  if (responseCode == 200) {
    StaticJsonDocument<256> doc;
    const DeserializationError error = deserializeJson(doc, http.getString());
    if (error) {
      Serial.print("Phan hoi quyen thu gom khong hop le: ");
      Serial.println(error.c_str());
    } else if (doc["authorized"] | false) {
      const String sessionId = doc["sessionId"] | "";
      if (sessionId.length() > 0 && sessionId != lastCompletedSessionId) {
        collectorSessionId = sessionId;
        const unsigned long expiresInSeconds = doc["expiresInSeconds"] | 1;
        authorizationExpiresAtMs = millis() + expiresInSeconds * 1000UL;
        if (!collectorAuthorized) {
          Serial.print("Da xac thuc OTP cho thung ");
          Serial.print(doc["binId"] | "");
          Serial.println(". Bat dau cho quet the RFID.");
        }
        collectorAuthorized = true;
      }
    } else if (collectorAuthorized) {
      collectorAuthorized = false;
      collectorSessionId = "";
      Serial.println("Quyen quet the RFID da bi huy.");
    }
  } else if (responseCode < 0) {
    Serial.print("Loi kiem tra quyen thu gom: ");
    Serial.println(http.errorToString(responseCode));
  } else {
    Serial.print("API quyen thu gom tra ve HTTP ");
    Serial.println(responseCode);
  }
  http.end();
}

void completeCollectorAccess() {
  if (WiFi.status() != WL_CONNECTED || collectorSessionId.length() == 0) {
    Serial.println("Khong the bao API hoan tat: thieu Wi-Fi hoac ma phien.");
    return;
  }

  StaticJsonDocument<128> doc;
  doc["sessionId"] = collectorSessionId;
  String payload;
  serializeJson(doc, payload);

  HTTPClient http;
  http.setConnectTimeout(1000);
  http.setTimeout(1000);
  const String completeUrl = String(apiBaseUrl) + "/api/collector-access/complete";
  if (!http.begin(completeUrl)) {
    Serial.println("Khong the khoi tao thong bao hoan tat thu gom.");
    return;
  }

  http.addHeader("Content-Type", "application/json");
  const int responseCode = http.POST(payload);
  if (responseCode < 200 || responseCode >= 300) {
    Serial.print("Khong the xac nhan hoan tat thu gom, HTTP ");
    Serial.println(responseCode);
    if (responseCode < 0) {
      Serial.println(http.errorToString(responseCode));
    } else {
      Serial.println(http.getString());
    }
  }
  http.end();
}

String readCardUid() {
  String uid;
  for (byte i = 0; i < mfrc522.uid.size; i++) {
    if (i > 0) {
      uid += " ";
    }
    if (mfrc522.uid.uidByte[i] < 0x10) {
      uid += "0";
    }
    uid += String(mfrc522.uid.uidByte[i], HEX);
  }
  uid.toUpperCase();
  return uid;
}

void checkRfidCard() {
  if (!collectorAuthorized || servoIsOpen) {
    return;
  }
  if (!mfrc522.PICC_IsNewCardPresent() || !mfrc522.PICC_ReadCardSerial()) {
    return;
  }

  const String scannedUid = readCardUid();
  Serial.print("The RFID da quet: ");
  Serial.println(scannedUid);

  if (scannedUid == validCardUid) {
    Serial.println("The dung. Mo nap de thu gom.");
    collectorAuthorized = false;
    lastCompletedSessionId = collectorSessionId;
    completeCollectorAccess();
    myServo.write(50);
    servoIsOpen = true;
    servoCloseAtMs = millis() + servoOpenDurationMs;
  } else {
    Serial.println("Sai the. Tu choi mo nap.");
  }

  mfrc522.PICC_HaltA();
  mfrc522.PCD_StopCrypto1();
}

void updateServo() {
  if (servoIsOpen && static_cast<int32_t>(millis() - servoCloseAtMs) >= 0) {
    myServo.write(0);
    servoIsOpen = false;
    Serial.println("Da dong nap.");
  }
}

void setup() {
  Serial.begin(115200);
  SPI.begin();
  mfrc522.PCD_Init();

  ESP32PWM::allocateTimer(0);
  myServo.setPeriodHertz(50);
  myServo.attach(SERVO_PIN, 500, 2400);
  myServo.write(0);

  pinMode(TRIG_PIN, OUTPUT);
  pinMode(ECHO_PIN, INPUT);
  digitalWrite(TRIG_PIN, LOW);

  WiFi.mode(WIFI_STA);
  WiFi.setAutoReconnect(true);
  WiFi.begin(wifiSsid, wifiPassword);

  Serial.println("ESP32 thu gom dang ket noi Wi-Fi va cho xac thuc OTP...");
}

void loop() {
  const unsigned long now = millis();

  if (WiFi.status() == WL_CONNECTED) {
    if (!wifiConnectedReported) {
      Serial.print("Wi-Fi da ket noi, IP ESP32 thu gom: ");
      Serial.println(WiFi.localIP());
      wifiConnectedReported = true;
    }
  } else {
    if (wifiConnectedReported) {
      Serial.println("Wi-Fi mat ket noi.");
      wifiConnectedReported = false;
    }
    if (now - lastReconnectAttemptMs >= 10000) {
      lastReconnectAttemptMs = now;
      WiFi.reconnect();
    }
  }

  if (now - lastSensorReadMs >= sensorIntervalMs) {
    lastSensorReadMs = now;
    readAndLogSensor();
  }

  if (now - lastAccessPollMs >= accessPollIntervalMs) {
    lastAccessPollMs = now;
    pollCollectorAccess();
  }

  if (collectorAuthorized &&
      static_cast<int32_t>(now - authorizationExpiresAtMs) >= 0) {
    collectorAuthorized = false;
    collectorSessionId = "";
    Serial.println("Phien xac thuc thu gom da het han.");
  }

  checkRfidCard();
  updateServo();

  if (now - lastTelemetrySendMs >= telemetryIntervalMs) {
    lastTelemetrySendMs = now;
    sendTelemetry();
  }
}
