#pragma once

#include <windows.h>
#include <objbase.h>

#include <chrono>
#include <cmath>
#include <cstdint>
#include <cstdlib>
#include <cstring>
#include <map>
#include <sstream>
#include <string>
#include <vector>

namespace deskcore {

// --- RAII COM Smart Pointer ---
template <typename T>
class ComPtr {
public:
    ComPtr() = default;
    explicit ComPtr(T* ptr) : ptr_(ptr) {}
    ComPtr(const ComPtr& other) : ptr_(other.ptr_) {
        if (ptr_) ptr_->AddRef();
    }
    ComPtr(ComPtr&& other) noexcept : ptr_(other.ptr_) {
        other.ptr_ = nullptr;
    }
    ~ComPtr() { reset(); }

    ComPtr& operator=(const ComPtr& other) {
        if (this != &other) {
            reset();
            ptr_ = other.ptr_;
            if (ptr_) ptr_->AddRef();
        }
        return *this;
    }
    ComPtr& operator=(ComPtr&& other) noexcept {
        if (this != &other) {
            reset();
            ptr_ = other.ptr_;
            other.ptr_ = nullptr;
        }
        return *this;
    }

    void reset(T* p = nullptr) {
        if (ptr_) ptr_->Release();
        ptr_ = p;
    }

    T* get() const { return ptr_; }
    T* operator->() const { return ptr_; }
    T** put() {
        reset();
        return &ptr_;
    }
    void** put_void() {
        reset();
        return reinterpret_cast<void**>(&ptr_);
    }
    explicit operator bool() const { return ptr_ != nullptr; }

private:
    T* ptr_ = nullptr;
};

// --- Scoped COM initializer for worker threads ---
class ScopedComMta {
public:
    ScopedComMta() {
        HRESULT hr = CoInitializeEx(nullptr, COINIT_MULTITHREADED);
        if (hr == S_OK || hr == S_FALSE) {
            should_uninit_ = true;
            in_mta_ = true;
        } else if (hr == RPC_E_CHANGED_MODE) {
            // Calling thread is already STA; caller must dispatch MTA COM objects to an MTA thread.
            in_mta_ = false;
        }
    }
    ~ScopedComMta() {
        if (should_uninit_) {
            CoUninitialize();
        }
    }
    bool is_in_mta() const { return in_mta_; }
    ScopedComMta(const ScopedComMta&) = delete;
    ScopedComMta& operator=(const ScopedComMta&) = delete;

private:
    bool should_uninit_ = false;
    bool in_mta_ = false;
};

// --- High-resolution Timer ---
inline double elapsed_ms(std::chrono::steady_clock::time_point start) {
    auto now = std::chrono::steady_clock::now();
    return std::chrono::duration<double, std::milli>(now - start).count();
}

// --- Heap Allocation Helpers (freed via deskcore_free_buffer) ---
inline char* alloc_cstr(const std::string& s) {
    char* buf = static_cast<char*>(std::malloc(s.size() + 1));
    if (!buf) return nullptr;
    std::memcpy(buf, s.data(), s.size());
    buf[s.size()] = '\0';
    return buf;
}

inline uint8_t* alloc_bytes(const uint8_t* data, size_t len) {
    if (len == 0) {
        uint8_t* buf = static_cast<uint8_t*>(std::malloc(1));
        if (buf) buf[0] = 0;
        return buf;
    }
    uint8_t* buf = static_cast<uint8_t*>(std::malloc(len));
    if (!buf) return nullptr;
    std::memcpy(buf, data, len);
    return buf;
}

// --- UTF-8 / UTF-16 Conversion ---
inline std::string wide_to_utf8(const wchar_t* wstr, int wlen = -1) {
    if (!wstr) return {};
    if (wlen == 0) return {};
    int needed = WideCharToMultiByte(CP_UTF8, 0, wstr, wlen, nullptr, 0, nullptr, nullptr);
    if (needed <= 0) return {};
    std::string out(static_cast<size_t>(needed), '\0');
    WideCharToMultiByte(CP_UTF8, 0, wstr, wlen, out.data(), needed, nullptr, nullptr);
    if (wlen == -1 && !out.empty() && out.back() == '\0') {
        out.pop_back();
    }
    return out;
}

inline std::string wide_to_utf8(const std::wstring& ws) {
    if (ws.empty()) return {};
    return wide_to_utf8(ws.c_str(), static_cast<int>(ws.size()));
}

inline std::wstring utf8_to_wide(const char* str, int len = -1) {
    if (!str) return {};
    if (len == 0) return {};
    int needed = MultiByteToWideChar(CP_UTF8, 0, str, len, nullptr, 0);
    if (needed <= 0) return {};
    std::wstring out(static_cast<size_t>(needed), L'\0');
    MultiByteToWideChar(CP_UTF8, 0, str, len, out.data(), needed);
    if (len == -1 && !out.empty() && out.back() == L'\0') {
        out.pop_back();
    }
    return out;
}

inline std::wstring utf8_to_wide(const std::string& s) {
    if (s.empty()) return {};
    return utf8_to_wide(s.c_str(), static_cast<int>(s.size()));
}

// --- JSON String Escaping ---
inline std::string json_escape(const std::string& in) {
    std::string out;
    out.reserve(in.size() + 8);
    for (unsigned char c : in) {
        switch (c) {
            case '"':  out += "\\\""; break;
            case '\\': out += "\\\\"; break;
            case '\b': out += "\\b"; break;
            case '\f': out += "\\f"; break;
            case '\n': out += "\\n"; break;
            case '\r': out += "\\r"; break;
            case '\t': out += "\\t"; break;
            default:
                if (c < 0x20) {
                    char buf[8];
                    std::snprintf(buf, sizeof(buf), "\\u%04x", c);
                    out += buf;
                } else {
                    out.push_back(static_cast<char>(c));
                }
                break;
        }
    }
    return out;
}

// --- Minimal Self-Contained JSON Value & Parser ---
struct JsonValue {
    enum class Type { Null, Bool, Number, String, Array, Object };
    Type type = Type::Null;
    bool bool_val = false;
    double num_val = 0.0;
    std::string str_val;
    std::vector<JsonValue> arr_val;
    std::map<std::string, JsonValue> obj_val;

