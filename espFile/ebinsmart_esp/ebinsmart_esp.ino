#include <Wire.h>
#include <Adafruit_GFX.h>
#include <Adafruit_SSD1306.h>
#include <ESP32Servo.h>
#include <WiFi.h>
#include <HTTPClient.h>
#include <ArduinoJson.h>
#include <WebServer.h>

// Cấu hình Wi-Fi và địa chỉ LAN của máy tính đang chạy pc-camera/api.py.
const char* wifiSsid = "Nguyen Dat";
const char* wifiPassword = "24092009";
const char* telemetryUrl = "http://192.168.1.11:5000/api/telemetry"; // Cap nhat IP neu dia chi LAN cua may tinh thay doi.

// ESP32 DevKit V1 38 chân: dùng số GPIO in trên bo, không phải số thứ tự chân header.
// OLED I2C: SDA=GPIO21, SCL=GPIO22.
#define SCREEN_WIDTH 128
#define SCREEN_HEIGHT 64
#define OLED_RESET -1
Adafruit_SSD1306 display(SCREEN_WIDTH, SCREEN_HEIGHT, &Wire, OLED_RESET);
WebServer controlServer(80);

// --- GPIO cho ESP32 DevKit V1 38 chân ---
const int servoPin       = 13; // Servo SG90 (PWM)
const int buzzerPin      = 14; // Còi báo Buzzer (tránh GPIO 12 khi boot)
const int greenLedPin    = 26; // LED Xanh (qua trở 220 ohm)
const int redLedPin      = 27; // LED Đỏ (qua trở 220 ohm)

// Siêu âm 1 (Mở nắp / quét tay)
const int trig1Pin = 4;
const int echo1Pin = 25;

// Siêu âm 2 (Đo mức rác)
const int trig2Pin = 32;
const int echo2Pin = 33;

Servo lidServo;
int servoCurrentAngle = 0;
int servoTargetAngle = 0;
unsigned long lastServoStep = 0;
const unsigned long servoStepInterval = 15;

// --- BIẾN TRẠNG THÁI & ĐIỂM SỐ ---
int score = 0;
bool isLidOpen = false;
unsigned long lidOpenStart = 0;
const unsigned long lidOpenDuration = 3000; // Tự đóng nắp sau 3 giây

unsigned long lastSensorCheck = 0;
const unsigned long sensorInterval = 500;
unsigned long lastTelemetrySend = 0;
const unsigned long telemetryInterval = 2000;
const float handDetectionDistanceCm = 20.0f;
bool handWasNear = false;
bool handHoldingLidOpen = false;
bool electronicItemAwaitingHand = false;
bool wifiConnectedReported = false;
bool guidedFlowActive = false;
unsigned long guidedFlowUpdatedAt = 0;
const unsigned long guidedFlowTimeout = 300000;

float trashLevelPct = 0;
bool hasTrashReading = false;
const float binHeightCm = 30.0; // Chiều cao thùng (cm) - chỉnh theo thùng thực tế
String statusText = "San sang";
String activeOtp = "";
String serialBuffer = "";

void moveLidServoTo(int targetAngle) {
  servoTargetAngle = constrain(targetAngle, 0, 90);
}

void updateLidServo() {
  if (servoCurrentAngle == servoTargetAngle) return;

  unsigned long now = millis();
  if (now - lastServoStep < servoStepInterval) return;
  lastServoStep = now;

  servoCurrentAngle += servoTargetAngle > servoCurrentAngle ? 1 : -1;
  lidServo.write(servoCurrentAngle);
  if (servoCurrentAngle == servoTargetAngle &&
      servoTargetAngle == 90 && isLidOpen) {
    lidOpenStart = now;
  }
}

float readDistanceCm(int trigPin, int echoPin) {
  digitalWrite(trigPin, LOW);
  delayMicroseconds(2);
  digitalWrite(trigPin, HIGH);
  delayMicroseconds(10);
  digitalWrite(trigPin, LOW);

  long duration = pulseIn(echoPin, HIGH, 30000);
  if (duration == 0) return -1.0;
  return (duration * 0.0343f) / 2.0f;
}

