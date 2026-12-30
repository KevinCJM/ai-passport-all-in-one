// 喜马拉雅 API for the badge's own 喜马拉雅 app.
//
// Login follows the PC/web client: passport.ximalaya.com hands out a QR (HTTPS), and once the phone
// confirms, its check response sets the "1&_token" cookie. Lists and playback then use plain HTTP
// (www.ximalaya.com / mobile.ximalaya.com), so playback needs no TLS beside the MP3 decoder.
// Playback follows the PC client's v3 track page: the token cookie authorises paid tracks, and each
// playUrlList entry's url is AES-128-ECB (PKCS#7) + base64url ciphertext of the CDN link.
#pragma once

#include <cstddef>
#include <cstdint>

namespace passport {
namespace ximalaya {

enum class Result : uint8_t { Ok, Cancelled, Network, Http, Api, Parse, NoMemory };
const char *result_text(Result result);
// One-line reason of the last failed call (ASCII, for the device page and logs).
const char *last_detail();

using Cancelled = bool (*)();

struct Album {
    uint32_t id;
    uint32_t tracks;
    char name[72];
    char anchor[36];
};

struct Track {
    uint64_t id;
    uint32_t duration;  // seconds
    char title[72];
};

// QR login (HTTPS): qr_gen fills qr_id; QR text is built by the caller.
Result qr_gen(char *qr_id, size_t capacity, Cancelled cancelled);
// *code: ret from passport (0 ok, 32000 waiting, 32001 expired, ...); cookie receives "1&_token=..."
// once the phone confirmed the login (then *code is 0).
Result qr_poll(const char *qr_id, int *code, char *cookie, size_t capacity, Cancelled cancelled);

// Current account: ret 200 ok, 401 when the cookie expired.
Result account(const char *cookie, uint64_t *uid, char *nick, size_t capacity, Cancelled cancelled);
// 「我的订阅」albums, one page of up to 40.
Result subscriptions(const char *cookie, unsigned page, unsigned page_size, Album *out, size_t max, size_t *count,
                     Cancelled cancelled);
// Public album track list (plain HTTP): page is 1-based, page_size tracks per page.
Result album_tracks(uint32_t album, unsigned page, unsigned page_size, Track *out, size_t max, size_t *count,
                    uint32_t *total, Cancelled cancelled);
// Authorised MP3_64 CDN link for a track (paid tracks need the login cookie); also its title, anchor
// (artist) and duration.
Result track_url(const char *cookie, uint64_t track, char *url, size_t capacity, char *title, size_t title_size,
                 char *artist, size_t artist_size, uint32_t *duration, Cancelled cancelled);

}  // namespace ximalaya
}  // namespace passport