    bool is_null() const { return type == Type::Null; }
    bool is_bool() const { return type == Type::Bool; }
    bool is_number() const { return type == Type::Number; }
    bool is_string() const { return type == Type::String; }
    bool is_array() const { return type == Type::Array; }
    bool is_object() const { return type == Type::Object; }

    const JsonValue* get(const std::string& key) const {
        if (type != Type::Object) return nullptr;
        auto it = obj_val.find(key);
        return (it != obj_val.end()) ? &it->second : nullptr;
    }

    std::string get_string(const std::string& key, const std::string& def = "") const {
        const auto* v = get(key);
        return (v && v->is_string()) ? v->str_val : def;
    }

    int get_int(const std::string& key, int def = 0) const {
        const auto* v = get(key);
        return (v && v->is_number()) ? static_cast<int>(std::llround(v->num_val)) : def;
    }

    double get_double(const std::string& key, double def = 0.0) const {
        const auto* v = get(key);
        return (v && v->is_number()) ? v->num_val : def;
    }

    bool get_bool(const std::string& key, bool def = false) const {
        const auto* v = get(key);
        return (v && v->is_bool()) ? v->bool_val : def;
    }
};

class JsonParser {
public:
    explicit JsonParser(const char* src) : s_(src ? src : ""), pos_(0) {}

    bool parse(JsonValue& out) {
        skip_ws();
        if (!parse_value(out)) return false;
        skip_ws();
        return pos_ == s_.size();
    }

private:
    std::string s_;
    size_t pos_;

    void skip_ws() {
        while (pos_ < s_.size() &&
               (s_[pos_] == ' ' || s_[pos_] == '\t' || s_[pos_] == '\r' || s_[pos_] == '\n')) {
            ++pos_;
        }
    }

    bool parse_value(JsonValue& out) {
        skip_ws();
        if (pos_ >= s_.size()) return false;
        char c = s_[pos_];
        if (c == '{') return parse_object(out);
        if (c == '[') return parse_array(out);
        if (c == '"') return parse_string(out);
        if (c == 't') return parse_literal("true", JsonValue::Type::Bool, true, out);
        if (c == 'f') return parse_literal("false", JsonValue::Type::Bool, false, out);
        if (c == 'n') return parse_literal("null", JsonValue::Type::Null, false, out);
        if (c == '-' || (c >= '0' && c <= '9')) return parse_number(out);
        return false;
    }

    bool parse_literal(const char* lit, JsonValue::Type t, bool bval, JsonValue& out) {
        size_t len = std::strlen(lit);
        if (s_.compare(pos_, len, lit) != 0) return false;
        pos_ += len;
        out = JsonValue{};
        out.type = t;
        out.bool_val = bval;
        return true;
    }

    bool parse_number(JsonValue& out) {
        const char* start = s_.c_str() + pos_;
        char* end = nullptr;
        double val = std::strtod(start, &end);
        if (end == start) return false;
        pos_ = static_cast<size_t>(end - s_.c_str());
        out = JsonValue{};
        out.type = JsonValue::Type::Number;
        out.num_val = val;
        return true;
    }

