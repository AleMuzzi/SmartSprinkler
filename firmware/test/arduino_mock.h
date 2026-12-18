#ifndef ARDUINO_MOCK_H
#define ARDUINO_MOCK_H

// Host-side (native) doubles for the Arduino core API.
//
// On a real target build the genuine Arduino core wins: the mock layer is
// compiled out below, because redefining pinMode()/digitalWrite()/delay()
// alongside <Arduino.h> would be a redefinition error. The header is still
// included by the test suites (spec §3.5) so the same test files compile
// both against the mock (future `env:native`) and against the ESP32 core.
#ifndef ARDUINO

#include <cstdint>
#include <cstring>
#include <string>
#include <cstdio>
#include <map>
#include <stdexcept>
#include <type_traits>

typedef uint8_t byte;
typedef uint16_t word;

// Pin state tracking for tests (inline so both the test translation unit
// and the firmware sources under test can include this header).
inline int _mock_pin_modes[40] = {};
inline int _mock_pin_values[40] = {};
inline int _mock_pin_mode_count = 0;

enum PinMode { INPUT, OUTPUT, INPUT_PULLUP };
enum PinState { LOW = 0, HIGH = 1 };

inline void pinMode(uint8_t pin, uint8_t mode) {
    if (pin < 40) {
        _mock_pin_modes[pin] = mode;
        _mock_pin_mode_count++;
    }
}

inline void digitalWrite(uint8_t pin, uint8_t val) {
    if (pin < 40) _mock_pin_values[pin] = val;
}

inline int digitalRead(uint8_t pin) {
    if (pin < 40) return _mock_pin_values[pin];
    return LOW;
}

inline void delay(unsigned long ms) {}

class SerialMock {
public:
    void begin(int) {}
    void print(const char*) {}
    void print(int) {}
    void print(float) {}
    void println(const char*) {}
    void println(int) {}
    void println(float) {}
    void println() {}
    void printf(const char*, ...) {}
    void setDebugOutput(bool) {}
};

inline SerialMock Serial;

// Arduino String class mock
class String {
public:
    String() : data_("") {}
    String(const char* s) : data_(s ? s : "") {}
    String(const std::string& s) : data_(s) {}
    String(int val) : data_(std::to_string(val)) {}
    String(unsigned long val) : data_(std::to_string(val)) {}
    String(float val, int decimals) : data_(std::to_string(val)) {}

    const char* c_str() const { return data_.c_str(); }
    bool operator==(const String& other) const { return data_ == other.data_; }
    bool operator==(const char* other) const { return data_ == other; }
    bool operator!=(const char* other) const { return data_ != other; }
    String operator+(const String& other) const { return String(data_ + other.data_); }
    String operator+(const char* other) const { return String(data_ + other); }
    String& operator=(const char* s) { data_ = s ? s : ""; return *this; }
    bool isEmpty() const { return data_.empty(); }
    int length() const { return static_cast<int>(data_.length()); }
    char charAt(int i) const { return data_[i]; }
    int toInt() const { try { return std::stoi(data_); } catch(...) { return 0; } }
    float toFloat() const { try { return std::stof(data_); } catch(...) { return 0.0f; } }
    void toUpperCase() { for (auto& c : data_) c = toupper(c); }

    std::string data_;
};

inline int strcmp(const String& a, const String& b) {
    return a.data_.compare(b.data_);
}

// ArduinoJson mock (minimal subset for testing command parsing)
class DeserializationError {
public:
    enum Code {
        Ok,
        InvalidInput,
        NoMemory,
        Empty
    };
    Code code = Ok;
    operator bool() const { return code != Ok; }
    const char* c_str() const {
        switch(code) {
            case Ok: return "Ok";
            case InvalidInput: return "InvalidInput";
            case NoMemory: return "NoMemory";
            case Empty: return "Empty";
        }
        return "Unknown";
    }
};

class JsonDocument {
public:
    class JsonObject {
    public:
        String _value;
        bool _is_int = false;
        int _int_val = 0;
        bool _is_bool = false;
        bool _bool_val = false;
        bool _null = true;

        JsonObject() : _null(true) {}
        JsonObject(const char* v) : _value(v), _null(false) {}
        JsonObject(const String& v) : _value(v), _null(false) {}
        JsonObject(int v) : _is_int(true), _int_val(v), _null(false) {}
        JsonObject(bool v) : _is_bool(true), _bool_val(v), _null(false) {}

        operator String() const { return _value; }
        // Type-directed accessors: the previous inline `as<String>()`
        // specializations were ill-formed (explicit specialization inside a
        // non-template class) and never compiled anywhere.
        template <typename T>
        T as() const {
            if constexpr (std::is_same_v<T, String>) return _value;
            else if constexpr (std::is_same_v<T, int>) return _is_int ? _int_val : 0;
            else if constexpr (std::is_same_v<T, bool>) return _is_bool ? _bool_val : false;
            else return T();
        }
        String asString() const { return _value; }
        template <typename T>
        bool is() const {
            if constexpr (std::is_same_v<T, int>) return _is_int;
            else if constexpr (std::is_same_v<T, bool>) return _is_bool;
            else return false;
        }
        bool isNull() const { return _null; }
    };

    JsonObject operator[](const char* key) const {
        auto it = _values.find(key);
        if (it != _values.end()) return it->second;
        return JsonObject();
    }

    JsonObject operator[](const String& key) const {
        return (*this)[key.c_str()];
    }

    void setValue(const char* key, const JsonObject& val) {
        _values[key] = val;
    }

    std::map<std::string, JsonObject> _values;
};

inline DeserializationError deserializeJson(JsonDocument& doc, const char* json) {
    return DeserializationError();
}

// map and constrain
inline long map(long x, long in_min, long in_max, long out_min, long out_max) {
    return (x - in_min) * (out_max - out_min) / (in_max - in_min) + out_min;
}

template<typename T>
inline T constrain(T val, T min, T max) {
    if (val < min) return min;
    if (val > max) return max;
    return val;
}

template<typename T>
inline bool isnan(T val) { return false; }

// WiFi mock
class WiFiClass {
public:
    static const int WL_CONNECTED = 3;
    static const int WIFI_MODE_STA = 1;
    int status_ = WL_CONNECTED;
    void statusReturn(int s) { status_ = s; }
    int status() { return status_; }
    void mode(int) {}
    void begin(const char*, const char*) {}
    void setHostname(const char*) {}
    String macAddress() { return String("00:00:00:00:00:00"); }
    String localIP() { return String("0.0.0.0"); }
};
inline WiFiClass WiFi;

// Timing
inline unsigned long _mock_millis = 0;
inline unsigned long millis() { return _mock_millis; }

// Hash table placeholder (not used in model tests)
template<typename K, typename V>
class Hashtable {
public:
    void put(K key, V value) { _data[key.data_] = value; }
    V get(K key) { return _data[key.data_]; }
    std::map<std::string, V> _data;
};

template<typename K, typename V>
class HashtableExt : public Hashtable<K, V> {};

#endif // ARDUINO

#endif // ARDUINO_MOCK_H