void sendTelemetry() {
  if (WiFi.status() != WL_CONNECTED) return;

  StaticJsonDocument<128> doc;
  if (hasTrashReading) {
    doc["fillPercent"] = roundf(trashLevelPct * 10.0f) / 10.0f;
  } else {
    doc["fillPercent"] = nullptr;
  }
  doc["lidOpen"] = isLidOpen;
  doc["rssi"] = WiFi.RSSI();
  doc["deviceIp"] = WiFi.localIP().toString();

  String payload;
  serializeJson(doc, payload);

  Serial.print("Telemetry gui: ");
  Serial.println(payload);

  HTTPClient http;
  http.setConnectTimeout(1000);
  http.setTimeout(1000);
  if (!http.begin(telemetryUrl)) {
    Serial.println("Khong the khoi tao ket noi telemetry.");
    return;
  }
  http.addHeader("Content-Type", "application/json");
  int responseCode = http.POST(payload);
  Serial.print("HTTP response: ");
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

void setIndicatorLed(bool validEWaste) {
  if (validEWaste) {
    digitalWrite(greenLedPin, HIGH);
    digitalWrite(redLedPin, LOW);
  } else {
    digitalWrite(greenLedPin, LOW);
    digitalWrite(redLedPin, HIGH);
  }
}

void openLidForEWaste() {
  activeOtp = "";
  score += 1;
  statusText = "Dung do dien tu (+1)";
  setIndicatorLed(true);
  moveLidServoTo(90);
  isLidOpen = true;
  lidOpenStart = millis();

  // Tiếng bíp xác nhận ngắn
  digitalWrite(buzzerPin, HIGH);
  delay(120);
  digitalWrite(buzzerPin, LOW);
}

void queueLidOpeningForEWaste() {
  if (isLidOpen) return;

  activeOtp = "";
  electronicItemAwaitingHand = true;
  statusText = "Dat tay mo nap";
  setIndicatorLed(true);
  Serial.println("Da nhan dien do dien tu, dang cho cam bien sieu am thay tay.");
}

void handleOpenLidRequest() {
  if (!controlServer.hasArg("plain")) {
    controlServer.send(
      400, "application/json",
      "{\"status\":\"error\",\"message\":\"JSON body required\"}"
    );
    return;
  }

  StaticJsonDocument<128> doc;
  DeserializationError error = deserializeJson(doc, controlServer.arg("plain"));
  if (error) {
    controlServer.send(
      400, "application/json",
      "{\"status\":\"error\",\"message\":\"Invalid JSON\"}"
    );
    return;
  }

  String command = doc["command"] | "";
  if (command.startsWith("OTP:")) {
    String code = command.substring(4);
    bool validCode = code.length() == 6;
    for (unsigned int i = 0; i < code.length(); i++) {
      if (!isDigit(code[i])) {
        validCode = false;
        break;
      }
    }
    if (!validCode) {
      controlServer.send(
        400, "application/json",
        "{\"status\":\"error\",\"message\":\"OTP must contain 6 digits\"}"
      );
      return;
    }
    electronicItemAwaitingHand = false;
    guidedFlowActive = true;
    guidedFlowUpdatedAt = millis();
    statusText = "OTP " + code;
  } else if (command == "COLLECTOR_READY") {
    electronicItemAwaitingHand = false;
    guidedFlowActive = false;
    statusText = "Quet the RFID";
  } else if (command == "SCAN_ITEM") {
    activeOtp = "";
    guidedFlowActive = true;
    guidedFlowUpdatedAt = millis();
    statusText = "Quet vat the";
  } else if (command == "ALLOW_ITEM") {
    activeOtp = "";
    guidedFlowActive = true;
    guidedFlowUpdatedAt = millis();
    queueLidOpeningForEWaste();
  } else if (command == "ITEM_REJECTED") {
    activeOtp = "";
    guidedFlowActive = true;
    guidedFlowUpdatedAt = millis();
    rejectInvalidItem("Khong phai do dien tu");
  } else if (command != "E_WASTE") {
    controlServer.send(
      400, "application/json",
      "{\"status\":\"error\",\"message\":\"Unknown command\"}"
    );
    return;
  }

  if (command == "E_WASTE") {
    queueLidOpeningForEWaste();
    Serial.println("Nhan lenh HTTP: cho tay de mo nap rac dien tu.");
  } else {
    Serial.print("Nhan lenh HTTP: ");
    Serial.println(command);
  }
  controlServer.send(200, "application/json", "{\"status\":\"ok\"}");
}

void rejectInvalidItem(const String& reason) {
  electronicItemAwaitingHand = false;
  statusText = reason;
  setIndicatorLed(false);
  if (!isLidOpen) {
    moveLidServoTo(0);
  }
}

void handleCameraCommand(String cmd) {
  cmd.trim();
  cmd.toUpperCase();
  if (cmd.length() == 0) return;

  // Quy ước lệnh từ máy tính/camera: E_WASTE hoặc ELECTRONIC -> đúng đồ điện tử
  if (cmd == "E_WASTE" || cmd == "ELECTRONIC" || cmd == "VALID") {
    queueLidOpeningForEWaste();
    Serial.println("ACK:E_WASTE_ACCEPTED");
  } else if (cmd == "INVALID" || cmd == "NOT_EWASTE" || cmd == "NORMAL") {
    rejectInvalidItem("Khong phai do dien tu");
    Serial.println("ACK:REJECTED");
  }
}

void updateOLED() {
  display.clearDisplay();
  display.setTextSize(1);
  display.setTextColor(SSD1306_WHITE);

  display.setCursor(0, 0);
  display.print("Diem: ");
  display.print(score);
  display.print(" | Nap: ");
  display.println(isLidOpen ? "MO" : "DONG");

  display.drawFastHLine(0, 10, SCREEN_WIDTH, SSD1306_WHITE);

  display.setCursor(0, 13);
  display.print("Muc rac: ");
  display.print((int)trashLevelPct);
  display.println("%");

  if (activeOtp.length() == 6) {
    display.setCursor(0, 32);
    display.println("NHAP MA OTP TREN APP");
    display.setTextSize(2);
    display.setCursor(28, 44);
    display.println(activeOtp);
  } else {
    display.setCursor(0, 32);
    display.println("Trang thai:");

    display.setCursor(0, 48);
    display.println(statusText);
  }

  display.display();
}

void setup() {
  Serial.begin(115200);
  WiFi.mode(WIFI_STA);
  WiFi.begin(wifiSsid, wifiPassword);
  Serial.println("Dang ket noi Wi-Fi...");

  pinMode(buzzerPin, OUTPUT);
  pinMode(greenLedPin, OUTPUT);
  pinMode(redLedPin, OUTPUT);

  pinMode(trig1Pin, OUTPUT);
  pinMode(echo1Pin, INPUT);
  pinMode(trig2Pin, OUTPUT);
  pinMode(echo2Pin, INPUT);

  controlServer.on("/control", HTTP_POST, handleOpenLidRequest);
  controlServer.begin();

  digitalWrite(buzzerPin, LOW);
  digitalWrite(greenLedPin, LOW);
  digitalWrite(redLedPin, LOW);

  lidServo.attach(servoPin);
  lidServo.write(0);

  Wire.begin(21, 22);
  if (!display.begin(SSD1306_SWITCHCAPVCC, 0x3C)) {
    Serial.println("Khong tim thay OLED!");
    while (true) {
      delay(1000);
    }
  }

  updateOLED();
  Serial.println("Smart E-Bin (ESP32 thuong) san sang.");
}

void loop() {
  controlServer.handleClient();
  updateLidServo();

  if (WiFi.status() == WL_CONNECTED && !wifiConnectedReported) {
    Serial.print("Wi-Fi da ket noi, IP ESP32: ");
    Serial.println(WiFi.localIP());
    wifiConnectedReported = true;
  } else if (WiFi.status() != WL_CONNECTED) {
    wifiConnectedReported = false;
  }

  // 1. Đọc lệnh phân loại từ máy tính/camera qua Serial
  while (Serial.available() > 0) {
    char c = (char)Serial.read();
    if (c == '\n') {
      handleCameraCommand(serialBuffer);
      serialBuffer = "";
    } else if (c != '\r') {
      serialBuffer += c;
    }
  }

  // 2. Đọc cảm biến định kỳ & cập nhật màn hình
  if (millis() - lastSensorCheck >= sensorInterval) {
    lastSensorCheck = millis();

    float handDistance = readDistanceCm(trig1Pin, echo1Pin);
    bool handNear = handDistance > 0 && handDistance <= handDetectionDistanceCm;
    if (handNear) {
      if (!isLidOpen && electronicItemAwaitingHand) {
        electronicItemAwaitingHand = false;
        openLidForEWaste();
      }
      if (isLidOpen) {
        handHoldingLidOpen = true;
        handWasNear = true;
      }
    } else {
      if (handWasNear) {
        handHoldingLidOpen = false;
        lidOpenStart = millis();
      }
      handWasNear = false;
    }

    Serial.print("Sieu am mo nap: ");
    if (handDistance > 0) {
      Serial.print(handDistance, 1);
      Serial.print(" cm | ");
      Serial.print(handNear ? "TAY TRONG NGUONG" : "TAY NGOAI NGUONG");
    } else {
      Serial.print("khong nhan duoc tin hieu");
    }
    Serial.print(" | Nap: ");
    Serial.println(isLidOpen ? "MO" : "DONG");

    float distBin = readDistanceCm(trig2Pin, echo2Pin);
    if (distBin > 0) {
      float clamped = constrain(distBin, 0.0f, binHeightCm);
      trashLevelPct = ((binHeightCm - clamped) / binHeightCm) * 100.0f;
      hasTrashReading = true;
      Serial.print("Sieu am muc rac: ");
      Serial.print(distBin, 1);
      Serial.print(" cm | Muc day: ");
      Serial.print(trashLevelPct, 1);
      Serial.println("%");
    } else {
      Serial.println("Sieu am muc rac: khong nhan duoc tin hieu");
    }

    if (guidedFlowActive && !isLidOpen &&
        millis() - guidedFlowUpdatedAt >= guidedFlowTimeout) {
      guidedFlowActive = false;
      activeOtp = "";
      electronicItemAwaitingHand = false;
      statusText = trashLevelPct >= 85.0f ? "CANH BAO: Rac day!" : "San sang";
    }

    if (trashLevelPct >= 85.0f) {
      digitalWrite(buzzerPin, HIGH);
      digitalWrite(redLedPin, HIGH);
      if (!guidedFlowActive) {
        statusText = "CANH BAO: Rac day!";
      }
    } else if (!isLidOpen && trashLevelPct < 85.0f) {
      digitalWrite(buzzerPin, LOW);
    }

    updateOLED();
  }

  if (millis() - lastTelemetrySend >= telemetryInterval) {
    lastTelemetrySend = millis();
    sendTelemetry();
  }

  // Bắt đầu đếm thời gian đóng nắp sau khi tay rời khỏi vùng cảm biến.
  if (isLidOpen && !handHoldingLidOpen &&
      millis() - lidOpenStart >= lidOpenDuration) {
    moveLidServoTo(0);
    isLidOpen = false;
    guidedFlowActive = false;
    activeOtp = "";
    digitalWrite(greenLedPin, LOW);
    statusText = "San sang";
  }
}