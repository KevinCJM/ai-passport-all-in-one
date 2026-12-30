// NetEase Cloud Music service on the badge, integrated with NativeServices.
// Protocol layer adapted from https://github.com/manchunx7-bit/passport-os (MIT License).
#include "native_services.hpp"
#include "netease/netease_api.h"
#include "netease/netease_catalog.h"
#include "netease/netease_lyrics.h"
#include "netease/netease_url_cache.h"
#include "cJSON.h"
#include "esp_crt_bundle.h"
#include "esp_heap_caps.h"
#include "esp_http_client.h"
#include "esp_log.h"
#include "esp_random.h"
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
static constexpr char kTag[] = "netease_service";
// netease::Cancelled is a plain function pointer; bridge it to the owning service's generation.
const NativeServices* s_neSelf = nullptr;
bool neteaseCancelled() { return !s_neSelf || s_neSelf->isCancelled(); }
int64_t nowUs() { return esp_timer_get_time(); }

struct Json{cJSON* value{};~Json(){cJSON_Delete(value);}Json()=default;explicit Json(cJSON* v):value(v){}Json(const Json&)=delete;Json& operator=(const Json&)=delete;};

struct NeCred {
    static constexpr uint32_t kVersion = 1;
    uint32_t version{kVersion};  // mediaLoad/mediaSave reject blobs from another layout
    char cookie[netease::kCookieBytes]{};
    char device[40]{};
    uint64_t uid{};
    char nick[32]{};
};

// 播放书签: the last song heard and how far it got, kept in NVS so the next visit opens right there.
struct NeBookmark {
    static constexpr uint32_t kVersion = 1;
    uint32_t version{kVersion};
    uint16_t listIndex{};
    uint16_t songIndex{};
    uint32_t posBytes{};
    uint32_t pos{};
    uint32_t dur{};
    char title[72]{};
    char artist[44]{};
};

// 播放模式: whether the list plays in order or in shuffled order (kept apart from the bookmark so an existing
// bookmark survives this layout change).
struct NeMode {
    static constexpr uint32_t kVersion = 1;
    uint32_t version{kVersion};
    uint8_t shuffle{};
};

struct NeSession {
    NeCred cred{};
    std::array<netease::Playlist, netease::kHomeEntries + 19> lists{};
    size_t listCount{};
    uint16_t listBase{};
    std::array<uint64_t, 400> ids{};
    uint16_t trackCount{};
    std::array<netease::Song, NeteaseView::kRows> page{};
    uint16_t pageStart{}, pageCount{};
    char qrKey[64]{}, qrUrl[176]{};
    int qrCode{801};
    int64_t pollAt{}, showAt{};
    int listIndex{-1}, songIndex{-1};
    char songUrl[512]{};
    uint32_t pos{}, dur{}, posBytes{};
    bool playing{}, ended{}, paused{};
    bool shuffle{};  // 随机播放: the next song is drawn from the songs of the open list not played yet this round
    std::array<uint32_t, 13> shufMask{};  // one bit per song index (400 ids at most) still to be drawn
    uint16_t shufLeft{};
    std::array<uint16_t, 8> hist{};  // songs just played, so Prev can step back while shuffling
    uint8_t histLen{};
    char nowTitle[72]{}, nowArtist[44]{};  // the selected song, independent of the page currently loaded
    uint8_t view{};
    char state[64]{}, phase[8]{}, note[64]{};
    uint32_t publishSeq{};
    alignas(8) uint8_t lyricBuf[2048]{};
    std::unique_ptr<netease::Lyrics> lyrics;
    char lyricLines[4][96]{};
    uint8_t lyricLine{255};
};

// Clips to capacity-1 and maxBytes without splitting a UTF-8 character (the 2 KiB message budget).
size_t clipUtf8(char* dst, size_t capacity, const char* src, size_t maxBytes) {
    if (!src) src = "";
    size_t n = std::min(strlen(src), std::min(capacity - 1, maxBytes));
    while (n && (static_cast<unsigned char>(src[n]) & 0xc0) == 0x80) --n;
    std::memcpy(dst, src, n);
    dst[n] = 0;
    return n;
}

template<size_t N> void copyStr(char (&dst)[N], const char* src) {
    if (!src) src = "";
    size_t n = std::min(strlen(src), N - 1);
    while (n && (static_cast<unsigned char>(src[n]) & 0xc0) == 0x80) --n;  // never split a UTF-8 character
    std::memcpy(dst, src, n);
    dst[n] = 0;
}

