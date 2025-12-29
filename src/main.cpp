#include <Arduino.h>
#include <Wire.h>
#include <Adafruit_GFX.h>
#include <Adafruit_SSD1306.h>

constexpr uint8_t kSdaPin = 8;
constexpr uint8_t kSclPin = 9;
constexpr uint8_t kEncoderPinA = 2;
constexpr uint8_t kEncoderPinB = 3;
constexpr uint8_t kEncoderSwitchPin = 4;

constexpr uint32_t kDebounceMs = 8;
constexpr uint32_t kDisplayIntervalMs = 50;
constexpr size_t kMaxSerialLine = 160;
constexpr size_t kMaxFieldLen = 32;
constexpr bool kEncoderInvert = false;

struct DebouncedInput {
  uint8_t pin;
  bool stableState;
  bool lastReading;
  uint32_t lastChangeMs;
};

struct KeyMapping {
  uint8_t pin;
  const char *keyName;
};

KeyMapping kKeyMappings[] = {
    {10, "F13"}, {6, "F14"}, {21, "F15"}, {1, "F16"},
    {5, "F17"},  {20, "F18"}, {0, "F19"},
};

DebouncedInput inputs[] = {
    {10, HIGH, HIGH, 0}, {6, HIGH, HIGH, 0}, {21, HIGH, HIGH, 0},
    {1, HIGH, HIGH, 0},  {5, HIGH, HIGH, 0}, {20, HIGH, HIGH, 0},
    {0, HIGH, HIGH, 0},  {kEncoderPinA, HIGH, HIGH, 0},
    {kEncoderPinB, HIGH, HIGH, 0}, {kEncoderSwitchPin, HIGH, HIGH, 0},
};

Adafruit_SSD1306 display(128, 32, &Wire, -1);

String serialBuffer;
String pageTitle = "MacroPad";
String pageLine1;
String pageLine2;
uint16_t pageIndex = 1;
uint16_t pageTotal = 1;

uint32_t lastDisplayMs = 0;
uint8_t encoderState = 0;
int32_t encoderPosition = 0;
bool displayReady = false;
bool displayDirty = true;

DebouncedInput *findInput(uint8_t pin) {
  for (auto &input : inputs) {
    if (input.pin == pin) {
      return &input;
    }
  }
  return nullptr;
}

const KeyMapping *findKeyMapping(uint8_t pin) {
  for (auto &mapping : kKeyMappings) {
    if (mapping.pin == pin) {
      return &mapping;
    }
  }
  return nullptr;
}

bool readStableState(uint8_t pin) {
  DebouncedInput *input = findInput(pin);
  if (input != nullptr) {
    return input->stableState;
  }
  return digitalRead(pin);
}

bool isPrintableAscii(char c) {
  return c >= 32 && c <= 126;
}

bool isNumeric(const String &text) {
  if (text.isEmpty()) {
    return false;
  }
  for (size_t i = 0; i < text.length(); ++i) {
    if (!isDigit(text[i])) {
      return false;
    }
  }
  return true;
}

String sanitizeField(const String &text) {
  String out;
  out.reserve(kMaxFieldLen);
  for (size_t i = 0; i < text.length() && out.length() < kMaxFieldLen; ++i) {
    char c = text[i];
    out += isPrintableAscii(c) ? c : ' ';
  }
  return out;
}

bool updateDebounce(DebouncedInput &input, uint32_t nowMs) {
  bool reading = digitalRead(input.pin);
  if (reading != input.lastReading) {
    input.lastReading = reading;
    input.lastChangeMs = nowMs;
  }

  if ((nowMs - input.lastChangeMs) >= kDebounceMs &&
      input.stableState != reading) {
    input.stableState = reading;
    return true;
  }
  return false;
}

void emitKey(const char *keyName) {
  // Device -> host: KEY|Fxx
  Serial.print("KEY|");
  Serial.println(keyName);
}

void initInputs() {
  for (auto &input : inputs) {
    pinMode(input.pin, INPUT_PULLUP);
  }

  uint32_t nowMs = millis();
  for (auto &input : inputs) {
    bool reading = digitalRead(input.pin);
    input.stableState = reading;
    input.lastReading = reading;
    input.lastChangeMs = nowMs;
  }
}

void updateEncoder() {
  static const int8_t kEncoderTable[16] = {
      0, -1, 1, 0, 1, 0, 0, -1, -1, 0, 0, 1, 0, 1, -1, 0};
  uint8_t newState = (readStableState(kEncoderPinA) ? 1 : 0) |
                     (readStableState(kEncoderPinB) ? 2 : 0);
  uint8_t index = (encoderState << 2) | newState;
  int8_t movement = kEncoderTable[index & 0x0F];
  if (movement != 0) {
    if (kEncoderInvert) {
      movement = -movement;
    }
    if (movement < 0) {
      encoderPosition -= 2;
      emitKey("F21");
    } else {
      encoderPosition += 2;
      emitKey("F22");
    }
  }
  encoderState = newState;
}

