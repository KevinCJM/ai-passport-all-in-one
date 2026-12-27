#include "ximalaya/ximalaya_api.h"

#include "netease/netease_json.h"
#include "esp_crt_bundle.h"
#include "esp_heap_caps.h"
#include "esp_http_client.h"
#include "esp_log.h"
#include "esp_timer.h"

#include <algorithm>
#include <cstdarg>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <ctime>
#include <strings.h>
#ifdef ESP_PLATFORM
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#endif

namespace passport {
namespace ximalaya {
namespace {

constexpr char kTag[] = "ximalaya_api";
constexpr char kUserAgent[] =
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36";
constexpr char kRefererSite[] = "https://www.ximalaya.com/";
constexpr char kRefererPassport[] = "https://passport.ximalaya.com/";

struct Timeout {
    int io_ms;
    int budget_ms;  // whole-response budget in milliseconds (converted to us at the deadline)
};
constexpr Timeout kApiTimeout{6000, 15000};
constexpr Timeout kQrTimeout{8000, 20000};

// TLS needs one ~17 KiB record buffer plus handshake scratch. Refuse early rather than fail
// half way through a handshake on a fragmented heap.
constexpr size_t kTlsLargestBlock = 20 * 1024;
constexpr size_t kTlsFree = 44 * 1024;

// One-line reason for the last failure, shown on the device page (ASCII: the default font has no
// glyph for every symbol) and kept for the serial log.
char s_detail[120] = "";
// First bytes of the reply, to tell an API error message from a parse failure.
char s_head[28] = "";

void set_detail(const char *format, ...) {
    va_list args;
    va_start(args, format);
    std::vsnprintf(s_detail, sizeof(s_detail), format, args);
    va_end(args);
}

bool is(const char *path, const char *want) { return !std::strcmp(path, want); }

template <size_t N> void copy(char (&to)[N], const char *from) {
    if (!from) from = "";
    size_t n = std::min(std::strlen(from), N - 1);
    while (n && (static_cast<unsigned char>(from[n]) & 0xc0) == 0x80) --n;  // never split a UTF-8 character
    std::memcpy(to, from, n);
    to[n] = 0;
}

void append(char *to, size_t capacity, size_t &used, const char *bytes, size_t n) {
    if (!bytes || !n || used + 1 >= capacity) return;
    const size_t take = std::min(n, capacity - 1 - used);
    std::memcpy(to + used, bytes, take);
    used += take;
    to[used] = 0;
}

long long nowMs() {
    const time_t now = time(nullptr);
    return now > 1700000000 ? static_cast<long long>(now) * 1000 : static_cast<long long>(esp_timer_get_time() / 1000);
}

struct Request {
    char *cookie_out;
    size_t cookie_capacity;
    const char *prefix;
    size_t prefix_len;
};

esp_err_t on_header(esp_http_client_event_t *event) {
    if (event->event_id != HTTP_EVENT_ON_HEADER || !event->user_data || !event->header_key || !event->header_value)
        return ESP_OK;
    auto &request = *static_cast<Request *>(event->user_data);
    if (!request.cookie_out || !request.cookie_capacity || strcasecmp(event->header_key, "Set-Cookie")) return ESP_OK;
    const char *value = event->header_value;
    if (request.prefix_len && (std::strncmp(value, request.prefix, request.prefix_len) || value[request.prefix_len] == ';' ||
                               !value[request.prefix_len]))
        return ESP_OK;
    const char *end = std::strchr(value, ';');
    const size_t n = end ? static_cast<size_t>(end - value) : std::strlen(value);
    if (n >= 1 && n < request.cookie_capacity) {
        std::memcpy(request.cookie_out, value, n);
        request.cookie_out[n] = 0;
    }
    return ESP_OK;
}

// GET url and stream the reply into scanner. cookie: full Cookie header or null.
// cookie_out (with prefix) receives the first matching Set-Cookie value.
Result request_json(const char *url, const char *cookie, const char *referer, netease::JsonScanner &scanner,
                    Cancelled cancelled, char *cookie_out, size_t cookie_capacity, const char *cookie_prefix,
                    Timeout timeout = kApiTimeout) {
    if (cancelled && cancelled()) return Result::Cancelled;
    s_head[0] = 0;
    const size_t free_heap = esp_get_free_heap_size();
    const size_t largest = heap_caps_get_largest_free_block(MALLOC_CAP_8BIT);
    const bool tls = !std::strncmp(url, "https://", 8);
    if (tls && (largest < kTlsLargestBlock || free_heap < kTlsFree)) {
        ESP_LOGW(kTag, "Skip HTTPS: free=%u largest=%u", (unsigned)free_heap, (unsigned)largest);
        set_detail("内存不足 free=%uK largest=%uK", (unsigned)(free_heap / 1024), (unsigned)(largest / 1024));
        return Result::NoMemory;
    }
#ifdef ESP_PLATFORM
    // Let the lower-priority LVGL task flush pending screen work before this worker blocks on DNS/TCP/TLS.
    vTaskDelay(pdMS_TO_TICKS(15));
    if (cancelled && cancelled()) return Result::Cancelled;
#endif
    Request request{cookie_out, cookie_capacity, cookie_prefix, cookie_prefix ? std::strlen(cookie_prefix) : 0};
    esp_http_client_config_t config{};
    config.url = url;
    config.timeout_ms = timeout.io_ms;
    config.buffer_size = tls ? 1024 : 4096;
    config.buffer_size_tx = 2048;
    config.user_agent = kUserAgent;
    config.addr_type = HTTP_ADDR_TYPE_INET;
    config.disable_auto_redirect = true;
    config.keep_alive_enable = false;
    config.event_handler = on_header;
    config.user_data = &request;
    if (tls) config.crt_bundle_attach = esp_crt_bundle_attach;
    esp_http_client_handle_t client = esp_http_client_init(&config);
    if (!client) {
        set_detail("内存不足 (http client)");
        return Result::NoMemory;
    }
    if (referer) esp_http_client_set_header(client, "Referer", referer);
    esp_http_client_set_header(client, "Accept", "application/json, text/plain, */*");
    esp_http_client_set_header(client, "Accept-Encoding", "identity");
    if (cookie && cookie[0]) esp_http_client_set_header(client, "Cookie", cookie);

    // TLS / socket state at the moment a step failed; cleared once read so it belongs to this attempt.
    const auto fail = [&](const char *what, int extra = 0) {
        int tls_code = 0, tls_flags = 0;
        esp_http_client_get_and_clear_last_tls_error(client, &tls_code, &tls_flags);
        const int err = esp_http_client_get_errno(client);
        const unsigned fh = static_cast<unsigned>(esp_get_free_heap_size() / 1024);
        const unsigned lg = static_cast<unsigned>(heap_caps_get_largest_free_block(MALLOC_CAP_8BIT) / 1024);
        if (extra) set_detail("%s %d tls=%d f=%d e=%d h=%u/%uK", what, extra, tls_code, tls_flags, err, fh, lg);
        else set_detail("%s tls=%d f=%d e=%d h=%u/%uK", what, tls_code, tls_flags, err, fh, lg);
    };

    Result result = Result::Network;
    const int64_t deadline = esp_timer_get_time() + static_cast<int64_t>(timeout.budget_ms) * 1000;
    do {
        const esp_err_t opened = esp_http_client_open(client, 0);
        if (opened != ESP_OK) {
            fail("连接失败 open=", static_cast<int>(opened));
            break;
        }
        if (esp_http_client_fetch_headers(client) < 0) {
            fail("握手失败");
            break;
        }
        const int status = esp_http_client_get_status_code(client);
        if (status != 200) {
            if (status >= 300 && status < 400) {
                // The login check may answer with a redirect that carries Set-Cookie and no body.
                result = Result::Ok;
                break;
            }
            ESP_LOGW(kTag, "HTTP %d", status);
            set_detail("HTTP %d", status);
            result = Result::Http;
            break;
        }
        char chunk[512];
        for (;;) {
            if (cancelled && cancelled()) {
                result = Result::Cancelled;
                break;
            }
            if (esp_timer_get_time() >= deadline) {
                fail("读取超时");
                result = Result::Network;
                break;
            }
            const int n = esp_http_client_read(client, chunk, sizeof(chunk));
            if (n < 0) {
                fail("读取失败", n);
                result = Result::Network;
                break;
            }
            if (n == 0) {
                if (esp_http_client_is_complete_data_received(client) && scanner.complete()) {
                    result = Result::Ok;
                } else {
                    fail("连接中断");
                    result = Result::Network;
                }
                break;
            }
            if (!*s_head) {
                const size_t take = std::min<size_t>(static_cast<size_t>(n), sizeof(s_head) - 1);
                for (size_t i = 0; i < take; ++i) {
                    const unsigned char c = static_cast<unsigned char>(chunk[i]);
                    s_head[i] = (c >= 0x20 && c < 0x7f) ? static_cast<char>(c) : ' ';
                }
                s_head[take] = 0;
            }
            if (!scanner.feed(chunk, static_cast<size_t>(n))) {
                set_detail("解析失败 %s", s_head);
                result = Result::Parse;
                break;
            }
        }
    } while (false);
    esp_http_client_close(client);
    esp_http_client_cleanup(client);
    if (result != Result::Ok && result != Result::Cancelled && result != Result::Api) {
        ESP_LOGW(kTag, "GET failed (%s): %s", result_text(result), s_detail);
    }
    return result;
}

// ---- AES-128-ECB decrypt (playUrlList[].url) ---------------------------------
// Compact self-contained implementation (ESP-IDF 6.1 no longer exposes mbedtls/aes.h).

constexpr uint8_t kSbox[256] = {
    0x63, 0x7c, 0x77, 0x7b, 0xf2, 0x6b, 0x6f, 0xc5, 0x30, 0x01, 0x67, 0x2b, 0xfe, 0xd7, 0xab, 0x76,
    0xca, 0x82, 0xc9, 0x7d, 0xfa, 0x59, 0x47, 0xf0, 0xad, 0xd4, 0xa2, 0xaf, 0x9c, 0xa4, 0x72, 0xc0,
    0xb7, 0xfd, 0x93, 0x26, 0x36, 0x3f, 0xf7, 0xcc, 0x34, 0xa5, 0xe5, 0xf1, 0x71, 0xd8, 0x31, 0x15,
    0x04, 0xc7, 0x23, 0xc3, 0x18, 0x96, 0x05, 0x9a, 0x07, 0x12, 0x80, 0xe2, 0xeb, 0x27, 0xb2, 0x75,
    0x09, 0x83, 0x2c, 0x1a, 0x1b, 0x6e, 0x5a, 0xa0, 0x52, 0x3b, 0xd6, 0xb3, 0x29, 0xe3, 0x2f, 0x84,
    0x53, 0xd1, 0x00, 0xed, 0x20, 0xfc, 0xb1, 0x5b, 0x6a, 0xcb, 0xbe, 0x39, 0x4a, 0x4c, 0x58, 0xcf,
    0xd0, 0xef, 0xaa, 0xfb, 0x43, 0x4d, 0x33, 0x85, 0x45, 0xf9, 0x02, 0x7f, 0x50, 0x3c, 0x9f, 0xa8,
    0x51, 0xa3, 0x40, 0x8f, 0x92, 0x9d, 0x38, 0xf5, 0xbc, 0xb6, 0xda, 0x21, 0x10, 0xff, 0xf3, 0xd2,
    0xcd, 0x0c, 0x13, 0xec, 0x5f, 0x97, 0x44, 0x17, 0xc4, 0xa7, 0x7e, 0x3d, 0x64, 0x5d, 0x19, 0x73,
    0x60, 0x81, 0x4f, 0xdc, 0x22, 0x2a, 0x90, 0x88, 0x46, 0xee, 0xb8, 0x14, 0xde, 0x5e, 0x0b, 0xdb,
    0xe0, 0x32, 0x3a, 0x0a, 0x49, 0x06, 0x24, 0x5c, 0xc2, 0xd3, 0xac, 0x62, 0x91, 0x95, 0xe4, 0x79,
    0xe7, 0xc8, 0x37, 0x6d, 0x8d, 0xd5, 0x4e, 0xa9, 0x6c, 0x56, 0xf4, 0xea, 0x65, 0x7a, 0xae, 0x08,
    0xba, 0x78, 0x25, 0x2e, 0x1c, 0xa6, 0xb4, 0xc6, 0xe8, 0xdd, 0x74, 0x1f, 0x4b, 0xbd, 0x8b, 0x8a,
    0x70, 0x3e, 0xb5, 0x66, 0x48, 0x03, 0xf6, 0x0e, 0x61, 0x35, 0x57, 0xb9, 0x86, 0xc1, 0x1d, 0x9e,
    0xe1, 0xf8, 0x98, 0x11, 0x69, 0xd9, 0x8e, 0x94, 0x9b, 0x1e, 0x87, 0xe9, 0xce, 0x55, 0x28, 0xdf,
    0x8c, 0xa1, 0x89, 0x0d, 0xbf, 0xe6, 0x42, 0x68, 0x41, 0x99, 0x2d, 0x0f, 0xb0, 0x54, 0xbb, 0x16,
};

constexpr uint8_t kInvSbox[256] = {
    0x52, 0x09, 0x6a, 0xd5, 0x30, 0x36, 0xa5, 0x38, 0xbf, 0x40, 0xa3, 0x9e, 0x81, 0xf3, 0xd7, 0xfb,
    0x7c, 0xe3, 0x39, 0x82, 0x9b, 0x2f, 0xff, 0x87, 0x34, 0x8e, 0x43, 0x44, 0xc4, 0xde, 0xe9, 0xcb,
    0x54, 0x7b, 0x94, 0x32, 0xa6, 0xc2, 0x23, 0x3d, 0xee, 0x4c, 0x95, 0x0b, 0x42, 0xfa, 0xc3, 0x4e,
    0x08, 0x2e, 0xa1, 0x66, 0x28, 0xd9, 0x24, 0xb2, 0x76, 0x5b, 0xa2, 0x49, 0x6d, 0x8b, 0xd1, 0x25,
    0x72, 0xf8, 0xf6, 0x64, 0x86, 0x68, 0x98, 0x16, 0xd4, 0xa4, 0x5c, 0xcc, 0x5d, 0x65, 0xb6, 0x92,
    0x6c, 0x70, 0x48, 0x50, 0xfd, 0xed, 0xb9, 0xda, 0x5e, 0x15, 0x46, 0x57, 0xa7, 0x8d, 0x9d, 0x84,
    0x90, 0xd8, 0xab, 0x00, 0x8c, 0xbc, 0xd3, 0x0a, 0xf7, 0xe4, 0x58, 0x05, 0xb8, 0xb3, 0x45, 0x06,
    0xd0, 0x2c, 0x1e, 0x8f, 0xca, 0x3f, 0x0f, 0x02, 0xc1, 0xaf, 0xbd, 0x03, 0x01, 0x13, 0x8a, 0x6b,
    0x3a, 0x91, 0x11, 0x41, 0x4f, 0x67, 0xdc, 0xea, 0x97, 0xf2, 0xcf, 0xce, 0xf0, 0xb4, 0xe6, 0x73,
    0x96, 0xac, 0x74, 0x22, 0xe7, 0xad, 0x35, 0x85, 0xe2, 0xf9, 0x37, 0xe8, 0x1c, 0x75, 0xdf, 0x6e,
    0x47, 0xf1, 0x1a, 0x71, 0x1d, 0x29, 0xc5, 0x89, 0x6f, 0xb7, 0x62, 0x0e, 0xaa, 0x18, 0xbe, 0x1b,
    0xfc, 0x56, 0x3e, 0x4b, 0xc6, 0xd2, 0x79, 0x20, 0x9a, 0xdb, 0xc0, 0xfe, 0x78, 0xcd, 0x5a, 0xf4,
    0x1f, 0xdd, 0xa8, 0x33, 0x88, 0x07, 0xc7, 0x31, 0xb1, 0x12, 0x10, 0x59, 0x27, 0x80, 0xec, 0x5f,
    0x60, 0x51, 0x7f, 0xa9, 0x19, 0xb5, 0x4a, 0x0d, 0x2d, 0xe5, 0x7a, 0x9f, 0x93, 0xc9, 0x9c, 0xef,
    0xa0, 0xe0, 0x3b, 0x4d, 0xae, 0x2a, 0xf5, 0xb0, 0xc8, 0xeb, 0xbb, 0x3c, 0x83, 0x53, 0x99, 0x61,
    0x17, 0x2b, 0x04, 0x7e, 0xba, 0x77, 0xd6, 0x26, 0xe1, 0x69, 0x14, 0x63, 0x55, 0x21, 0x0c, 0x7d,
};

inline uint8_t xtime(uint8_t x) { return static_cast<uint8_t>((x << 1) ^ ((x & 0x80) ? 0x1b : 0)); }

inline uint8_t gmul(uint8_t a, uint8_t b) {
    uint8_t p = 0;
    for (unsigned i = 0; i < 8; ++i) {
        if (b & 1) p ^= a;
        a = xtime(a);
        b >>= 1;
    }
    return p;
}

void expand_key(const uint8_t key[16], uint8_t rk[176]) {
    for (unsigned i = 0; i < 16; ++i) rk[i] = key[i];
    static constexpr uint8_t kRcon[10] = {0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80, 0x1b, 0x36};
    for (unsigned round = 0; round < 10; ++round) {
        const uint8_t *prev = rk + round * 16;
        uint8_t *next = rk + round * 16 + 16;
        next[0] = static_cast<uint8_t>(prev[0] ^ kSbox[prev[13]] ^ kRcon[round]);
        next[1] = static_cast<uint8_t>(prev[1] ^ kSbox[prev[14]]);
        next[2] = static_cast<uint8_t>(prev[2] ^ kSbox[prev[15]]);
        next[3] = static_cast<uint8_t>(prev[3] ^ kSbox[prev[12]]);
        for (unsigned i = 4; i < 16; ++i) next[i] = static_cast<uint8_t>(prev[i] ^ next[i - 4]);
    }
}

void decrypt_block(const uint8_t rk[176], const uint8_t in[16], uint8_t out[16]) {
    uint8_t s[16];
    for (unsigned i = 0; i < 16; ++i) s[i] = static_cast<uint8_t>(in[i] ^ rk[160 + i]);
    for (int round = 9; round >= 1; --round) {
        uint8_t u[16], t[16];
        for (unsigned c = 0; c < 4; ++c)
            for (unsigned r = 0; r < 4; ++r)
                u[c * 4 + r] = static_cast<uint8_t>(
                    kInvSbox[s[((c + 4 - r) % 4) * 4 + r]] ^ rk[round * 16 + c * 4 + r]);
        for (unsigned c = 0; c < 4; ++c) {
            const uint8_t a = u[c * 4], b = u[c * 4 + 1], d = u[c * 4 + 2], e = u[c * 4 + 3];
            t[c * 4] = static_cast<uint8_t>(gmul(a, 14) ^ gmul(b, 11) ^ gmul(d, 13) ^ gmul(e, 9));
            t[c * 4 + 1] = static_cast<uint8_t>(gmul(a, 9) ^ gmul(b, 14) ^ gmul(d, 11) ^ gmul(e, 13));
            t[c * 4 + 2] = static_cast<uint8_t>(gmul(a, 13) ^ gmul(b, 9) ^ gmul(d, 14) ^ gmul(e, 11));
            t[c * 4 + 3] = static_cast<uint8_t>(gmul(a, 11) ^ gmul(b, 13) ^ gmul(d, 9) ^ gmul(e, 14));
        }
        std::memcpy(s, t, 16);
    }
    for (unsigned c = 0; c < 4; ++c)
        for (unsigned r = 0; r < 4; ++r)
            out[c * 4 + r] = static_cast<uint8_t>(kInvSbox[s[((c + 4 - r) % 4) * 4 + r]] ^ rk[c * 4 + r]);
}

int base64url_decode(const char *in, uint8_t *out, size_t capacity) {
    uint32_t value = 0;
    unsigned bits = 0;
    size_t n = 0;
    for (const char *p = in; *p; ++p) {
        const char ch = *p;
        int digit;
        if (ch >= 'A' && ch <= 'Z') digit = ch - 'A';
        else if (ch >= 'a' && ch <= 'z') digit = ch - 'a' + 26;
        else if (ch >= '0' && ch <= '9') digit = ch - '0' + 52;
        else if (ch == '-' || ch == '+') digit = 62;
        else if (ch == '_' || ch == '/') digit = 63;
        else if (ch == '=') break;
        else return -1;
        value = (value << 6) | static_cast<uint32_t>(digit);
        bits += 6;
        if (bits >= 8) {
            bits -= 8;
            if (n >= capacity) return -1;
            out[n++] = static_cast<uint8_t>(value >> bits);
        }
    }
    return static_cast<int>(n);
}

// Plaintext CDN url from an encrypted playUrlList entry.
bool decrypt_url(const char *cipher, char *out, size_t capacity) {
    uint8_t raw[400];
    uint8_t plain[400];
    const int n = base64url_decode(cipher, raw, sizeof(raw));
    if (n <= 0 || n % 16) return false;
    static constexpr uint8_t kKey[16] = {0xaa, 0xad, 0x3e, 0x4f, 0xd5, 0x40, 0xb0, 0xf7,
                                         0x9d, 0xca, 0x95, 0x60, 0x6e, 0x72, 0xbf, 0x93};
    uint8_t rk[176];
    expand_key(kKey, rk);
    for (int i = 0; i < n; i += 16) decrypt_block(rk, raw + i, plain + i);
    int length = n - plain[n - 1];
    if (plain[n - 1] < 1 || plain[n - 1] > 16 || length <= 0 || static_cast<size_t>(length) >= capacity) return false;
    std::memcpy(out, plain, static_cast<size_t>(length));
    out[length] = 0;
    return !std::strncmp(out, "http", 4);
}

// ---- sinks -------------------------------------------------------------------

struct QrGenCtx {
    int ret = -1;
    char *id;
    size_t capacity;
};

void qr_gen_sink(void *context, netease::JsonScanner::Event event, const char *path, const char *value,
                 size_t length) {
    auto &ctx = *static_cast<QrGenCtx *>(context);
    if (event != netease::JsonScanner::Event::Value) return;
    if (is(path, "ret")) ctx.ret = std::atoi(value);
    else if (is(path, "qrId")) {
        const size_t n = std::min(length, ctx.capacity - 1);
        std::memcpy(ctx.id, value, n);
        ctx.id[n] = 0;
    }
}

struct AccountCtx {
    int ret = -1;
    uint64_t uid{};
    char *nick;
    size_t capacity;
};

void copy_nick(char *nick, size_t capacity, const char *value) {
    if (!nick || !capacity) return;
    size_t n = std::min(std::strlen(value), capacity - 1);
    while (n && (static_cast<unsigned char>(value[n]) & 0xc0) == 0x80) --n;
    std::memcpy(nick, value, n);
    nick[n] = 0;
}

struct SubCtx {
    int ret = -1;
    Album *out;
    size_t max;
    size_t count{};
    Album current{};
    bool hasId{};
};

void sub_sink(void *context, netease::JsonScanner::Event event, const char *path, const char *value,
              size_t) {
    auto &ctx = *static_cast<SubCtx *>(context);
    if (event == netease::JsonScanner::Event::Value) {
        if (is(path, "ret")) ctx.ret = std::atoi(value);
        else if (is(path, "data.albumsInfo[].id")) {
            ctx.current = {};
            ctx.current.id = static_cast<uint32_t>(std::strtoul(value, nullptr, 10));
            ctx.hasId = ctx.current.id != 0;
        } else if (is(path, "data.albumsInfo[].title")) {
            if (ctx.hasId) copy(ctx.current.name, value);
        } else if (is(path, "data.albumsInfo[].anchor.anchorNickName")) {
            if (ctx.hasId) copy(ctx.current.anchor, value);
        } else if (is(path, "data.albumsInfo[].trackCount")) {
            ctx.current.tracks = static_cast<uint32_t>(std::strtoul(value, nullptr, 10));
        }
    } else if (event == netease::JsonScanner::Event::ObjectEnd && is(path, "data.albumsInfo[]")) {
        if (ctx.hasId && ctx.current.name[0] && ctx.count < ctx.max) ctx.out[ctx.count++] = ctx.current;
        ctx.current = {};
        ctx.hasId = false;
    }
}

struct TracksCtx {
    int ret = -1;
    Track *out;
    size_t max;
    size_t count{};
    uint32_t total{};
    Track current{};
    bool hasId{};
};

void tracks_sink(void *context, netease::JsonScanner::Event event, const char *path, const char *value,
                 size_t) {
    auto &ctx = *static_cast<TracksCtx *>(context);
    if (event == netease::JsonScanner::Event::Value) {
        if (is(path, "ret")) ctx.ret = std::atoi(value);
        else if (is(path, "tracks.totalCount")) ctx.total = static_cast<uint32_t>(std::strtoul(value, nullptr, 10));
        else if (is(path, "tracks.list[].trackId")) {
            ctx.current = {};
            ctx.current.id = std::strtoull(value, nullptr, 10);
            ctx.hasId = ctx.current.id != 0;
        } else if (is(path, "tracks.list[].title")) {
            if (ctx.hasId) copy(ctx.current.title, value);
        } else if (is(path, "tracks.list[].duration")) {
            ctx.current.duration = static_cast<uint32_t>(std::strtoul(value, nullptr, 10));
        }
    } else if (event == netease::JsonScanner::Event::ObjectEnd && is(path, "tracks.list[]")) {
        if (ctx.hasId && ctx.count < ctx.max) ctx.out[ctx.count++] = ctx.current;
        ctx.current = {};
        ctx.hasId = false;
    }
}

struct TrackUrlCtx {
    int ret = -1;
    bool authorized{}, authorizedSeen{};
    uint32_t duration{};
    char *title;
    size_t titleCapacity;
    char *artist;
    size_t artistCapacity;
    size_t titleUsed{}, artistUsed{};
    char type[16]{};
    char url[384]{};
    size_t urlUsed{};
    char chosen[384]{};
    bool haveChosen{};
};

void track_url_sink(void *context, netease::JsonScanner::Event event, const char *path, const char *value,
                    size_t length) {
    auto &ctx = *static_cast<TrackUrlCtx *>(context);
    using Event = netease::JsonScanner::Event;
    if (event == Event::Value || event == Event::ValuePart) {
        const bool scalar = event == Event::Value;
        if (is(path, "trackInfo.title")) {
            append(ctx.title, ctx.titleCapacity, ctx.titleUsed, value, length);
        } else if (is(path, "trackInfo.nickname")) {
            append(ctx.artist, ctx.artistCapacity, ctx.artistUsed, value, length);
        } else if (is(path, "trackInfo.playUrlList[].url")) {
            append(ctx.url, sizeof(ctx.url), ctx.urlUsed, value, length);
        } else if (!scalar) {
            return;
        } else if (is(path, "ret")) ctx.ret = std::atoi(value);
        else if (is(path, "trackInfo.duration"))
            ctx.duration = static_cast<uint32_t>(std::strtoul(value, nullptr, 10));
        else if (is(path, "trackInfo.isAuthorized")) {
            ctx.authorized = !std::strcmp(value, "true");
            ctx.authorizedSeen = true;
        } else if (is(path, "trackInfo.playUrlList[].type")) {
            copy(ctx.type, value);
            ctx.urlUsed = 0;
            ctx.url[0] = 0;
        }
    } else if (event == Event::ObjectEnd && is(path, "trackInfo.playUrlList[]")) {
        if (!std::strcmp(ctx.type, "MP3_64") && ctx.urlUsed) {
            std::memcpy(ctx.chosen, ctx.url, ctx.urlUsed + 1);
            ctx.haveChosen = true;
        }
        ctx.type[0] = 0;
        ctx.urlUsed = 0;
        ctx.url[0] = 0;
    }
}

}  // namespace

const char *result_text(Result result) {
    switch (result) {
    case Result::Ok: return "ok";
    case Result::Cancelled: return "cancelled";
    case Result::Network: return "network";
    case Result::Http: return "http";
    case Result::Api: return "api";
    case Result::Parse: return "parse";
    case Result::NoMemory: return "no memory";
    }
    return "?";
}

const char *last_detail() { return s_detail; }

Result qr_gen(char *qr_id, size_t capacity, Cancelled cancelled) {
    if (!qr_id || capacity < 2) return Result::Parse;
    // Short retries: DNS/WiFi may still be settling right after the page opens, and a failed first
    // handshake fragments the heap less on the next attempt.
    constexpr unsigned kAttempts = 3;
    static constexpr uint16_t kPauseMs[kAttempts] = {150, 700};
    Result last = Result::Network;
    for (unsigned attempt = 0; attempt < kAttempts; ++attempt) {
        if (attempt) {
#ifdef ESP_PLATFORM
            vTaskDelay(pdMS_TO_TICKS(kPauseMs[attempt - 1]));
#endif
            if (cancelled && cancelled()) return Result::Cancelled;
        }
        qr_id[0] = 0;
        QrGenCtx ctx{-1, qr_id, capacity};
        netease::JsonScanner scanner(qr_gen_sink, &ctx);
        last = request_json("https://passport.ximalaya.com/web/qrCode/gen?level=L&source=ximalaya-web", nullptr,
                            kRefererPassport, scanner, cancelled, nullptr, 0, nullptr, kQrTimeout);
        if (last == Result::Ok) {
            if (ctx.ret == 0 && qr_id[0]) return Result::Ok;
            set_detail("接口异常 ret=%d %s", ctx.ret, s_head);
            return Result::Api;
        }
        if (last != Result::Network && last != Result::NoMemory) return last;
    }
    ESP_LOGW(kTag, "qr_gen failed (%s): %s", result_text(last), s_detail);
    return last;
}

Result qr_poll(const char *qr_id, int *code, char *cookie, size_t capacity, Cancelled cancelled) {
    if (code) *code = -1;
    if (cookie && capacity) cookie[0] = 0;
    if (!qr_id || !*qr_id) return Result::Api;
    struct Ctx {
        int ret = -1;
    } ctx;
    netease::JsonScanner scanner(
        [](void *context, netease::JsonScanner::Event event, const char *path, const char *value, size_t) {
            if (event == netease::JsonScanner::Event::Value && is(path, "ret"))
                static_cast<Ctx *>(context)->ret = std::atoi(value);
        },
        &ctx);
    char url[192];
    std::snprintf(url, sizeof(url), "https://passport.ximalaya.com/web/qrCode/check/%s/%lld", qr_id, nowMs());
    const Result r = request_json(url, nullptr, kRefererPassport, scanner, cancelled, cookie, capacity, "1&_token=",
                                  kQrTimeout);
    if (r != Result::Ok) return r;
    if (cookie && capacity && !std::strncmp(cookie, "1&_token=", 9)) {
        if (code) *code = 0;
        return Result::Ok;
    }
    if (code) *code = ctx.ret;
    return Result::Ok;
}

Result account(const char *cookie, uint64_t *uid, char *nick, size_t capacity, Cancelled cancelled) {
    if (!cookie || !cookie[0]) return Result::Api;
    if (uid) *uid = 0;
    if (nick && capacity) nick[0] = 0;
    AccountCtx ctx{-1, 0, nick, capacity};
    netease::JsonScanner scanner(
        [](void *context, netease::JsonScanner::Event event, const char *path, const char *value, size_t length) {
            auto &c = *static_cast<AccountCtx *>(context);
            if (event != netease::JsonScanner::Event::Value) return;
            if (is(path, "ret")) c.ret = std::atoi(value);
            else if (is(path, "data.uid")) c.uid = std::strtoull(value, nullptr, 10);
            else if (is(path, "data.nickname")) copy_nick(c.nick, c.capacity, value);
        },
        &ctx);
    const Result r = request_json("http://www.ximalaya.com/revision/main/getCurrentUser", cookie, kRefererSite,
                                  scanner, cancelled, nullptr, 0, nullptr);
    if (r != Result::Ok) return r;
    if (ctx.ret == 401 || ctx.ret == 403) {
        set_detail("账号失效 ret=%d", ctx.ret);
        return Result::Api;
    }
    if (ctx.ret != 200 || !ctx.uid) {
        set_detail("账号接口 ret=%d %s", ctx.ret, s_head);
        return Result::Api;
    }
    if (uid) *uid = ctx.uid;
    return Result::Ok;
}

Result subscriptions(const char *cookie, unsigned page, unsigned page_size, Album *out, size_t max, size_t *count,
                     Cancelled cancelled) {
    if (count) *count = 0;
    if (!cookie || !cookie[0]) return Result::Api;
    if (!out || !count || !max) return Result::Parse;
    if (page < 1) page = 1;
    if (page_size < 1 || page_size > 50) page_size = 30;
    SubCtx ctx{-1, out, max};
    netease::JsonScanner scanner(sub_sink, &ctx);
    char url[192];
    std::snprintf(url, sizeof(url),
                  "http://www.ximalaya.com/revision/my/getSubscriptionSynthesize?pageNum=%u&pageSize=%u", page,
                  page_size);
    const Result r = request_json(url, cookie, kRefererSite, scanner, cancelled, nullptr, 0, nullptr);
    if (r != Result::Ok) return r;
    *count = ctx.count;
    if (ctx.ret == 401 || ctx.ret == 403) return Result::Api;
    if (ctx.ret != 200 && ctx.ret != 0) {
        set_detail("订阅接口 ret=%d %s", ctx.ret, s_head);
        return Result::Api;
    }
    return Result::Ok;
}

Result album_tracks(uint32_t album, unsigned page, unsigned page_size, Track *out, size_t max, size_t *count,
                    uint32_t *total, Cancelled cancelled) {
    if (count) *count = 0;
    if (total) *total = 0;
    if (!out || !count || !max) return Result::Parse;
    if (page < 1) page = 1;
    if (page_size < 1 || page_size > 30) page_size = 10;
    TracksCtx ctx{-1, out, max};
    netease::JsonScanner scanner(tracks_sink, &ctx);
    char url[192];
    std::snprintf(url, sizeof(url), "http://mobile.ximalaya.com/mobile/others/ca/album/track/%lu/true/%u/%u",
                  static_cast<unsigned long>(album), page, page_size);
    const Result r = request_json(url, nullptr, kRefererSite, scanner, cancelled, nullptr, 0, nullptr, kQrTimeout);
    if (r != Result::Ok) return r;
    *count = ctx.count;
    if (total) *total = ctx.total;
    if (ctx.ret != 0) {
        set_detail("曲目接口 ret=%d %s", ctx.ret, s_head);
        return Result::Api;
    }
    return Result::Ok;
}

Result track_url(const char *cookie, uint64_t track, char *url, size_t capacity, char *title, size_t title_size,
                 char *artist, size_t artist_size, uint32_t *duration, Cancelled cancelled) {
    if (url && capacity) url[0] = 0;
    if (title && title_size) title[0] = 0;
    if (artist && artist_size) artist[0] = 0;
    if (duration) *duration = 0;
    if (!url || capacity < 16) return Result::Parse;
    TrackUrlCtx ctx{-1, false, false, 0, title, title_size, artist, artist_size};
    netease::JsonScanner scanner(track_url_sink, &ctx);
    char full[192];
    std::snprintf(full, sizeof(full),
                  "http://www.ximalaya.com/mobile-playpage/track/v3/baseInfo/%lld?device=web&trackId=%llu&trackQualityLevel=1",
                  nowMs(), static_cast<unsigned long long>(track));
    const Result r = request_json(full, cookie && *cookie ? cookie : nullptr, kRefererSite, scanner, cancelled,
                                  nullptr, 0, nullptr);
    if (r != Result::Ok) return r;
    if (ctx.ret != 0) {
        set_detail("播放接口 ret=%d %s", ctx.ret, s_head);
        return Result::Api;
    }
    if (duration) *duration = ctx.duration;
    if (!ctx.authorizedSeen || !ctx.authorized || !ctx.haveChosen) {
        set_detail("未授权 auth=%d seen=%d url=%d", ctx.authorized ? 1 : 0, ctx.authorizedSeen ? 1 : 0,
                   ctx.haveChosen ? 1 : 0);
        return Result::Api;
    }
    if (!decrypt_url(ctx.chosen, url, capacity)) {
        ESP_LOGW(kTag, "play url decrypt failed");
        set_detail("播放地址解密失败");
        return Result::Parse;
    }
    return Result::Ok;
}

}  // namespace ximalaya
}  // namespace passport