// Writes the envelope into a fixed stack buffer: no heap allocation at all for the once-per-second status
// updates, so the MP3 decoder's ~28 KiB stays free and unfragmented while music plays.
struct JsonOut {
    char* buf;
    size_t cap;
    size_t used{};
    bool overflow{};
    explicit JsonOut(char* b, size_t c) : buf(b), cap(c) { if (cap) buf[0] = 0; }
    void raw(const char* s, size_t n) {
        if (overflow || used + n + 1 > cap) { overflow = true; return; }
        std::memcpy(buf + used, s, n);
        used += n;
        buf[used] = 0;
    }
    void lit(const char* s) { raw(s, strlen(s)); }
    void ch(char c) { if (overflow || used + 2 > cap) { overflow = true; return; } buf[used++] = c; buf[used] = 0; }
    void num(long long v) { char t[24]; const int n = std::snprintf(t, sizeof(t), "%lld", v); raw(t, static_cast<size_t>(n)); }
    // Quoted JSON string clipped to maxBytes at a UTF-8 boundary. Quotes/backslashes fold to safe ASCII and
    // control bytes become spaces, so the text never needs escaping and never exceeds the clip.
    void str(const char* s, size_t maxBytes) {
        ch('"');
        if (!s) s = "";
        size_t n = std::min(strlen(s), maxBytes);
        while (n && (static_cast<unsigned char>(s[n]) & 0xc0) == 0x80) --n;
        if (overflow || used + n + 2 > cap) { overflow = true; return; }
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

// Publishes the same envelope as NativeServices::publish plus a "netease" payload.
// Clipped rows/lyrics keep the document under Message::json (2048 bytes); a longer one used to be dropped
// silently, leaving the previous page/song on screen and the request pending forever.
void publishNetease(NativeServices& self, const NativeServices::Job& job, const NeSession& s,
                    uint8_t view, const char* state, const char* phase, const char* note,
                    uint16_t base, uint16_t total, uint16_t start, const char* const* rows = nullptr) {
    char out[2048];
    JsonOut j(out, sizeof(out));
    j.lit("{\"app\":"); j.num(static_cast<long long>(job.app));
    j.lit(",\"generation\":"); j.num(job.generation);
    j.lit(",\"request\":"); j.num(job.request);
    j.lit(",\"stream\":true,\"state\":"); j.str(state, 60);
    j.lit(",\"phase\":"); j.str(phase, 10);
    j.lit(",\"value\":\"\",\"lines\":[");
    // Top-level lines are only shown as the connection/error overlay hint: short ("name artist", no '|').
    for (unsigned i = 0; i < 4; ++i) {
        if (i) j.ch(',');
        char hint[64]{};
        clipUtf8(hint, sizeof(hint), rows && rows[i] ? rows[i] : "", 48);
        for (char* c = hint; *c; ++c) if (*c == '|') *c = ' ';
        j.str(hint, 48);
    }
    j.lit("]");
    const long long now = static_cast<long long>(time(nullptr));
    if (now > 1700000000) { j.lit(",\"epoch\":"); j.num(now); }
    j.lit(",\"netease\":{\"view\":"); j.num(view);
    j.lit(",\"shuf\":"); j.num(s.shuffle ? 1 : 0);
    if (*s.qrUrl) { j.lit(",\"qr\":"); j.str(s.qrUrl, 175); }
    j.lit(",\"nick\":"); j.str(s.cred.nick, 31);
    j.lit(",\"status\":"); j.str(state, 60);
    j.lit(",\"base\":"); j.num(base);
    j.lit(",\"total\":"); j.num(total);
    j.lit(",\"start\":"); j.num(start);
    j.lit(",\"pos\":"); j.num(s.pos);
    j.lit(",\"dur\":"); j.num(s.dur);
    j.lit(",\"lyric\":"); j.num(s.lyricLine);
    j.lit(",\"rows\":[");
    bool first = true;
    if (rows) for (unsigned i = 0; i < NeteaseView::kRows; ++i) {
        if (!rows[i] || !*rows[i]) break;
        if (!first) j.ch(',');
        first = false;
        // The row text is "name|note" (the shared renderer splits into two labels); clip to what the UI
        // labels hold (name[72], note[36]).
        const char* bar = std::strchr(rows[i], '|');
        char name[64]{}, sub[32]{};
        if (bar) {
            char full[80]{};
            const size_t len = std::min<size_t>(static_cast<size_t>(bar - rows[i]), sizeof(full) - 1);
            std::memcpy(full, rows[i], len);
            clipUtf8(name, sizeof(name), full, 63);
            clipUtf8(sub, sizeof(sub), bar + 1, 31);
        } else {
            clipUtf8(name, sizeof(name), rows[i], 63);
        }
        j.lit("{\"n\":"); j.str(name, 63); j.lit(",\"s\":"); j.str(sub, 31); j.ch('}');
    }
    j.lit("],\"lyrics\":[");
    for (unsigned i = 0; i < 4; ++i) {
        if (i) j.ch(',');
        j.str(s.lyricLines[i], 95);
    }
    j.lit("]}");
    if (note && *note) { j.lit(",\"notice\":"); j.str(note, 63); }
    j.ch('}');
    if (!j.overflow) self.replyRaw(out);
}

// Builds the 10 visible rows for the current view and publishes it.
void showState(NativeServices& self, const NativeServices::Job& job, NeSession& s,
               uint8_t view, const char* state, const char* phase = "ready",
               const char* note = nullptr, uint16_t listBase = 0xffff) {
    char rows[NeteaseView::kRows][116]{};
    uint16_t base = 0, total = 0, start = 0;
    if (view == 1) {
        const size_t count = s.listCount;
        base = listBase == 0xffff ? s.listBase : listBase;
        total = static_cast<uint16_t>(count + 1);  // trailing 扫码登录 / 退出登录
        if (base >= total) base = 0;
        for (unsigned i = 0; i < NeteaseView::kRows && base + i < total; ++i) {
            const size_t idx = base + i;
            if (idx == count) {
                std::snprintf(rows[i], sizeof(rows[i]), "%s|%s", *s.cred.cookie ? "退出登录" : "扫码登录",
                              *s.cred.cookie ? "logout" : "qr");
            } else {
                const auto& p = s.lists[idx];
                // Built-in entries (每日推荐, the charts) have no count until they are opened; showing a
                // literal 0 was misleading, so a zero count is left blank.
                if (p.count) std::snprintf(rows[i], sizeof(rows[i]), "%s|%u", p.name, unsigned(p.count));
                else std::snprintf(rows[i], sizeof(rows[i]), "%s", p.name);
            }
        }
    } else if (view == 2) {
        total = s.trackCount + 1;  // the row after the last song is the 随机播放 switch
        start = s.pageStart;
        for (unsigned i = 0; i < s.pageCount && i < NeteaseView::kRows; ++i) {
            const auto& t = s.page[i];
            // Song number and title on the left; the artist alone in the right column (no " - " prefix).
            std::snprintf(rows[i], sizeof(rows[i]), "%u %s|%s", s.pageStart + i + 1,
                          t.name[0] ? t.name : "未知歌曲", t.artist);
        }
        if (s.pageStart + s.pageCount == s.trackCount && s.pageCount < NeteaseView::kRows)
            std::snprintf(rows[s.pageCount], sizeof(rows[s.pageCount]), "随机播放|%s", s.shuffle ? "开" : "关");
    } else if (view == 3) {
        // Always the song that was selected (play/next/prev), never a row of whatever page happens to be loaded.
        if (s.nowTitle[0]) std::snprintf(rows[0], sizeof(rows[0]), "%s|%s", s.nowTitle, s.nowArtist);
        else if (s.songIndex >= 0 && s.songIndex >= s.pageStart &&
                 static_cast<size_t>(s.songIndex - s.pageStart) < s.pageCount) {
            const auto& t = s.page[s.songIndex - s.pageStart];
            std::snprintf(rows[0], sizeof(rows[0]), "%s|%s", t.name[0] ? t.name : "正在播放", t.artist);
        }
    }
    const char* ptrs[NeteaseView::kRows]{};
    for (unsigned i = 0; i < NeteaseView::kRows; ++i) ptrs[i] = rows[i];
    s.view = view;
    copyStr(s.state, state);
    copyStr(s.phase, phase);
    copyStr(s.note, note ? note : "");
    ++s.publishSeq;
    publishNetease(self, job, s, view, state, phase, note, base, total, start, ptrs);
}

void loadCred(NativeServices&, NeSession& s) {
    NeCred saved{};
    if (mediaLoad("ne_cred", saved)) s.cred = saved;
    netease::set_device_id(s.cred.device);
    if (!s.cred.device[0]) {
        const uint32_t rnd = esp_random();
        std::snprintf(s.cred.device, sizeof(s.cred.device), "%08x%08x", unsigned(rnd), unsigned(esp_random()));
        copyStr(s.cred.cookie, "");
        mediaSave("ne_cred", s.cred);
    }
}

void saveCred(NativeServices&, NeSession& s) { mediaSave("ne_cred", s.cred); }

bool fetchLists(NativeServices& self, const NativeServices::Job& job, NeSession& s) {
    netease::Playlist fav{};
    const size_t maxUser = s.lists.size() - netease::kHomeEntries;
    size_t count = 0;
    const auto r = netease::user_playlists(s.cred.cookie[0] ? s.cred.cookie : nullptr, s.cred.uid,
                                           s.lists.data() + netease::kHomeEntries, maxUser, &count, &fav,
                                           neteaseCancelled);
    if (r != netease::Result::Ok) {
        ESP_LOGW(kTag, "playlists failed: %s", netease::result_text(r));
        showState(self, job, s, 1, "歌单获取失败，确认重试", "error", netease::result_text(r));
        return false;
    }
    netease::fill_home_entries(s.lists.data(), fav);
    s.listCount = netease::kHomeEntries + count;
    ESP_LOGI(kTag, "playlists ok: total=%u", unsigned(s.listCount));
    return true;
}

bool fetchPage(NativeServices& self, const NativeServices::Job& job, NeSession& s, uint16_t start,
               bool announce = true) {
    if (start > s.trackCount) return false;
    if (start == s.trackCount) {
        // The row right after the last song is the 随机播放 switch: on a list whose length is a multiple of
        // the page size it gets a page of its own.
        s.pageStart = start;
        s.pageCount = 0;
        if (announce) showState(self, job, s, 2, "选择歌曲");
        return true;
    }
    const size_t n = std::min<size_t>(NeteaseView::kRows, s.trackCount - start);
    uint64_t ids[NeteaseView::kRows]{};
    std::memcpy(ids, s.ids.data() + start, n * sizeof(uint64_t));
    const auto r = netease::song_details(ids, n, s.page.data(), neteaseCancelled);
    if (r != netease::Result::Ok) return false;
    s.pageStart = start;
    s.pageCount = static_cast<uint16_t>(n);
    if (announce) showState(self, job, s, 2, "选择歌曲");
    return true;
}

bool openList(NativeServices& self, const NativeServices::Job& job, NeSession& s, size_t index) {
    if (index >= s.listCount) return false;
    size_t n = 0;
    const auto& pl = s.lists[index];
    netease::Result r = netease::Result::Api;
    s.nowTitle[0] = s.nowArtist[0] = 0;
    showState(self, job, s, 2, "正在获取曲目…", "loading");
    if (pl.kind == netease::PlaylistKind::Daily)
        r = netease::daily_songs(s.cred.cookie, s.ids.data(), s.ids.size(), &n, neteaseCancelled);
    else
        r = netease::playlist_tracks(s.cred.cookie[0] ? s.cred.cookie : nullptr, pl.id,
                                     s.ids.data(), s.ids.size(), &n, neteaseCancelled);
    if (r != netease::Result::Ok || !n) {
        showState(self, job, s, 1, "曲目获取失败，确认重试", "error", netease::result_text(r));
        return false;
    }
    s.trackCount = static_cast<uint16_t>(n);
    s.listIndex = static_cast<int>(index);
    s.songIndex = -1;
    s.shufLeft = 0; s.histLen = 0;  // a new list starts a fresh shuffle round
    return fetchPage(self, job, s, 0);
}

// NESTREAM_BEGIN
// Read-ahead ring for the MP3 stream: the decoder blocks on the speaker's 40 ms I2S DMA, so reading the socket
// on the same task turned any WiFi pause longer than that into an audio gap. A small reader task fills the ring
// while the decoder plays (2 KiB is about 0.13 s of 128 kbps audio; fallback: no ring). Kept small because the
// MP3 decoder needs ~28 KiB of internal heap on its first frame.
struct NeStream {
    esp_http_client_handle_t client{};
    StreamBufferHandle_t ring{};
    size_t size{};
    SemaphoreHandle_t done{};
    TaskHandle_t task{};
    std::atomic<bool> stop{}, finished{};
    std::atomic<int> result{};
    static void run(void* argument) {
        auto& s = *static_cast<NeStream*>(argument);
        uint8_t chunk[512];
        unsigned stalls = 0;
        int n = 0;
        while (!s.stop.load()) {
            // Read first and let the send wait for space: polling the free space every 10 ms turned the ring into
            // bursts and delayed refills exactly when the consumer had just caught up.
            n = esp_http_client_read(s.client, reinterpret_cast<char*>(chunk), sizeof(chunk));
            if (n > 0) {
                stalls = 0;
                size_t sent = 0;
                // Keep waiting for ring space until the whole chunk is queued: a single 50 ms timeout used to
                // drop the rest and report end-of-stream whenever the decoder held the ring full longer than
                // that, cutting the song short and jumping to the next one. Only a stop request ends early.
                while (sent < static_cast<size_t>(n) && !s.stop.load()) {
                    sent += xStreamBufferSend(s.ring, chunk + sent, static_cast<size_t>(n) - sent,
                                              pdMS_TO_TICKS(100));
                }
                if (sent < static_cast<size_t>(n)) break;  // stop requested while waiting for space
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
            const size_t freeNow = heap_caps_get_free_size(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT);
            const size_t largest = heap_caps_get_largest_free_block(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT);
            // 6 KiB (384 ms at 128 kbps) still underran on WiFi/CDN stalls, so aim for 10 KiB (640 ms).
            // The MP3 decoder allocates ~28 KiB on its first frame, including an 8 KiB block: keep a 12 KiB
            // contiguous block for it and 44 KiB free overall after the ring, otherwise fall back to a smaller
            // ring or to direct reads instead of starving the decoder.
            const size_t byLargest = largest > 12288 ? largest - 12288 : 0;
            const size_t byFree = freeNow > 45056 ? freeNow - 45056 : 0;
            size = std::min<size_t>(10240, std::min(byLargest, byFree)) & ~size_t(511);
            if (size < 1024 || !(ring = xStreamBufferCreate(size, 1))) { size = 0; return false; }
        }
        xStreamBufferReset(ring);
        client = c;
        stop.store(false);
        finished.store(false);
        result.store(0);
        esp_http_client_set_timeout_ms(client, 300);  // short join on pause/next; 24 timeouts still give 7 s
        if (xTaskCreate(run, "ne_rx", 2560, this, 4, &task) != pdPASS) { task = nullptr; client = nullptr; return false; }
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
        if (ring) { vStreamBufferDelete(ring); ring = nullptr; size = 0; }
    }
    size_t buffered() const { return xStreamBufferBytesAvailable(ring); }
    // Start decoding only once the ring is mostly full: beginning at 1/2 left just ~190 ms of cushion.
    size_t prefill() const { return size - size / 4; }
    ~NeStream() { end(); if (ring) vStreamBufferDelete(ring); if (done) vSemaphoreDelete(done); }
};
// NESTREAM_END

// The play-URL request uses HTTPS; a failed request must not be reported as "需要会员" when the real cause
// is low memory or a network error.
const char* songPlayError(netease::Result r) {
    switch (r) {
        case netease::Result::NoMemory: return "内存不足，请重试";
        case netease::Result::Network:
        case netease::Result::Http: return "网络异常，请重试";
        case netease::Result::Parse: return "数据异常，请重试";
        case netease::Result::Cancelled: return "已取消";
        default: return "无版权或需要会员";
    }
}

void refreshLyrics(NativeServices&, NeSession& s) {
    for (auto& line : s.lyricLines) line[0] = 0;
    s.lyricLine = 255;
    if (!s.lyrics || !s.dur) return;
    const int at = s.lyrics->line_at(s.pos * 1000u);  // pos is seconds of MP3 bytes; LRC indexes milliseconds
    if (at < 0) return;
    // Row 1 always holds the line playing at 'at' (row 0 is the line before it, rows 2-3 the next ones),
    // so the highlight stays on row 1 while the four rows scroll.
    s.lyricLine = 1;
    for (int i = 0; i < 4; ++i) {
        const int idx = at + i - 1;
        if (idx >= 0 && idx < static_cast<int>(s.lyrics->count()))
            s.lyrics->text(static_cast<size_t>(idx), s.lyricLines[i], sizeof(s.lyricLines[i]));
    }
}
}  // namespace

void NativeServices::netease() {
    struct CancelBridge {
        explicit CancelBridge(const NativeServices* self) { s_neSelf = self; }
        ~CancelBridge() { s_neSelf = nullptr; }
    } cancelBridge(this);
    // One static session (shared arena with Ximalaya, native_services.hpp) instead of ~10 KiB on the heap for
    // the whole visit: the heap keeps its large blocks contiguous (HTTPS needs a 20 KiB block, the MP3 decoder
    // ~28 KiB at its first frame).
    static_assert(sizeof(NeSession) <= kServiceSessionArena, "NeSession outgrew the service session arena");
    NeSession* const s = new (serviceSessionArena()) NeSession();
    s->lyrics.reset();
    s->cred = NeCred{};
    s->listCount = 0; s->listBase = 0; s->trackCount = 0; s->pageStart = s->pageCount = 0;
    s->qrKey[0] = 0; s->qrUrl[0] = 0; s->qrCode = 801; s->pollAt = s->showAt = 0;
    s->listIndex = -1; s->songIndex = -1;
    s->songUrl[0] = 0; s->pos = s->dur = s->posBytes = 0;
    s->playing = s->ended = s->paused = false;
    s->shuffle = false; s->shufLeft = 0; s->histLen = 0;
    s->nowTitle[0] = s->nowArtist[0] = 0;
    s->lyricLines[0][0] = s->lyricLines[1][0] = s->lyricLines[2][0] = s->lyricLines[3][0] = 0;
    s->lyricLine = 255;
    s->view = 0; s->state[0] = s->phase[0] = s->note[0] = 0; s->publishSeq = 0;
    s->lyrics.reset(new (std::nothrow) netease::Lyrics(s->lyricBuf, sizeof(s->lyricBuf)));
    // HTTPS calls and the MP3 decoder need the heap Bluetooth holds: main stops BLE while this is set, and the
    // page releases it once only a list or a paused player is on screen.
    needMemory(true);
    loadCred(*this, *s);
    { NeMode mode{}; if (mediaLoad("ne_mode", mode)) s->shuffle = mode.shuffle != 0; }
    esp_http_client_handle_t client = nullptr;
    uint8_t bytes[1024];
    int64_t savedAt = 0, shownAt = 0, bookAt = 0;
    size_t skip = 0;
    int64_t contentEnd = -1, readTotal = 0;
    unsigned stalls = 0, retries = 0;
    bool fresh = false;
    NeStream stream;
    bool useRing = false;
    const auto close = [&]() {
        // Join the reader task before closing its HTTP client; the ring is released too so its block is back in
        // the heap for the next HTTPS request and for the decoder of the next track.
        if (useRing) { stream.end(); useRing = false; }
        stream.release();
        if (client) { esp_http_client_close(client); esp_http_client_cleanup(client); client = nullptr; }
        audio_.stop();
        s->playing = false;
    };
    // Bookmark save/clear (see NeBookmark). posBytes is what the Range resume asks for; pos is only for display.
    const auto saveBook = [&](uint32_t posBytes, uint32_t pos) {
        if (s->listIndex < 0 || s->songIndex < 0 || !s->nowTitle[0]) return;
        NeBookmark b{};
        b.listIndex = static_cast<uint16_t>(s->listIndex);
        b.songIndex = static_cast<uint16_t>(s->songIndex);
        b.posBytes = posBytes; b.pos = pos; b.dur = s->dur;
        copyStr(b.title, s->nowTitle);
        copyStr(b.artist, s->nowArtist);
        mediaSave("ne_book", b);
    };
    const auto clearBook = [&]() { NeBookmark none{}; mediaSave("ne_book", none); };
    // 随机播放: a round plays every song of the open list once in random order before starting over. The mask
    // marks the songs not drawn yet; the current song is never drawn again until the round restarts.
    const auto shuffleReset = [&]() {
        for (auto& w : s->shufMask) w = 0;
        for (int i = 0; i < s->trackCount && i < 400; ++i) s->shufMask[i >> 5] |= 1u << (i & 31);
        s->shufLeft = static_cast<uint16_t>(s->trackCount);
    };
    const auto shuffleDrop = [&](int idx) {
        if (idx < 0 || idx >= s->trackCount) return;
        const uint32_t bit = 1u << (idx & 31);
        uint32_t& word = s->shufMask[idx >> 5];
        if (word & bit) { word &= ~bit; if (s->shufLeft) --s->shufLeft; }
    };
    const auto shufflePick = [&]() -> int {
        if (s->trackCount <= 0) return -1;
        shuffleDrop(s->songIndex);
        if (s->shufLeft == 0) { shuffleReset(); shuffleDrop(s->songIndex); }
        if (s->shufLeft == 0) return s->songIndex;  // a one-song list: nothing else to draw
        uint32_t r = esp_random() % s->shufLeft;
        for (int i = 0; i < s->trackCount; ++i) {
            if ((s->shufMask[i >> 5] & (1u << (i & 31))) && r-- == 0) {
                shuffleDrop(i);
                return i;
            }
        }
        return -1;
    };
    const auto pushHist = [&](int idx) {
        if (idx < 0) return;
        if (s->histLen && s->hist[s->histLen - 1] == idx) return;
        if (static_cast<size_t>(s->histLen) == s->hist.size()) {
            for (size_t i = 1; i < s->hist.size(); ++i) s->hist[i - 1] = s->hist[i];
            --s->histLen;
        }
        s->hist[s->histLen++] = static_cast<uint16_t>(idx);
    };
    const auto saveMode = [&]() { NeMode mode{}; mode.shuffle = s->shuffle ? 1 : 0; mediaSave("ne_mode", mode); };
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
    // Remember the selected song's title/artist so view 3 never shows another row of the loaded page.
    const auto captureNow = [&]() {
        if (s->songIndex >= s->pageStart &&
            static_cast<size_t>(s->songIndex - s->pageStart) < s->pageCount) {
            const auto& t = s->page[s->songIndex - s->pageStart];
            copyStr(s->nowTitle, t.name[0] ? t.name : "未知歌曲");
            copyStr(s->nowArtist, t.artist);
        } else {
            s->nowTitle[0] = 0; s->nowArtist[0] = 0;
        }
    };
    // Selects a track of the open list (fetching its page when needed), finds its URL and starts playback on
    // the next loop pass. Used by the manual Confirm/Next/Prev keys and by end-of-track auto advance.
    const auto startTrack = [&](int idx) -> bool {
        if (idx < 0 || idx >= s->trackCount) return false;
        // Stop the current stream first: fetching a new page and the song URL needs HTTPS memory that the
        // playing decoder would otherwise hold.
        close();
        const unsigned start = static_cast<unsigned>(idx) / NeteaseView::kRows * NeteaseView::kRows;
        if (start != s->pageStart && !fetchPage(*this, current_, *s, static_cast<uint16_t>(start), false)) {
            showState(*this, current_, *s, 3, "切歌失败，确认重试", "error");
            return false;
        }
        s->songIndex = idx;
        captureNow();
        if (s->shuffle) { shuffleDrop(idx); pushHist(idx); }
        s->songUrl[0] = 0;  // a failed lookup must never fall back to the previous song
        s->pos = s->dur = s->posBytes = 0;
        s->ended = s->paused = false;
        s->lyricLine = 255;
        const uint64_t id = s->ids[idx];
        char url[512]{}; bool trial = false;
        const auto r = netease::song_url(s->cred.cookie, id, url, sizeof(url), &trial, neteaseCancelled);
        if (r != netease::Result::Ok || !url[0]) {
            // Show the player page so the error overlay names the song that was chosen.
            showState(*this, current_, *s, 3, songPlayError(r), "error");
            return false;
        }
        copyStr(s->songUrl, url);
        if (s->lyrics) {
            const auto lr = netease::lyric(id, *s->lyrics, neteaseCancelled);
            if (lr != netease::Result::Ok) s->lyrics->clear();
        }
        for (auto& line : s->lyricLines) line[0] = 0;
        saveBook(0, 0);
        showState(*this, current_, *s, 3, "正在连接音乐…", "loading");
        return true;
    };
    const auto finishTrack = [&]() {
        // End of the MP3 file: continue in order with the next song of the list (in shuffle mode: a random song
        // not played yet this round); the last one in order stops here.
        close();
        if (s->songIndex >= 0) {
            int next = -1;
            if (s->shuffle) {
                next = shufflePick();
                if (next == s->songIndex) next = -1;  // one-song list: stop instead of repeating forever
            } else if (s->songIndex + 1 < s->trackCount) {
                next = s->songIndex + 1;
            }
            if (next >= 0) {
                startTrack(next);
                return;
            }
        }
        s->ended = true; s->paused = true;
        if (s->dur && s->pos > s->dur) s->pos = s->dur;
        saveBook(0, 0);  // next visit starts this last song from its beginning
        refreshLyrics(*this, *s);
        showState(*this, current_, *s, 3, "播放结束");
    };
    const auto loggedIn = [&]() { return s->cred.cookie[0] && s->cred.uid; };
    const auto ensureQr = [&]() {
        char key[64]{};
        if (netease::qr_key(key, sizeof(key), neteaseCancelled) != netease::Result::Ok || !key[0]) return false;
        copyStr(s->qrKey, key);
        std::snprintf(s->qrUrl, sizeof(s->qrUrl),
                      "https://music.163.com/login?codekey=%s&chainId=v1_%s_pc_login_%" PRId64,
                      key, s->cred.device, static_cast<int64_t>(time(nullptr) * 1000));
        s->qrCode = 801;
        s->pollAt = nowUs() + 2000000;
        return true;
    };
    const auto loginState = [&](const char* state, const char* phase = "ready") {
        showState(*this, current_, *s, 0, state, phase, nullptr);
    };
    const auto showLists = [&]() {
        if (!fetchLists(*this, current_, *s)) return false;
        s->listBase = 0;
        showState(*this, current_, *s, 1, "选择歌单");
        return true;
    };
    const auto pollQr = [&]() {
        char cookie[netease::kCookieBytes]{};
        int code = 801;
        const auto r = netease::qr_poll(s->qrKey, &code, cookie, sizeof(cookie), neteaseCancelled);
        s->qrCode = code;
        if (r != netease::Result::Ok) {
            if (r == netease::Result::Api && code == 8821) loginState("登录请求被风控，确认重试", "error");
            else if (r == netease::Result::Api && code == 803) { ensureQr(); loginState("登录信息失效，请重新扫码", "error"); }
            else if (code != 801 && code != 802) loginState("网络异常，确认重试", "error");
            s->pollAt = nowUs() + 4000000;
            return;
        }
        if (code == 800) { ensureQr(); loginState("二维码已过期，请重新扫码"); return; }
        if (code == 801) { s->pollAt = nowUs() + 2000000; return; }
        if (code == 802) { s->pollAt = nowUs() + 1500000; loginState("已扫码，请在手机确认"); return; }
        if (code == 803 && cookie[0]) {
            char nick[64]{};
            uint64_t uid = 0;
            const auto ar = netease::account(cookie, &uid, nick, sizeof(nick), neteaseCancelled);
            ESP_LOGI(kTag, "qr confirmed: account=%s uid=%" PRIu64, netease::result_text(ar), uid);
            if (ar != netease::Result::Ok || !uid) {
                copyStr(s->cred.cookie, "");
                s->cred.uid = 0; s->cred.nick[0] = 0;
                saveCred(*this, *s);
                ensureQr();
                loginState(ar == netease::Result::NoMemory ? "内存不足，请重新扫码" : "登录失败，请重新扫码", "error");
                return;
            }
            copyStr(s->cred.cookie, cookie);
            s->cred.uid = uid;
            copyStr(s->cred.nick, nick);
            saveCred(*this, *s);
            clearBook();  // a fresh login starts without the previous account's bookmark
            s->qrUrl[0] = 0;
            showLists();  // leave the QR page: fetch playlists and switch the page to the list view
            return;
        }
        s->pollAt = nowUs() + 3000000;
    };
    NeBookmark book{};
    const bool hasBook = mediaLoad("ne_book", book) && book.title[0];
    // Opens the playlist and page saved in the bookmark and lands on the player page paused at the saved
    // position; Confirm then asks for a fresh play URL and resumes with a Range request from there.
    const auto restoreLast = [&]() -> bool {
        if (!book.title[0]) return false;
        if (!fetchLists(*this, current_, *s)) return true;  // the failure page is already published
        if (book.listIndex >= s->listCount) {
            s->listBase = 0;
            showState(*this, current_, *s, 1, "选择歌单");
            return true;
        }
        showState(*this, current_, *s, 2, "正在恢复上次播放…", "loading");
        const auto& pl = s->lists[book.listIndex];
        size_t n = 0;
        const auto r = pl.kind == netease::PlaylistKind::Daily
                           ? netease::daily_songs(s->cred.cookie, s->ids.data(), s->ids.size(), &n, neteaseCancelled)
                           : netease::playlist_tracks(s->cred.cookie[0] ? s->cred.cookie : nullptr, pl.id,
                                                      s->ids.data(), s->ids.size(), &n, neteaseCancelled);
        if (r != netease::Result::Ok || !n || book.songIndex >= n) return false;
        s->trackCount = static_cast<uint16_t>(n);
        s->listIndex = book.listIndex;
        const unsigned start = unsigned(book.songIndex) / NeteaseView::kRows * NeteaseView::kRows;
        if (!fetchPage(*this, current_, *s, static_cast<uint16_t>(start), false)) return false;
        s->songIndex = book.songIndex;
        captureNow();
        if (!s->nowTitle[0]) { copyStr(s->nowTitle, book.title); copyStr(s->nowArtist, book.artist); }
        s->songUrl[0] = 0;
        s->pos = book.pos; s->dur = book.dur; s->posBytes = book.posBytes;
        if (s->dur && s->pos > s->dur) s->pos = s->dur;
        s->paused = true; s->ended = false; s->playing = false;
        s->shufLeft = 0; s->histLen = 0;
        if (s->shuffle) { shuffleReset(); shuffleDrop(s->songIndex); pushHist(s->songIndex); }
        if (s->lyrics) {
            if (netease::lyric(s->ids[book.songIndex], *s->lyrics, neteaseCancelled) != netease::Result::Ok)
                s->lyrics->clear();
        }
        refreshLyrics(*this, *s);
        showState(*this, current_, *s, 3, "上次播放，确认继续");
        return true;
    };
    // Enter: restore a saved login, or show a fresh QR code.
    if (loggedIn()) {
        uint64_t uid = 0; char nick[64]{};
        const auto ar = netease::account(s->cred.cookie, &uid, nick, sizeof(nick), neteaseCancelled);
        ESP_LOGI(kTag, "restore login: account=%s", netease::result_text(ar));
        if (ar == netease::Result::Api) {
            copyStr(s->cred.cookie, "");
            s->cred.uid = 0; s->cred.nick[0] = 0;
            saveCred(*this, *s);
        } else if (ar == netease::Result::Ok) {
            s->cred.uid = uid;
            copyStr(s->cred.nick, nick);
        }
    }
    if (loggedIn()) {
        if (!(hasBook && restoreLast())) showLists();
    }
    else { ensureQr(); loginState("打开网易云 App 扫一扫"); }
    savedAt = nowUs();

    while (!cancelled()) {
        Job action{};
        const bool hasAction = xQueueReceive(actions_, &action, pdMS_TO_TICKS(client ? 0 : 100)) == pdTRUE &&
                               action.generation == current_.generation;
        if (hasAction) {
            current_.request = action.request;
            retries = 0;
            const uint32_t seqBefore = s->publishSeq;
            const char* op = action.operation;
            if (strcmp(op, "shuffle") && strcmp(op, "back:tracks")) needMemory(true);
            if (!strcmp(op, "enter") || !strcmp(op, "refresh")) {
                if (loggedIn()) showLists();
                else { ensureQr(); loginState("打开网易云 App 扫一扫"); }
            } else if (!strcmp(op, "qr")) {
                copyStr(s->cred.cookie, "");
                saveCred(*this, *s);
                clearBook();
                s->shufLeft = 0; s->histLen = 0;
                ensureQr(); loginState("打开网易云 App 扫一扫");
            } else if (!strcmp(op, "logout")) {
                copyStr(s->cred.cookie, "");
                s->cred.uid = 0; s->cred.nick[0] = 0;
                saveCred(*this, *s);
                clearBook();
                s->shufLeft = 0; s->histLen = 0;
                close(); ensureQr(); loginState("已退出登录");
            } else if (loggedIn() && (!strcmp(op, "lists") || !strncmp(op, "lists:", 6))) {
                if (fetchLists(*this, current_, *s)) {
                    const int maxBase = std::max(0, static_cast<int>(s->listCount + 1) - static_cast<int>(NeteaseView::kRows));
                    const char* arg = !strcmp(op, "lists") ? "" : op + 6;
                    if (!strcmp(arg, "last")) s->listBase = static_cast<uint16_t>(maxBase);
                    else if (!strcmp(arg, "first")) s->listBase = 0;
                    else {
                        const int delta = atoi(arg);
                        if (delta < 0) s->listBase = static_cast<uint16_t>(std::max(0, static_cast<int>(s->listBase) + delta * static_cast<int>(NeteaseView::kRows)));
                        else if (delta > 0) s->listBase = static_cast<uint16_t>(std::min(maxBase, static_cast<int>(s->listBase) + delta * static_cast<int>(NeteaseView::kRows)));
                        else s->listBase = 0;
                    }
                    showState(*this, current_, *s, 1, "选择歌单", "ready", nullptr, s->listBase);
                }
            } else if (loggedIn() && !strncmp(op, "list:", 5)) {
                const int idx = atoi(op + 5);
                if (idx >= 0 && size_t(idx) < s->listCount) openList(*this, current_, *s, size_t(idx));
            } else if (loggedIn() && !strncmp(op, "page:", 5)) {
                const unsigned start = static_cast<unsigned>(std::max(0, atoi(op + 5)));
                // start == trackCount is the page that holds only the 随机播放 switch (list length multiple of 10).
                if (start <= s->trackCount) showState(*this, current_, *s, 2, "正在获取曲目…", "loading");
                if (start <= s->trackCount) fetchPage(*this, current_, *s, static_cast<uint16_t>(start));
            } else if (loggedIn() && !strcmp(op, "shuffle")) {
                s->shuffle = !s->shuffle;
                saveMode();
                s->histLen = 0; s->shufLeft = 0;
                if (s->shuffle && s->trackCount > 0) {
                    shuffleReset();
                    if (s->songIndex >= 0) { shuffleDrop(s->songIndex); pushHist(s->songIndex); }
                }
                if (s->view == 1) showState(*this, current_, *s, 1, "选择歌单");
                else showState(*this, current_, *s, s->view, "选择歌曲", "ready");
            } else if (loggedIn() && !strncmp(op, "play:", 5)) {
                const int idx = atoi(op + 5);
                if (idx >= 0 && idx < s->trackCount) startTrack(idx);
            } else if (!strcmp(op, "back:tracks")) {
                if (!s->ended) saveBook(s->posBytes, s->pos);
                close();
                // Leaving the player must also stop the loop from re-opening the stream.
                s->songUrl[0] = 0; s->paused = s->ended = false; s->playing = false;
                s->nowTitle[0] = s->nowArtist[0] = 0;
                if (s->pageCount) showState(*this, current_, *s, 2, "选择歌曲");
                else if (loggedIn()) showLists();
                else { ensureQr(); loginState("打开网易云 App 扫一扫"); }
            } else if (s->songIndex >= 0 && (!strcmp(op, "toggle") || !strcmp(op, "next") || !strcmp(op, "prev"))) {
                if (!strcmp(op, "toggle")) {
                    if (client) {
                        // Pause: keep the byte offset and time so Confirm resumes from here.
                        close(); s->paused = true;
                        saveBook(s->posBytes, s->pos);
                        showState(*this, current_, *s, 3, "已暂停");
                    } else if (*s->songUrl && s->ended) {
                        // Finished track: Confirm plays it again from the start.
                        s->ended = false; s->paused = false; s->posBytes = 0; s->pos = 0;
                        showState(*this, current_, *s, 3, "正在连接音乐…", "loading");
                    } else if (s->paused && !*s->songUrl) {
                        // Back from the bookmark: ask for a fresh play URL (CDN links expire), then the loop
                        // below opens the stream with a Range request at posBytes.
                        char url[512]{}; bool trial = false;
                        const auto r = netease::song_url(s->cred.cookie, s->ids[s->songIndex], url, sizeof(url), &trial, neteaseCancelled);
                        if (r != netease::Result::Ok || !url[0]) {
                            showState(*this, current_, *s, 3, songPlayError(r), "error");
                        } else {
                            copyStr(s->songUrl, url);
                            if (s->lyrics) {
                                if (netease::lyric(s->ids[s->songIndex], *s->lyrics, neteaseCancelled) != netease::Result::Ok)
                                    s->lyrics->clear();
                            }
                            s->paused = false;
                            showState(*this, current_, *s, 3, "正在连接音乐…", "loading");
                        }
                    } else if (*s->songUrl && s->paused) {
                        s->paused = false;
                        showState(*this, current_, *s, 3, "正在连接音乐…", "loading");
                    } else if (*s->songUrl) {
                        showState(*this, current_, *s, 3, "正在连接音乐…", "loading");
                    }
                } else {
                    int idx = -1;
                    if (s->shuffle) {
                        if (!strcmp(op, "next")) idx = shufflePick();
                        else if (s->histLen >= 2) { --s->histLen; idx = s->hist[s->histLen - 1]; }
                        else idx = shufflePick();
                    } else {
                        const int delta = !strcmp(op, "next") ? 1 : -1;
                        idx = s->songIndex + delta;
                        if (idx < 0 || idx >= s->trackCount) idx = -1;
                    }
                    if (idx >= 0 && idx != s->songIndex) startTrack(idx);
                }
            }
            if (s->publishSeq == seqBefore && !cancelled()) {
                // Every action must get a reply: LiveServices sends the next queued key only after one arrives.
                const char* state = s->state[0] ? s->state : "请稍候";
                const char* phase = s->phase[0] ? s->phase : "ready";
                showState(*this, current_, *s, s->view, state, phase, s->note[0] ? s->note : nullptr);
            }
        }
        // QR polling while unauthenticated.
        if (!loggedIn() && nowUs() >= s->pollAt) pollQr();
        // Start playback when a URL was prepared, the player is not paused, and no stream is open.
        if (loggedIn() && s->songIndex >= 0 && *s->songUrl && !client && !s->paused && !cancelled()) {
            const uint32_t offset = s->posBytes;
            // Resume after a pause with a Range request; skipping to a frame boundary is the decoder's job.
            client = openStream(s->songUrl, 5000, offset, false);  // CDN MP3 is plain HTTP; TLS stays on the API task
            if (!client && offset) {
                // The CDN ignored the Range header: play from the beginning instead of failing.
                s->posBytes = 0; s->pos = 0;
                client = openStream(s->songUrl, 5000, 0, false);
            }
            if (!client) {
                s->songUrl[0] = 0;
                showState(*this, current_, *s, 3, "音乐连接失败，确认重试", "error");
            } else {
                // A server that answers 200 to a Range request sends the whole file again.
                if (offset && httpStatus_ == 200) { s->posBytes = 0; s->pos = 0; }
                const int64_t length = esp_http_client_get_content_length(client);
                // 128 kbps MP3: about 16000 bytes per second. On a 206 the length covers only the rest.
                if (length > 0) { s->dur = static_cast<uint32_t>((s->posBytes + length) / 16000); contentEnd = s->posBytes + length; }
                else contentEnd = -1;
                readTotal = 0;
                // Reuse the Radio MP3 pipeline: AudioPipe::start only sets up a decoder for Radio (播客 does the
                // same), and process(4) only decodes when mode_ == Radio. Starting as App::Netease returned
                // true without a decoder, so every read was rejected ("当前音频无法解码").
                if (!audio_.start(App::Radio, current_.generation, true)) {
                    close(); s->songUrl[0] = 0;
                    showState(*this, current_, *s, 3, "播放内存不足", "error");
                } else {
                    // The MP3 decoder allocates its tables (~28 KiB in blocks up to ~8 KiB) on the first frame.
                    // With less than that left, it fails with ESP_AUDIO_ERR_MEM_LACK and the old code went on
                    // "playing" silence; refuse up front with a clear message instead.
                    const unsigned freeNow = heap_caps_get_free_size(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT);
                    const unsigned largeNow = heap_caps_get_largest_free_block(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT);
                    if (freeNow < 36 * 1024 || largeNow < 10 * 1024) {
                        close(); s->paused = true;
                        showState(*this, current_, *s, 3, "内存不足，无法播放", "error");
                    } else {
                        s->playing = true; fresh = s->posBytes == 0; skip = 0;
                        if (s->posBytes == 0) s->pos = 0;
                        shownAt = savedAt = nowUs();
                        useRing = stream.begin(client);
                        if (useRing) {
                            // Fill most of the ring before decoding starts, so a WiFi pause drains the ring
                            // instead of the speaker's 40 ms I2S DMA queue. Give up waiting after 1.5 s and
                            // start with whatever arrived.
                            const size_t want = stream.prefill();
                            if (stream.buffered() < want) showState(*this, current_, *s, 3, "正在缓冲…", "loading");
                            const int64_t until = nowUs() + 1500000;
                            while (!cancelled() && nowUs() < until && stream.buffered() < want &&
                                   !stream.finished.load())
                                vTaskDelay(pdMS_TO_TICKS(10));
                        }
                        showState(*this, current_, *s, 3, "正在播放");
                    }
                }
            }
        }
        // Keep BLE's memory only while it is needed: QR login (polls HTTPS), a pending/playing stream. Lists and
        // a paused player hand it back so the computer link reconnects.
        needMemory(client != nullptr || s->view == 0 || (*s->songUrl && !s->paused && !s->ended));
        if (!client) continue;
        if (contentEnd > 0 && readTotal >= contentEnd) { finishTrack(); continue; }
        int count = 0;
        if (useRing) {
            // Wait briefly for data instead of polling every 4 ms: the receive wakes as soon as bytes arrive and
            // yields the CPU to the reader/WiFi stack while the ring is empty.
            count = static_cast<int>(xStreamBufferReceive(stream.ring, bytes, sizeof(bytes), pdMS_TO_TICKS(8)));
            if (count == 0) {
                if (!stream.finished.load()) continue;
                const int result = stream.result.load();
                if (result == 0) finishTrack();
                else streamFailed(result);
                continue;
            }
        } else {
            count = esp_http_client_read(client, reinterpret_cast<char*>(bytes), sizeof(bytes));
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
            // pos at 0 forever (the time bar and the lyrics never moved).
            s->posBytes += static_cast<uint32_t>(count - static_cast<int>(drop));
            s->pos = s->posBytes / 16000;
            if (count > static_cast<int>(drop)) {
                const uint32_t decBefore = audio_.decoded.load();
                if (!audio_.nativeInput(4, bytes + drop, count - drop)) {
                    close(); s->paused = true;
                    showState(*this, current_, *s, 3, "当前音频无法解码", "error");
                    continue;
                }
                if (audio_.decoderResult.load() == -2 /* ESP_AUDIO_ERR_MEM_LACK */ &&
                    audio_.decoded.load() == decBefore) {
                    // No frame came out because the decoder could not allocate its tables: stop instead of
                    // silently "playing" without sound.
                    close();
                    s->paused = true; s->posBytes = 0; s->pos = 0;
                    showState(*this, current_, *s, 3, "内存不足，无法播放", "error");
                    continue;
                }
            }
            if (nowUs() - shownAt > 1000000) {
                shownAt = nowUs();
                refreshLyrics(*this, *s);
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
    s->~NeSession();  // the arena is handed to the next service; release the parsed lyrics
}
}  // namespace passport