size_t splitFields(const String &line, char delimiter, String *fields,
                   size_t maxFields) {
  size_t fieldIndex = 0;
  int start = 0;
  int length = line.length();
  for (int i = 0; i <= length; ++i) {
    if (i == length || line[i] == delimiter) {
      if (fieldIndex >= maxFields) {
        return fieldIndex;
      }
      fields[fieldIndex++] = line.substring(start, i);
      start = i + 1;
    }
  }
  return fieldIndex;
}

void processLine(const String &line) {
  // Protocol: PAGE|<current>|<total>|<title>|<line1>|<line2>
  if (!line.startsWith("PAGE|")) {
    return;
  }
  String fields[6];
  if (splitFields(line, '|', fields, 6) != 6) {
    return;
  }
  if (fields[0] != "PAGE") {
    return;
  }
  if (!isNumeric(fields[1]) || !isNumeric(fields[2])) {
    return;
  }
  uint16_t current = fields[1].toInt();
  uint16_t total = fields[2].toInt();
  if (total < 1) {
    total = 1;
  }
  if (current < 1) {
    current = 1;
  }
  if (current > total) {
    current = total;
  }

  pageIndex = current;
  pageTotal = total;
  pageTitle = sanitizeField(fields[3]);
  pageLine1 = sanitizeField(fields[4]);
  pageLine2 = sanitizeField(fields[5]);
  displayDirty = true;
}

void pollSerial() {
  while (Serial.available()) {
    char c = static_cast<char>(Serial.read());
    if (c == '\r') {
      continue;
    }
    if (c == '\n') {
      if (serialBuffer.length() > 0) {
        processLine(serialBuffer);
      }
      serialBuffer = "";
      continue;
    }
    if (!isPrintableAscii(c)) {
      serialBuffer = "";
      continue;
    }
    if (serialBuffer.length() < kMaxSerialLine) {
      serialBuffer += c;
    } else {
      serialBuffer = "";
    }
  }
}

void drawProgressBar() {
  const int barX = 0;
  const int barY = 26;
  const int barWidth = 128;
  const int barHeight = 6;
  display.drawRect(barX, barY, barWidth, barHeight, SSD1306_WHITE);

  uint16_t total = pageTotal < 1 ? 1 : pageTotal;
  uint16_t current = pageIndex < 1 ? 1 : pageIndex;
  if (current > total) {
    current = total;
  }
  int innerWidth = barWidth - 2;
  int fillWidth = (current * innerWidth) / total;
  if (fillWidth < 0) {
    fillWidth = 0;
  }
  if (fillWidth > innerWidth) {
    fillWidth = innerWidth;
  }
  display.fillRect(barX + 1, barY + 1, fillWidth, barHeight - 2,
                   SSD1306_WHITE);
}

void updateDisplay() {
  if (!displayReady || !displayDirty) {
    return;
  }
  display.clearDisplay();
  display.setCursor(0, 0);
  display.print(pageTitle);

  display.setCursor(0, 8);
  display.print(pageLine1);

  display.setCursor(0, 16);
  display.print(pageLine2);

  drawProgressBar();
  display.display();
  displayDirty = false;
}

void setup() {
  Serial.begin(115200);

  initInputs();

  Wire.begin(kSdaPin, kSclPin);
  Wire.setClock(400000);
  if (!display.begin(SSD1306_SWITCHCAPVCC, 0x3C)) {
    Serial.println("SSD1306 init failed");
  } else {
    displayReady = true;
    display.clearDisplay();
    display.setTextSize(1);
    display.setTextColor(SSD1306_WHITE);
    display.setCursor(0, 0);
    display.println("MacroPad ready");
    display.display();
  }

  serialBuffer.reserve(kMaxSerialLine);
  encoderState = (readStableState(kEncoderPinA) ? 1 : 0) |
                 (readStableState(kEncoderPinB) ? 2 : 0);
}

void loop() {
  uint32_t nowMs = millis();
  for (auto &input : inputs) {
    bool changed = updateDebounce(input, nowMs);
    if (!changed) {
      continue;
    }
    if (input.pin == kEncoderSwitchPin) {
      continue;
    }
    const KeyMapping *mapping = findKeyMapping(input.pin);
    if (mapping && input.stableState == LOW) {
      emitKey(mapping->keyName);
    }
  }

  updateEncoder();
  pollSerial();

  if (displayDirty && (nowMs - lastDisplayMs) >= kDisplayIntervalMs) {
    lastDisplayMs = nowMs;
    updateDisplay();
  }
}