    static void append_utf8(std::string& dst, uint32_t cp) {
        if (cp <= 0x7F) {
            dst.push_back(static_cast<char>(cp));
        } else if (cp <= 0x7FF) {
            dst.push_back(static_cast<char>(0xC0 | (cp >> 6)));
            dst.push_back(static_cast<char>(0x80 | (cp & 0x3F)));
        } else if (cp <= 0xFFFF) {
            dst.push_back(static_cast<char>(0xE0 | (cp >> 12)));
            dst.push_back(static_cast<char>(0x80 | ((cp >> 6) & 0x3F)));
            dst.push_back(static_cast<char>(0x80 | (cp & 0x3F)));
        } else if (cp <= 0x10FFFF) {
            dst.push_back(static_cast<char>(0xF0 | (cp >> 18)));
            dst.push_back(static_cast<char>(0x80 | ((cp >> 12) & 0x3F)));
            dst.push_back(static_cast<char>(0x80 | ((cp >> 6) & 0x3F)));
            dst.push_back(static_cast<char>(0x80 | (cp & 0x3F)));
        }
    }

    bool parse_hex4(uint32_t& out_val) {
        if (pos_ + 4 > s_.size()) return false;
        uint32_t v = 0;
        for (int i = 0; i < 4; ++i) {
            char c = s_[pos_++];
            v <<= 4;
            if (c >= '0' && c <= '9') v |= static_cast<uint32_t>(c - '0');
            else if (c >= 'a' && c <= 'f') v |= static_cast<uint32_t>(c - 'a' + 10);
            else if (c >= 'A' && c <= 'F') v |= static_cast<uint32_t>(c - 'A' + 10);
            else return false;
        }
        out_val = v;
        return true;
    }

    bool parse_raw_string(std::string& out_str) {
        if (pos_ >= s_.size() || s_[pos_] != '"') return false;
        ++pos_;
        out_str.clear();
        while (pos_ < s_.size()) {
            char c = s_[pos_++];
            if (c == '"') return true;
            if (c == '\\') {
                if (pos_ >= s_.size()) return false;
                char e = s_[pos_++];
                switch (e) {
                    case '"': out_str.push_back('"'); break;
                    case '\\': out_str.push_back('\\'); break;
                    case '/': out_str.push_back('/'); break;
                    case 'b': out_str.push_back('\b'); break;
                    case 'f': out_str.push_back('\f'); break;
                    case 'n': out_str.push_back('\n'); break;
                    case 'r': out_str.push_back('\r'); break;
                    case 't': out_str.push_back('\t'); break;
                    case 'u': {
                        uint32_t cp = 0;
                        if (!parse_hex4(cp)) return false;
                        if (cp >= 0xD800 && cp <= 0xDBFF && pos_ + 2 <= s_.size() &&
                            s_[pos_] == '\\' && s_[pos_ + 1] == 'u') {
                            pos_ += 2;
                            uint32_t low = 0;
                            if (!parse_hex4(low)) return false;
                            cp = 0x10000 + (((cp - 0xD800) << 10) | (low - 0xDC00));
                        }
                        append_utf8(out_str, cp);
                        break;
                    }
                    default:
                        return false;
                }
            } else {
                out_str.push_back(c);
            }
        }
        return false;
    }

    bool parse_string(JsonValue& out) {
        out = JsonValue{};
        out.type = JsonValue::Type::String;
        return parse_raw_string(out.str_val);
    }

    bool parse_array(JsonValue& out) {
        if (pos_ >= s_.size() || s_[pos_] != '[') return false;
        ++pos_;
        out = JsonValue{};
        out.type = JsonValue::Type::Array;
        skip_ws();
        if (pos_ < s_.size() && s_[pos_] == ']') {
            ++pos_;
            return true;
        }
        while (pos_ < s_.size()) {
            JsonValue elem;
            if (!parse_value(elem)) return false;
            out.arr_val.push_back(std::move(elem));
            skip_ws();
            if (pos_ < s_.size() && s_[pos_] == ',') {
                ++pos_;
                continue;
            }
            if (pos_ < s_.size() && s_[pos_] == ']') {
                ++pos_;
                return true;
            }
            return false;
        }
        return false;
    }

    bool parse_object(JsonValue& out) {
        if (pos_ >= s_.size() || s_[pos_] != '{') return false;
        ++pos_;
        out = JsonValue{};
        out.type = JsonValue::Type::Object;
        skip_ws();
        if (pos_ < s_.size() && s_[pos_] == '}') {
            ++pos_;
            return true;
        }
        while (pos_ < s_.size()) {
            skip_ws();
            std::string key;
            if (!parse_raw_string(key)) return false;
            skip_ws();
            if (pos_ >= s_.size() || s_[pos_] != ':') return false;
            ++pos_;
            JsonValue val;
            if (!parse_value(val)) return false;
            out.obj_val[std::move(key)] = std::move(val);
            skip_ws();
            if (pos_ < s_.size() && s_[pos_] == ',') {
                ++pos_;
                continue;
            }
            if (pos_ < s_.size() && s_[pos_] == '}') {
                ++pos_;
                return true;
            }
            return false;
        }
        return false;
    }
};

// --- Internal Module Lifecycle Hooks ---
void input_init_dpi();
void dxgi_init();
void dxgi_shutdown();
void uia_init();
void uia_shutdown();
int takeover_start();
void takeover_stop();

}  // namespace deskcore
