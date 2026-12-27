// 喜马拉雅 service on the badge, owned by its own App (independent of 播客).
// Flow: QR login (passport.ximalaya.com) -> my subscribed albums -> album tracks -> v3 track page with the
// login cookie -> AES-encrypted MP3_64 CDN link -> AudioPipe MP3 decoder (through the Radio pipeline).
#include "native_services.hpp"
#include "ximalaya/ximalaya_api.h"
#include "cJSON.h"
#include "esp_heap_caps.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "freertos/stream_buffer.h"
#include "freertos/task.h"
#include <algorithm>
#include <array>
#include <atomic>
#include <cinttypes>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <ctime>
#include <memory>
#include <new>

namespace passport {
namespace {
constexpr char kTag[] = "ximalaya_service";

// ximalaya::Cancelled is a plain function pointer; bridge it to the owning service's generation.
const NativeServices *s_xmSelf = nullptr;
bool ximalayaCancelled() { return !s_xmSelf || s_xmSelf->isCancelled(); }
int64_t nowUs() { return esp_timer_get_time(); }

constexpr size_t kMaxAlbums = 40;
constexpr uint32_t kMp3BytesPerSec = 8000;  // 64 kbps MP3

size_t clipUtf8(char *dst, size_t capacity, const char *src, size_t maxBytes) {
    if (!src) src = "";
    size_t n = std::min(strlen(src), std::min(capacity - 1, maxBytes));
    while (n && (static_cast<unsigned char>(src[n]) & 0xc0) == 0x80) --n;
    std::memcpy(dst, src, n);
    dst[n] = 0;
    return n;
}

// Writes the envelope into a fixed stack buffer: no heap allocation for the once-per-second status updates,
// so the MP3 decoder's tables (~40 KiB in total, one ~23 KiB block) stay free and unfragmented while playing.
struct JsonOut {
    char *buf;
    size_t cap;
    size_t used{};
    bool overflow{};
    explicit JsonOut(char *b, size_t c) : buf(b), cap(c) {
        if (cap) buf[0] = 0;
    }
    void raw(const char *s, size_t n) {
        if (overflow || used + n + 1 > cap) {
            overflow = true;
            return;
        }
        std::memcpy(buf + used, s, n);
        used += n;
        buf[used] = 0;
    }
    void lit(const char *s) { raw(s, strlen(s)); }
    void ch(char c) {
        if (overflow || used + 2 > cap) {
            overflow = true;
            return;
        }
        buf[used++] = c;
        buf[used] = 0;
    }
    void num(long long v) {
        char t[24];
        const int n = std::snprintf(t, sizeof(t), "%lld", v);
        raw(t, static_cast<size_t>(n));
    }
    // Quoted JSON string clipped to maxBytes at a UTF-8 boundary. Quotes/backslashes fold to safe ASCII and
    // control bytes become spaces, so the text never needs escaping and never exceeds the clip.
    void str(const char *s, size_t maxBytes) {
        ch('"');
        if (!s) s = "";
        size_t n = std::min(strlen(s), maxBytes);
        while (n && (static_cast<unsigned char>(s[n]) & 0xc0) == 0x80) --n;
        if (overflow || used + n + 2 > cap) {
            overflow = true;
            return;
        }
        for (size_t i = 0; i < n; ++i) {
            unsigned char c = static_cast<unsigned char>(s[i]);
            if (c == '"') c = '\'';
            else if (c == '\\') c = '/';
            else if (c < 0x20 || c == 0x7f) c = ' ';
            buf[used++] = static_cast<char>(c);
        }
        buf[used] = 0;
        ch('"');
    }
};

struct XmCred {
    static constexpr uint32_t kVersion = 1;
    uint32_t version{kVersion};  // mediaLoad/mediaSave reject blobs from another layout
    char cookie[160]{};
    uint64_t uid{};
    char nick[32]{};
};

// 播放书签: the last track heard and how far it got, kept in NVS so the next visit opens right there.
struct XmBookmark {
    static constexpr uint32_t kVersion = 1;
    uint32_t version{kVersion};
    uint32_t albumId{};
    uint16_t trackIndex{};
    uint32_t posBytes{};
    uint32_t pos{};
    uint32_t dur{};
    char title[72]{};
    char artist[40]{};
};

struct XmSession {
    XmCred cred{};
    std::array<ximalaya::Album, kMaxAlbums> albums{};
    size_t albumCount{};
    uint16_t albumBase{};
    uint32_t albumId{};
    std::array<ximalaya::Track, XimalayaView::kRows> tracks{};
    std::array<uint64_t, XimalayaView::kRows> trackIds{};
    uint16_t trackTotal{}, pageStart{}, pageCount{};
    int32_t trackIndex{-1};
    char title[72]{}, artist[40]{};
    char qrId[40]{}, qrText[176]{}, detail[72]{};
    int64_t pollAt{}, shownAt{};
    char songUrl[512]{};
    uint32_t pos{}, dur{}, posBytes{};
    bool playing{}, ended{}, paused{};
};

template <size_t N> void copyStr(char (&dst)[N], const char *src) {
    if (!src) src = "";
    size_t n = std::min(strlen(src), N - 1);
    while (n && (static_cast<unsigned char>(src[n]) & 0xc0) == 0x80) --n;  // never split a UTF-8 character
    std::memcpy(dst, src, n);
    dst[n] = 0;
}

// Publishes the same envelope as NativeServices::publish plus a "ximalaya" payload.
// Rows/detail are clipped so the document always stays under Message::json (2048 bytes); a longer one used
// to be dropped silently, leaving the previous page/song on screen and the request pending forever.
void publishXimalaya(NativeServices &self, const NativeServices::Job &job, const XmSession &s, uint8_t view,
                     const char *state, const char *phase, uint16_t base, uint16_t total, uint16_t start,
                     const char *const *rows = nullptr) {
    char out[2048];
    JsonOut j(out, sizeof(out));
    j.lit("{\"app\":"); j.num(static_cast<long long>(job.app));
    j.lit(",\"generation\":"); j.num(job.generation);
    j.lit(",\"request\":"); j.num(job.request);
    j.lit(",\"stream\":true,\"state\":"); j.str(state, 60);
    j.lit(",\"phase\":"); j.str(phase, 10);
    j.lit(",\"value\":\"\",\"lines\":[");
    // The shared status overlay (and the assistant's telemetry) shows lines[0] as the second line: put the
    // one-line failure reason there.
    char hint[84]{};
    clipUtf8(hint, sizeof(hint), s.detail[0] ? s.detail : state, 80);
    j.str(hint, 80);
    for (unsigned i = 1; i < 4; ++i) { j.ch(','); j.str("", 0); }
    j.lit("]");
    const long long now = static_cast<long long>(time(nullptr));
    if (now > 1700000000) { j.lit(",\"epoch\":"); j.num(now); }
    j.lit(",\"ximalaya\":{\"view\":"); j.num(view);
    j.lit(",\"qr\":"); j.str(s.qrText, 175);
    j.lit(",\"nick\":"); j.str(s.cred.nick, 31);
    j.lit(",\"status\":"); j.str(state, 60);
    j.lit(",\"detail\":"); j.str(s.detail, 72);
    j.lit(",\"base\":"); j.num(base);
    j.lit(",\"total\":"); j.num(total);
    j.lit(",\"start\":"); j.num(start);
    j.lit(",\"pos\":"); j.num(s.pos);
    j.lit(",\"dur\":"); j.num(s.dur);
    j.lit(",\"rows\":[");
    bool first = true;
    if (rows) for (unsigned i = 0; i < XimalayaView::kRows; ++i) {
        if (!rows[i] || !*rows[i]) break;
        if (!first) j.ch(',');
        first = false;
        // The row text is "name|note" (the shared renderer splits into two labels); clip to what the UI
        // labels hold (name[72], note[36]).
        const char *bar = std::strchr(rows[i], '|');
        char name[64]{}, sub[36]{};
        if (bar) {
            char full[120]{};
            const size_t len = std::min<size_t>(static_cast<size_t>(bar - rows[i]), sizeof(full) - 1);
            std::memcpy(full, rows[i], len);
            clipUtf8(name, sizeof(name), full, 56);
            clipUtf8(sub, sizeof(sub), bar + 1, 30);
        } else {
            clipUtf8(name, sizeof(name), rows[i], 56);
        }
        j.lit("{\"n\":"); j.str(name, 56);
        j.lit(",\"s\":"); j.str(sub, 30);
        j.ch('}');
    }
    j.lit("]}}");
    if (!j.overflow) self.replyRaw(out);
}

// Builds the 10 visible rows for the current view and publishes it.
void showState(NativeServices &self, const NativeServices::Job &job, XmSession &s, uint8_t view, const char *state,
               const char *phase = "ready", const char *note = nullptr, uint16_t listBase = 0xffff) {
    (void)note;
    char rows[XimalayaView::kRows][116]{};
    uint16_t base = 0, total = 0, start = 0;
    if (view == 1) {
        const size_t count = s.albumCount;
        base = listBase == 0xffff ? s.albumBase : listBase;
        total = static_cast<uint16_t>(count + 1);  // trailing 扫码登录 / 退出登录
        if (base >= total) base = 0;
        for (unsigned i = 0; i < XimalayaView::kRows && base + i < total; ++i) {
            const size_t idx = base + i;
            if (idx == count) {
                std::snprintf(rows[i], sizeof(rows[i]), "%s|%s", *s.cred.cookie ? "退出登录" : "扫码登录",
                              *s.cred.cookie ? "logout" : "qr");
            } else {
                const auto &a = s.albums[idx];
                std::snprintf(rows[i], sizeof(rows[i]), "%s|%s", a.name[0] ? a.name : "未命名专辑", a.anchor);
            }
        }
    } else if (view == 2) {
        total = s.trackTotal;
        start = s.pageStart;
        for (unsigned i = 0; i < s.pageCount && i < XimalayaView::kRows; ++i) {
            const auto &t = s.tracks[i];
            const uint32_t d = t.duration;
            std::snprintf(rows[i], sizeof(rows[i]), "%u %s|%u:%02u", unsigned(s.pageStart + i + 1),
                          t.title[0] ? t.title : "未知曲目", unsigned(d / 60), unsigned(d % 60));
        }
    } else if (view == 3) {
        std::snprintf(rows[0], sizeof(rows[0]), "%s|%s", s.title[0] ? s.title : "正在播放", s.artist);
    }
    const char *ptrs[XimalayaView::kRows]{};
    for (unsigned i = 0; i < XimalayaView::kRows; ++i) ptrs[i] = rows[i];
    publishXimalaya(self, job, s, view, state, phase, base, total, start, ptrs);
}

void loadCred(NativeServices &, XmSession &s) {
    XmCred saved{};
    if (mediaLoad("xm_cred", saved) && saved.version == XmCred::kVersion) s.cred = saved;
}

void saveCred(NativeServices &, XmSession &s) { mediaSave("xm_cred", s.cred); }

// Fetches 「我的订阅」 up to kMaxAlbums albums (pages of 20).
bool fetchAlbums(NativeServices &, XmSession &s, ximalaya::Result *why = nullptr) {
    s.albumCount = 0;
    ximalaya::Result last = ximalaya::Result::Ok;
    for (unsigned page = 1; page <= 2; ++page) {
        const size_t room = kMaxAlbums - s.albumCount;
        if (!room) break;
        size_t n = 0;
        const auto r = ximalaya::subscriptions(s.cred.cookie, page, 20, s.albums.data() + s.albumCount, room, &n,
                                              ximalayaCancelled);
        if (r != ximalaya::Result::Ok) {
            last = r;
            if (page == 1) {
                s.albumCount = 0;
                if (why) *why = r;
                return false;
            }
            break;
        }
        s.albumCount += n;
        if (n < 20) break;
    }
    if (why) *why = last;
    return true;
}

// Fetches a 10-track page (start is a 0-based track offset).
bool fetchPage(NativeServices &self, const NativeServices::Job &job, XmSession &s, uint16_t start, bool announce) {
    if (start >= s.trackTotal) return false;
    const unsigned page = start / XimalayaView::kRows + 1;
    const unsigned want = std::min<unsigned>(XimalayaView::kRows, s.trackTotal - start);
    size_t count = 0;
    uint32_t total = 0;
    const auto r = ximalaya::album_tracks(s.albumId, page, XimalayaView::kRows, s.tracks.data(),
                                          XimalayaView::kRows, &count, &total, ximalayaCancelled);
    if (r != ximalaya::Result::Ok || !count || count > want) return false;
    if (total) s.trackTotal = static_cast<uint16_t>(std::min<uint32_t>(total, 65535));
    for (size_t i = 0; i < count; ++i) s.trackIds[i] = s.tracks[i].id;
    s.pageStart = start;
    s.pageCount = static_cast<uint16_t>(count);
    if (announce) showState(self, job, s, 2, "选择曲目");
    return true;
}

bool openAlbum(NativeServices &self, const NativeServices::Job &job, XmSession &s, size_t index) {
    if (index >= s.albumCount) return false;
    s.albumId = s.albums[index].id;
    s.trackTotal = 0;
    s.pageStart = s.pageCount = 0;
    s.trackIndex = -1;
    s.songUrl[0] = 0;
    showState(self, job, s, 2, "正在获取曲目…", "loading");
    uint32_t total = 0;
    size_t count = 0;
    const auto r = ximalaya::album_tracks(s.albumId, 1, XimalayaView::kRows, s.tracks.data(), XimalayaView::kRows,
                                          &count, &total, ximalayaCancelled);
    if (r != ximalaya::Result::Ok || !count) {
        showState(self, job, s, 1, "曲目获取失败，确认重试", "error");
        return false;
    }
    s.trackTotal = static_cast<uint16_t>(std::min<uint32_t>(total ? total : static_cast<uint32_t>(count), 65535));
    s.pageStart = 0;
    s.pageCount = static_cast<uint16_t>(count);
    for (size_t i = 0; i < count; ++i) s.trackIds[i] = s.tracks[i].id;
    showState(self, job, s, 2, "选择曲目");
    return true;
}

// Read-ahead ring for the MP3 stream (same idea as the NetEase service): a small reader task fills the ring while
// the decoder plays, so a WiFi pause drains the ring instead of the speaker's 40 ms I2S DMA queue.
struct XmStream {
    esp_http_client_handle_t client{};
    StreamBufferHandle_t ring{};
    size_t size{};
    SemaphoreHandle_t done{};
    TaskHandle_t task{};
    std::atomic<bool> stop{}, finished{};
    std::atomic<int> result{};
    static void run(void *argument) {
        auto &s = *static_cast<XmStream *>(argument);
        uint8_t chunk[512];
        unsigned stalls = 0;
        int n = 0;
        while (!s.stop.load()) {
            if (xStreamBufferSpacesAvailable(s.ring) < sizeof(chunk)) {
                vTaskDelay(pdMS_TO_TICKS(10));
                continue;
            }
            n = esp_http_client_read(s.client, reinterpret_cast<char *>(chunk), sizeof(chunk));
            if (n > 0) {
                stalls = 0;
                xStreamBufferSend(s.ring, chunk, static_cast<size_t>(n), 0);
                continue;
            }
            if (n == -ESP_ERR_HTTP_EAGAIN && ++stalls < 24) continue;
            break;
        }
        s.result.store(n);
        s.finished.store(true);
        xSemaphoreGive(s.done);
        vTaskDelete(nullptr);
    }
    bool begin(esp_http_client_handle_t c) {
        if (!done && !(done = xSemaphoreCreateBinary())) return false;
        if (!ring) {
            const size_t largest = heap_caps_get_largest_free_block(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT);
            // Leave 32 KiB of contiguous heap: the decoder's first frame allocates a ~23 KiB block plus
            // ~8 KiB/smaller tables before any sound comes out, so the ring must not split that block. With
            // less room the stream simply runs without the ring (direct read) and keeps the big block intact.
            size = std::min<size_t>(6144, largest > 32768 ? largest - 32768 : 0) & ~size_t(511);
            if (size < 1024 || !(ring = xStreamBufferCreate(size, 1))) {
                size = 0;
                return false;
            }
        }
        xStreamBufferReset(ring);
        client = c;
        stop.store(false);
        finished.store(false);
        result.store(0);
        esp_http_client_set_timeout_ms(client, 300);  // short join on pause/next; 24 timeouts still give 7 s
        if (xTaskCreate(run, "xm_rx", 2560, this, 4, &task) != pdPASS) {
            task = nullptr;
            client = nullptr;
            return false;
        }
        return true;
    }
    void end() {
        if (!task) return;
        stop.store(true);
        xSemaphoreTake(done, portMAX_DELAY);  // the task gives done once, as it ends
        task = nullptr;
    }
    void release() {
        end();
        if (ring) {
            vStreamBufferDelete(ring);
            ring = nullptr;
            size = 0;
        }
    }
    size_t buffered() const { return xStreamBufferBytesAvailable(ring); }
    size_t prefill() const { return size / 2; }
    ~XmStream() {
        end();
        if (ring) vStreamBufferDelete(ring);
        if (done) vSemaphoreDelete(done);
    }
};

}  // namespace

void NativeServices::ximalaya() {
    struct CancelBridge {
        explicit CancelBridge(const NativeServices *self) { s_xmSelf = self; }
        ~CancelBridge() { s_xmSelf = nullptr; }
    } cancelBridge(this);
    // Session lives in the shared static arena (~7 KiB, see native_services.hpp) so entering Ximalaya does not
    // take a big heap block that the MP3 decoder would then miss.
    static_assert(sizeof(XmSession) <= kServiceSessionArena, "XmSession outgrew the service session arena");
    XmSession *const s = new (serviceSessionArena()) XmSession();
    // HTTPS calls and the MP3 decoder need the heap Bluetooth holds: main stops BLE while this is set, and the
    // page releases it once only a list or a paused player is on screen.
    needMemory(true);
    loadCred(*this, *s);
    esp_http_client_handle_t client = nullptr;
    uint8_t bytes[1024];
    int64_t savedAt = 0, shownAt = 0, bookAt = 0;
    size_t skip = 0;
    int64_t contentEnd = -1, readTotal = 0;
    unsigned stalls = 0, retries = 0;
    bool fresh = false;
    XmStream stream;
    bool useRing = false;
    const auto close = [&]() {
        // Join the reader task before closing its HTTP client; the ring is kept for the next track.
        if (useRing) {
            stream.end();
            useRing = false;
        }
        if (client) {
            esp_http_client_close(client);
            esp_http_client_cleanup(client);
            client = nullptr;
        }
        audio_.stop();
        s->playing = false;
    };
    // Bookmark save/clear (see XmBookmark). posBytes is what the Range resume asks for; pos is only for display.
    const auto saveBook = [&](uint32_t posBytes, uint32_t pos) {
        if (s->trackIndex < 0 || !s->albumId || !s->title[0]) return;
        XmBookmark b{};
        b.albumId = s->albumId;
        b.trackIndex = static_cast<uint16_t>(s->trackIndex);
        b.posBytes = posBytes; b.pos = pos; b.dur = s->dur;
        copyStr(b.title, s->title);
        copyStr(b.artist, s->artist);
        mediaSave("xm_book", b);
    };
    const auto clearBook = [&]() { XmBookmark none{}; mediaSave("xm_book", none); };
    // The play API hands out an https:// CDN link, but a TLS session kept open for the whole stream (~20 KiB)
    // does not fit beside the MP3 decoder tables (~28 KiB). The CDN also answers plain HTTP, so try HTTP first
    // and keep HTTPS only as a fallback.
    const auto openTrack = [&](uint32_t off) -> esp_http_client_handle_t {
        if (!std::strncmp(s->songUrl, "https://", 8)) {
            char http[512];
            std::strcpy(http, "http://");
            std::strcpy(http + 7, s->songUrl + 8);
            if (auto c = openStream(http, 5000, off, false)) return c;
            return openStream(s->songUrl, 5000, off, true);
        }
        return openStream(s->songUrl, 5000, off, false);
    };
    const auto streamFailed = [&](int code) {
        error_ = code;
        if (client) socketError_ = esp_http_client_get_errno(client);
        close();
        saveBook(s->posBytes, s->pos);
        if (retries < 2) {
            ++retries;
            showState(*this, current_, *s, 3, "重新连接…", "loading");
            retryPause(retries);
        } else {
            s->songUrl[0] = 0;
            showState(*this, current_, *s, 3, "连接断开，确认重试", "error");
        }
    };
    // Selects a track of the open album (fetching its page when needed), asks for its URL and lets the next
    // loop pass open the stream. Shared by Confirm on a row, Next/Prev and end-of-track auto advance.
    const auto playTrack = [&](int idx) -> bool {
        if (idx < 0 || idx >= s->trackTotal) return false;
        // Stop the current stream first: a new track page and URL need the memory the playing decoder holds.
        close();
        const unsigned start = static_cast<unsigned>(idx) / XimalayaView::kRows * XimalayaView::kRows;
        if (start != s->pageStart && !fetchPage(*this, current_, *s, static_cast<uint16_t>(start), false)) {
            showState(*this, current_, *s, 3, "切歌失败，确认重试", "error");
            return false;
        }
        s->trackIndex = idx;
        const auto &t = s->tracks[static_cast<size_t>(idx - s->pageStart)];
        copyStr(s->title, t.title);
        s->artist[0] = 0;
        s->dur = t.duration;
        char url[512]{}, title[72]{}, artist[40]{};
        uint32_t d = 0;
        const auto r = ximalaya::track_url(s->cred.cookie, s->trackIds[static_cast<size_t>(idx - s->pageStart)],
                                           url, sizeof(url), title, sizeof(title), artist, sizeof(artist), &d,
                                           ximalayaCancelled);
        if (r != ximalaya::Result::Ok || !url[0]) {
            s->songUrl[0] = 0;
            s->paused = true;
            s->ended = false;
            showState(*this, current_, *s, 3,
                      r == ximalaya::Result::NoMemory ? "内存不足，确认重试" : "该曲目无法播放（需会员或已购）",
                      "error");
            return false;
        }
        copyStr(s->songUrl, url);
        if (title[0]) copyStr(s->title, title);
        copyStr(s->artist, artist);
        if (d) s->dur = d;
        s->pos = s->posBytes = 0;
        s->ended = s->paused = false;
        saveBook(0, 0);
        showState(*this, current_, *s, 3, "正在连接…", "loading");
        return true;
    };
    const auto finishTrack = [&]() {
        // End of the MP3 file: continue in order with the next track of the album; the last one stops here.
        close();
        if (s->trackIndex >= 0 && s->trackIndex + 1 < s->trackTotal) {
            playTrack(s->trackIndex + 1);
            return;
        }
        s->ended = true;
        s->paused = true;
        if (s->dur && s->pos > s->dur) s->pos = s->dur;
        saveBook(0, 0);  // next visit starts this last track from its beginning
        showState(*this, current_, *s, 3, "播放结束");
    };
    const auto loggedIn = [&]() { return s->cred.cookie[0] != 0; };
    const auto ensureQr = [&]() {
        char id[40]{};
        s->detail[0] = 0;
        const auto r = ximalaya::qr_gen(id, sizeof(id), ximalayaCancelled);
        if (r != ximalaya::Result::Ok || !id[0]) {
            s->qrId[0] = 0;
            s->qrText[0] = 0;
            s->pollAt = nowUs() + 4000000;
            copyStr(s->detail, ximalaya::last_detail());
            if (!s->detail[0]) copyStr(s->detail, ximalaya::result_text(r));
            ESP_LOGW(kTag, "qr_gen failed (%s): %s", ximalaya::result_text(r), s->detail);
            return false;
        }
        s->detail[0] = 0;
        copyStr(s->qrId, id);
        std::snprintf(s->qrText, sizeof(s->qrText),
                      "https://mobile.ximalaya.com/passport-sign-mobile/qrcode/login/%s/qrcode-7172636f6465"
                      "?to=ximalaya-web",
                      s->qrId);
        s->pollAt = nowUs() + 2000000;
        return true;
    };
    const auto loginState = [&](const char *state, const char *phase = "ready") {
        showState(*this, current_, *s, 0, state, phase, nullptr);
    };
    const auto showAlbums = [&]() {
        ximalaya::Result why = ximalaya::Result::Ok;
        if (!fetchAlbums(*this, *s, &why)) {
            if (why == ximalaya::Result::Api) {
                copyStr(s->cred.cookie, "");
                s->cred.uid = 0;
                s->cred.nick[0] = 0;
                saveCred(*this, *s);
                ensureQr();
                loginState("登录已失效，请重新扫码", "error");
                return false;
            }
            showState(*this, current_, *s, 1, "专辑获取失败，确认重试", "error", nullptr, 0);
            return false;
        }
        s->albumBase = 0;
        showState(*this, current_, *s, 1, "选择专辑", "ready", nullptr, 0);
        return true;
    };
    const auto pollQr = [&]() {
        char cookie[160]{};
        int code = -1;
        const auto r = ximalaya::qr_poll(s->qrId, &code, cookie, sizeof(cookie), ximalayaCancelled);
        if (r != ximalaya::Result::Ok) {
            s->pollAt = nowUs() + 4000000;
            if (r == ximalaya::Result::NoMemory && !*s->cred.cookie) loginState("内存不足，确认重试", "error");
            return;
        }
        if (cookie[0]) {
            uint64_t uid = 0;
            char nick[40]{};
            const auto ar = ximalaya::account(cookie, &uid, nick, sizeof(nick), ximalayaCancelled);
            if (ar == ximalaya::Result::Api) {
                copyStr(s->cred.cookie, "");
                s->cred.uid = 0;
                s->cred.nick[0] = 0;
                saveCred(*this, *s);
                ensureQr();
                loginState("登录失败，请重新扫码", "error");
                return;
            }
            copyStr(s->cred.cookie, cookie);
            s->cred.uid = uid;
            copyStr(s->cred.nick, nick);
            saveCred(*this, *s);
            clearBook();  // a fresh login starts without the previous account's bookmark
            s->qrText[0] = 0;
            showAlbums();  // leave the QR page: fetch albums and switch the page to the list view
            return;
        }
        s->pollAt = nowUs() + 2000000;
        if (code == 32001) {
            ensureQr();
            loginState("二维码已过期，请重新扫码");
        } else if (code > 0 && code != 32000) {
            s->pollAt = nowUs() + 1500000;
            loginState("已扫码，请在手机确认");
        }
    };
    XmBookmark book{};
    const bool hasBook = mediaLoad("xm_book", book) && book.title[0];
    // Opens the album and page saved in the bookmark and lands on the player page paused at the saved
    // position; Confirm then asks for a fresh play URL and resumes with a Range request from there.
    const auto restoreLast = [&]() -> bool {
        if (!book.title[0] || !book.albumId) return false;
        showState(*this, current_, *s, 2, "正在恢复上次播放…", "loading");
        uint32_t total = 0;
        size_t count = 0;
        const auto r = ximalaya::album_tracks(book.albumId, 1, XimalayaView::kRows, s->tracks.data(),
                                              XimalayaView::kRows, &count, &total, ximalayaCancelled);
        if (r != ximalaya::Result::Ok || !count) return false;
        s->albumId = book.albumId;
        s->trackTotal = static_cast<uint16_t>(std::min<uint32_t>(total ? total : static_cast<uint32_t>(count), 65535));
        if (book.trackIndex >= s->trackTotal) return false;
        s->pageStart = 0;
        s->pageCount = static_cast<uint16_t>(count);
        for (size_t i = 0; i < count; ++i) s->trackIds[i] = s->tracks[i].id;
        if (book.trackIndex >= count) {  // the saved track is on a later page
            const unsigned start = unsigned(book.trackIndex) / XimalayaView::kRows * XimalayaView::kRows;
            if (!fetchPage(*this, current_, *s, static_cast<uint16_t>(start), false)) return false;
        }
        s->trackIndex = book.trackIndex;
        const auto &t = s->tracks[static_cast<size_t>(book.trackIndex - s->pageStart)];
        copyStr(s->title, t.title[0] ? t.title : book.title);
        copyStr(s->artist, book.artist);
        s->dur = t.duration ? t.duration : book.dur;
        s->pos = book.pos; s->posBytes = book.posBytes;
        if (s->dur && s->pos > s->dur) s->pos = s->dur;
        s->songUrl[0] = 0;
        s->paused = true; s->ended = false; s->playing = false;
        showState(*this, current_, *s, 3, "上次播放，确认继续");
        return true;
    };
    // Enter: restore a saved login, or show a fresh QR code.
    if (loggedIn()) {
        uint64_t uid = 0;
        char nick[40]{};
        const auto ar = ximalaya::account(s->cred.cookie, &uid, nick, sizeof(nick), ximalayaCancelled);
        ESP_LOGI(kTag, "restore login: account=%s", ximalaya::result_text(ar));
        if (ar == ximalaya::Result::Api) {
            copyStr(s->cred.cookie, "");
            s->cred.uid = 0;
            s->cred.nick[0] = 0;
            saveCred(*this, *s);
        } else if (ar == ximalaya::Result::Ok) {
            s->cred.uid = uid;
            copyStr(s->cred.nick, nick);
        }
    }
    if (loggedIn()) {
        if (!(hasBook && restoreLast())) showAlbums();
    }
    else {
        loginState("正在获取二维码…", "loading");
        const bool qr = ensureQr();
        loginState(qr ? "打开喜马拉雅 App 扫一扫" : "二维码获取失败，确认重试", qr ? "ready" : "error");
    }
    savedAt = nowUs();
    unsigned qrAuto = 0;

    while (!cancelled()) {
        Job action{};
        const bool hasAction = xQueueReceive(actions_, &action, pdMS_TO_TICKS(client ? 0 : 100)) == pdTRUE &&
                               action.generation == current_.generation;
        if (hasAction) {
            current_.request = action.request;
            retries = 0;
            qrAuto = 0;
            const char *op = action.operation;
            if (strcmp(op, "back:tracks")) needMemory(true);
            if (!strcmp(op, "enter") || !strcmp(op, "refresh")) {
                if (loggedIn()) {
                    s->albumBase = 0;
                    showAlbums();
                } else {
                    loginState("正在获取二维码…", "loading");
                    const bool qr = ensureQr();
                    loginState(qr ? "打开喜马拉雅 App 扫一扫" : "二维码获取失败，确认重试", qr ? "ready" : "error");
                }
            } else if (!strcmp(op, "qr")) {
                copyStr(s->cred.cookie, "");
                s->cred.uid = 0;
                s->cred.nick[0] = 0;
                saveCred(*this, *s);
                clearBook();
                loginState("正在获取二维码…", "loading");
                const bool qr = ensureQr();
                loginState(qr ? "打开喜马拉雅 App 扫一扫" : "二维码获取失败，确认重试", qr ? "ready" : "error");
            } else if (!strcmp(op, "logout")) {
                copyStr(s->cred.cookie, "");
                s->cred.uid = 0;
                s->cred.nick[0] = 0;
                saveCred(*this, *s);
                clearBook();
                close();
                s->songUrl[0] = 0;
                s->trackIndex = -1;
                s->paused = s->ended = false;
                loginState("正在获取二维码…", "loading");
                const bool qr = ensureQr();
                loginState(qr ? "已退出登录" : "已退出登录，确认重试", qr ? "ready" : "error");
            } else if (loggedIn() && (!strcmp(op, "lists") || !strncmp(op, "lists:", 6))) {
                if (!strcmp(op, "lists") || !strncmp(op, "lists:", 6)) {
                    if (!strncmp(op, "lists:", 6)) {
                        const int maxBase = std::max(0, static_cast<int>(s->albumCount + 1) - static_cast<int>(XimalayaView::kRows));
                        const char* arg = op + 6;
                        if (!strcmp(arg, "last")) s->albumBase = static_cast<uint16_t>(maxBase);
                        else if (!strcmp(arg, "first")) s->albumBase = 0;
                        else {
                            const int delta = atoi(arg);
                            if (delta < 0)
                                s->albumBase = static_cast<uint16_t>(
                                    std::max(0, static_cast<int>(s->albumBase) + delta * static_cast<int>(XimalayaView::kRows)));
                            else if (delta > 0)
                                s->albumBase = static_cast<uint16_t>(
                                    std::min(maxBase, static_cast<int>(s->albumBase) + delta * static_cast<int>(XimalayaView::kRows)));
                        }
                        if (s->albumBase > maxBase) s->albumBase = static_cast<uint16_t>(maxBase);
                    } else if (!s->albumCount) {
                        showAlbums();
                        needMemory(client != nullptr || !loggedIn() || (*s->songUrl && !s->paused && !s->ended));
                        continue;
                    } else {
                        s->albumBase = 0;
                    }
                    showState(*this, current_, *s, 1, "选择专辑", "ready", nullptr, s->albumBase);
                }
            } else if (loggedIn() && !strncmp(op, "list:", 5)) {
                const int idx = atoi(op + 5);
                if (idx >= 0 && static_cast<size_t>(idx) < s->albumCount) openAlbum(*this, current_, *s, static_cast<size_t>(idx));
            } else if (loggedIn() && !strncmp(op, "page:", 5)) {
                const unsigned start = static_cast<unsigned>(std::max(0, atoi(op + 5)));
                if (start < s->trackTotal) {
                    showState(*this, current_, *s, 2, "正在获取曲目…", "loading");
                    if (!fetchPage(*this, current_, *s, static_cast<uint16_t>(start), true))
                        showState(*this, current_, *s, 2, "曲目获取失败，确认重试", "error");
                }
            } else if (loggedIn() && !strncmp(op, "play:", 5)) {
                const int idx = atoi(op + 5);
                if (idx >= 0 && idx < s->trackTotal) playTrack(idx);
            } else if (!strcmp(op, "back:tracks")) {
                if (!s->ended) saveBook(s->posBytes, s->pos);
                close();
                // Leaving the player must also stop the loop from re-opening the stream.
                s->songUrl[0] = 0;
                s->paused = s->ended = false;
                s->playing = false;
                if (s->pageCount) showState(*this, current_, *s, 2, "选择曲目");
                else if (loggedIn()) showState(*this, current_, *s, 1, "选择专辑", "ready", nullptr, s->albumBase);
            } else if (s->trackIndex >= 0 && (!strcmp(op, "toggle") || !strcmp(op, "next") || !strcmp(op, "prev"))) {
                const auto playing = [&]() { return s->trackIndex >= 0 && !cancelled(); };
                if (!strcmp(op, "toggle")) {
                    if (client) {
                        // Pause: keep the byte offset and time so Confirm resumes from here.
                        close();
                        s->paused = true;
                        saveBook(s->posBytes, s->pos);
                        showState(*this, current_, *s, 3, "已暂停");
                    } else if (*s->songUrl && s->ended) {
                        // Finished track: Confirm plays it again from the start.
                        s->ended = false;
                        s->paused = false;
                        s->posBytes = 0;
                        s->pos = 0;
                        showState(*this, current_, *s, 3, "正在连接…", "loading");
                    } else if (s->paused && !*s->songUrl) {
                        // Back from the bookmark: ask for a fresh play URL (CDN links expire), then the loop
                        // below opens the stream with a Range request at posBytes.
                        char url[512]{}, title[72]{}, artist[40]{};
                        uint32_t d = 0;
                        const auto r = ximalaya::track_url(
                            s->cred.cookie, s->trackIds[static_cast<size_t>(s->trackIndex - s->pageStart)], url,
                            sizeof(url), title, sizeof(title), artist, sizeof(artist), &d, ximalayaCancelled);
                        if (r != ximalaya::Result::Ok || !url[0]) {
                            s->songUrl[0] = 0;
                            showState(*this, current_, *s, 3,
                                      r == ximalaya::Result::NoMemory ? "内存不足，确认重试" : "该曲目无法播放（需会员或已购）",
                                      "error");
                        } else {
                            copyStr(s->songUrl, url);
                            if (title[0]) copyStr(s->title, title);
                            if (artist[0]) copyStr(s->artist, artist);
                            if (d) s->dur = d;
                            s->paused = false;
                            showState(*this, current_, *s, 3, "正在连接…", "loading");
                        }
                    } else if (*s->songUrl && s->paused) {
                        s->paused = false;
                        showState(*this, current_, *s, 3, "正在连接…", "loading");
                    } else if (*s->songUrl) {
                        showState(*this, current_, *s, 3, "正在连接…", "loading");
                    }
                } else if (playing()) {
                    const int delta = !strcmp(op, "next") ? 1 : -1;
                    const int idx = s->trackIndex + delta;
                    if (idx >= 0 && idx < s->trackTotal) playTrack(idx);
                }
            }
        }
        // QR polling while unauthenticated; after a failure, try twice more on its own (WiFi settling).
        if (!loggedIn() && s->qrId[0] && nowUs() >= s->pollAt) pollQr();
        if (!loggedIn() && !s->qrId[0] && qrAuto < 2 && nowUs() >= s->pollAt) {
            ++qrAuto;
            loginState("正在获取二维码…", "loading");
            const bool qr = ensureQr();
            loginState(qr ? "打开喜马拉雅 App 扫一扫" : "二维码获取失败，确认重试", qr ? "ready" : "error");
        }
        // Start playback when a URL was prepared, the player is not paused, and no stream is open.
        if (loggedIn() && s->trackIndex >= 0 && *s->songUrl && !client && !s->paused && !cancelled()) {
            const uint32_t offset = s->posBytes;
            // Resume after a pause with a Range request; skipping to a frame boundary is the decoder's job.
            client = openTrack(offset);
            if (!client && offset) {
                // The CDN ignored the Range header: play from the beginning instead of failing.
                s->posBytes = 0;
                s->pos = 0;
                client = openTrack(0);
            }
            if (!client) {
                s->songUrl[0] = 0;
                char why[72];
                std::snprintf(why, sizeof(why), "音频连接失败 err=%d tls=%d sock=%d http=%u", error_.load(),
                              tlsError_.load(), socketError_.load(), httpStatus_.load());
                copyStr(s->detail, why);
                showState(*this, current_, *s, 3, "连接失败，确认重试", "error");
            } else {
                // A server that answers 200 to a Range request sends the whole file again.
                if (offset && httpStatus_ == 200) {
                    s->posBytes = 0;
                    s->pos = 0;
                }
                const int64_t length = esp_http_client_get_content_length(client);
                // 64 kbps MP3: about 8000 bytes per second. On a 206 the length covers only the rest.
                if (length > 0) {
                    s->dur = static_cast<uint32_t>((s->posBytes + length) / kMp3BytesPerSec);
                    contentEnd = s->posBytes + length;
                } else contentEnd = -1;
                readTotal = 0;
                // Reuse the Radio MP3 pipeline: AudioPipe::start only sets up a decoder for Radio, and
                // process(4) only decodes when mode_ == Radio.
                if (!audio_.start(App::Radio, current_.generation, true)) {
                    close();
                    s->songUrl[0] = 0;
                    showState(*this, current_, *s, 3, "播放内存不足", "error");
                } else if (heap_caps_get_free_size(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT) < 43 * 1024 ||
                           heap_caps_get_largest_free_block(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT) < 24 * 1024) {
                    // The MP3 decoder's tables need ~40 KiB in total including one ~23 KiB block; when the heap
                    // cannot offer that, the decoder would fail silently (MEM_LACK) and look like "正在播放"
                    // with no sound. Say so instead.
                    close();
                    s->paused = true;
                    s->ended = false;
                    s->pos = 0;
                    s->posBytes = 0;
                    s->detail[0] = 0;
                    showState(*this, current_, *s, 3, "内存不足，无法播放", "error");
                } else {
                    s->playing = true;
                    fresh = s->posBytes == 0;
                    skip = 0;
                    if (s->posBytes == 0) s->pos = 0;
                    shownAt = savedAt = nowUs();
                    useRing = stream.begin(client);
                    if (useRing) {
                        // Buffer about half the ring before decoding starts, so a WiFi pause drains the ring
                        // instead of the speaker's 40 ms I2S DMA queue.
                        const size_t want = stream.prefill();
                        if (stream.buffered() < want) showState(*this, current_, *s, 3, "正在缓冲…", "loading");
                        const int64_t until = nowUs() + 1200000;
                        while (!cancelled() && nowUs() < until && stream.buffered() < want && !stream.finished.load())
                            vTaskDelay(pdMS_TO_TICKS(10));
                    }
                    s->detail[0] = 0;
                    showState(*this, current_, *s, 3, "正在播放");
                }
            }
        }
        // Keep BLE's memory only while it is needed: QR login (polls HTTPS), a pending/playing stream. Lists and
        // a paused player hand it back so the computer link reconnects.
        needMemory(client != nullptr || !loggedIn() || (*s->songUrl && !s->paused && !s->ended));
        if (!client) continue;
        if (contentEnd > 0 && readTotal >= contentEnd) {
            finishTrack();
            continue;
        }
        int count = 0;
        if (useRing) {
            count = static_cast<int>(xStreamBufferReceive(stream.ring, bytes, sizeof(bytes), 0));
            if (count == 0) {
                if (!stream.finished.load()) {
                    // Reader still fetching: yield a little so the actions queue stays responsive.
                    vTaskDelay(pdMS_TO_TICKS(4));
                    continue;
                }
                const int result = stream.result.load();
                if (result == 0) finishTrack();
                else streamFailed(result);
                continue;
            }
        } else {
            count = esp_http_client_read(client, reinterpret_cast<char *>(bytes), sizeof(bytes));
            if (count <= 0) {
                if (count == -ESP_ERR_HTTP_EAGAIN && ++stalls < 4) continue;
                if (count == 0) finishTrack();
                else streamFailed(count);
                continue;
            }
            stalls = 0;
        }
        if (count > 0) {
            readTotal += count;
            if (fresh) {
                fresh = false;
                if (count >= 10 && !std::memcmp(bytes, "ID3", 3))
                    skip = 10 + ((bytes[6] & 127) << 21 | (bytes[7] & 127) << 14 | (bytes[8] & 127) << 7 | (bytes[9] & 127));
            }
            const size_t drop = std::min(skip, static_cast<size_t>(count));
            skip -= drop;
            // Accumulate bytes: each 1024-byte read is well under a second, so adding whole seconds per read kept
            // pos at 0 forever.
            s->posBytes += static_cast<uint32_t>(count - static_cast<int>(drop));
            s->pos = s->posBytes / kMp3BytesPerSec;
            if (count > static_cast<int>(drop)) {
                const uint32_t decBefore = audio_.decoded.load();
                if (!audio_.nativeInput(4, bytes + drop, count - drop)) {
                    close();
                    s->paused = true;
                    showState(*this, current_, *s, 3, "当前音频无法解码", "error");
                    continue;
                }
                // The decoder reports ESP_AUDIO_ERR_MEM_LACK (-2) when its tables do not fit; AudioPipe skips
                // that frame silently, so without this check the UI would sit on "正在播放" forever.
                if (audio_.decoderResult.load() == -2 && audio_.decoded.load() == decBefore) {
                    close();
                    s->paused = true;
                    s->pos = 0;
                    s->posBytes = 0;
                    showState(*this, current_, *s, 3, "内存不足，无法播放", "error");
                    continue;
                }
            }
            if (nowUs() - shownAt > 1000000) {
                shownAt = nowUs();
                showState(*this, current_, *s, 3, "正在播放");
                if (nowUs() - bookAt > 10000000) {  // keep the bookmark close to the real spot, without wearing NVS
                    bookAt = nowUs();
                    saveBook(s->posBytes, s->pos);
                }
            }
            if (nowUs() - savedAt > 60000000) savedAt = nowUs();
        }
        stackFree_ = uxTaskGetStackHighWaterMark(nullptr);
    }
    needMemory(false);
    if (!s->ended) saveBook(s->posBytes, s->pos);
    close();
}

}  // namespace passport
