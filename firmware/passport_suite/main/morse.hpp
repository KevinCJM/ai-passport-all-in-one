#pragma once
#include <algorithm>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <iterator>
// 摩斯电码: the ITU code, and a trainer in five tabs (docs/morse.md):
//   0 听码  a character plays, pick it from up to four (or 重听);
//   1 发报  key a character with Up (·) and Down (—); a pause or Confirm checks it;
//   2 码表  every character, Confirm plays it;
//   3 翻译  a phrase said to the page (or a preset) as code, Confirm plays or stops it;
//   4 设置  speed (WPM), tone, level.
// 听码 and 发报 ask from the first `level` characters of the Koch order (LCWO's); 18 right of the last 20 in 听码
// unlocks the next one. Pure: times are milliseconds and random numbers come from the caller (scripts/test_morse.cpp).
namespace passport::morse {
struct Sign { char c; const char* code; };
inline constexpr Sign kSigns[]{
    {'A',".-"},{'B',"-..."},{'C',"-.-."},{'D',"-.."},{'E',"."},{'F',"..-."},{'G',"--."},{'H',"...."},{'I',".."},{'J',".---"},
    {'K',"-.-"},{'L',".-.."},{'M',"--"},{'N',"-."},{'O',"---"},{'P',".--."},{'Q',"--.-"},{'R',".-."},{'S',"..."},{'T',"-"},
    {'U',"..-"},{'V',"...-"},{'W',".--"},{'X',"-..-"},{'Y',"-.--"},{'Z',"--.."},
    {'0',"-----"},{'1',".----"},{'2',"..---"},{'3',"...--"},{'4',"....-"},{'5',"....."},{'6',"-...."},{'7',"--..."},{'8',"---.."},{'9',"----."},
    {'.',".-.-.-"},{',',"--..--"},{'?',"..--.."},{'/',"-..-."},{'=',"-...-"},{'+',".-.-."},{'-',"-....-"},{'@',".--.-."},{'!',"-.-.--"},
    {'\'',".----."},{'(',"-.--."},{')',"-.--.-"},{':',"---..."},{'"',".-..-."}};
inline constexpr char kKoch[]="KMURESNAPTLWI.JZ=FOY,VG5/Q92H38B?47C1D60X";
inline constexpr unsigned kLevels = sizeof(kKoch) - 1, kFirstLevel = 2;
inline constexpr uint8_t kMinWpm = 5, kMaxWpm = 30, kWpm = 15;
inline constexpr uint16_t kTones[]{500, 600, 700, 800};
inline constexpr uint8_t kTone = 1;
inline constexpr const char* kTabs[]{"听码", "发报", "码表", "翻译", "设置"};
inline constexpr unsigned kTabCount = std::size(kTabs);
inline constexpr const char* kPresets[]{"SOS", "CQ CQ", "HELLO", "I LOVE YOU", "73", "THANK YOU"};
inline constexpr unsigned kWindow = 20, kPass = 18;  // 听码: the last 20 answers, 18 of them right, unlock a level
inline constexpr unsigned kText = 33, kPlay = 240;

constexpr char upper(char c) { return c >= 'a' && c <= 'z' ? char(c - 'a' + 'A') : c; }
constexpr const char* code(char c) { c = upper(c); for (const auto& s : kSigns) if (s.c == c) return s.code; return nullptr; }
inline char decode(const char* pattern) { for (const auto& s : kSigns) if (!strcmp(s.code, pattern)) return s.c; return 0; }
constexpr unsigned unitMs(unsigned wpm) { return 1200 / std::clamp<unsigned>(wpm, kMinWpm, kMaxWpm); }  // PARIS: 50 units a word
// How long a pattern plays: · 1 unit, — 3, between them 1, ' ' (between letters) 3, '/' (between words) 7.
constexpr uint32_t duration(const char* pattern, unsigned wpm) {
    uint32_t units = 0; bool sign = false;
    for (const char* p = pattern; *p; ++p) {
        if (*p == '.' || *p == '-') { units += (sign ? 1 : 0) + (*p == '.' ? 1 : 3); sign = true; }
        else { units += *p == '/' ? 7 : 3; sign = false; }
    }
    return units * unitMs(wpm);
}
static_assert(duration("-.-", 12) == 900 && duration(". .", 20) == 300 && duration("./.", 12) == 900);
// The characters of text that have a code, upper case, words one space apart (at most size-1); how many were kept.
inline unsigned clean(const char* text, char* out, size_t size) {
    size_t n = 0; unsigned kept = 0; bool space = false;
    for (const char* p = text; *p && n + 1 < size; ++p) {
        const char c = upper(*p);
        if (c == ' ' || (static_cast<unsigned char>(c) >= 0x80 && n)) { space = n > 0; continue; }  // other scripts split words
        if (!code(c)) continue;
        if (space && n + 2 < size) out[n++] = ' ';
        space = false; out[n++] = c; ++kept;
    }
    out[n] = 0; return kept;
}
// text as one pattern: a letter's signs, ' ' between letters, '/' between words; false when it does not fit.
inline bool encode(const char* text, char* out, size_t size) {
    size_t n = 0; out[0] = 0;
    for (const char* p = text; *p; ++p) {
        const char* c = code(*p);
        if (*p == ' ') { if (n && out[n - 1] == ' ') out[n - 1] = '/'; continue; }
        if (!c) continue;
        const size_t length = strlen(c);
        if (n + length + 2 > size) return false;
        memcpy(out + n, c, length); n += length; out[n++] = ' '; out[n] = 0;
    }
    if (n) out[--n] = 0;  // no gap after the last letter
    return true;
}

enum class Press : uint8_t { Up, Down, Confirm };
// The page's state; Runtime keeps it in Model::page (cleared on entry, the settings loaded again from NVS).
struct View {
    uint8_t tab, wpm, tone, level;    // tone: an index into kTones; level: how many Koch characters are asked
    // 听码 / 发报: target asked; options to pick from (pick == count is 重听); keyed: 发报's signs so far.
    char target, options[4]; uint8_t count, pick; char keyed[8];
    uint8_t phase; bool hint, fresh;  // phase 0 asking, 1 right, 2 wrong; hint: 发报 shows the code; fresh: target was just unlocked
    char sent;                        // 发报: what a wrong attempt decoded to (0: no character)
    uint32_t phaseAt, keyAt;          // when the phase started, when 发报 was last keyed
    uint32_t history; uint8_t answered; uint16_t right, total;  // 听码 since the level began (bit 0 the latest); this visit
    uint8_t chart, preset, setting;   // 码表's character; 翻译's text (0 the heard one, else kPresets[preset-1]); 设置's row
    char heard[kText], text[kText];   // 翻译: what was said; what is on show
    // For the speaker (tool_tasks.cpp): play replaces what is playing whenever playSeq changes; it ends at playUntil.
    char play[kPlay]; uint16_t playSeq; uint32_t playAt, playUntil;
    uint16_t version;                 // Runtime bumps it when time changed the page (main redraws)
    bool playing(uint32_t now) const { return play[0] && now < playUntil; }
    unsigned recent() const { unsigned n = 0; for (unsigned i = 0; i < std::min<unsigned>(answered, kWindow); ++i) n += history >> i & 1; return n; }
};
inline void sound(View& v, const char* pattern, uint32_t now) {
    snprintf(v.play, sizeof(v.play), "%s", pattern); ++v.playSeq; v.playAt = now; v.playUntil = now + duration(v.play, v.wpm);
}
inline void quiet(View& v, uint32_t now) { v.play[0] = 0; ++v.playSeq; v.playUntil = now; }
inline void showText(View& v, uint32_t now) {
    snprintf(v.text, sizeof(v.text), "%s", v.preset ? kPresets[(v.preset - 1) % std::size(kPresets)] : v.heard);
    quiet(v, now);
}
// A new question on 听码 or 发报 (again: the same character, after a wrong 发报).
inline void ask(View& v, uint32_t now, uint32_t random, bool again = false) {
    const unsigned pool = std::clamp<unsigned>(v.level, kFirstLevel, kLevels);
    if (v.fresh) v.target = kKoch[pool - 1];
    else if (!again) {  // not the same character twice running
        char next = v.target;
        for (unsigned tries = 0; next == v.target && tries < 8; ++tries) { random = random * 1103515245u + 12345u; next = kKoch[(random >> 8) % pool]; }
        v.target = next;
    }
    v.phase = 0; v.keyed[0] = 0; v.sent = 0; v.hint = v.fresh || (again && v.tab == 1); v.phaseAt = now;
    if (v.tab == 1) { if (v.fresh) sound(v, code(v.target), now); v.fresh = false; return; }
    // Up to four choices, the target among them, in random places.
    v.count = static_cast<uint8_t>(std::min(pool, 4u)); v.options[0] = v.target;
    for (unsigned n = 1; n < v.count;) {
        random = random * 1103515245u + 12345u; const char c = kKoch[(random >> 8) % pool];
        if (!std::count(v.options, v.options + n, c)) v.options[n++] = c;
    }
    random = random * 1103515245u + 12345u; std::swap(v.options[0], v.options[(random >> 8) % v.count]);
    v.pick = 0; v.fresh = false; sound(v, code(v.target), now);
}
inline void enter(View& v, uint8_t tab, uint32_t now, uint32_t random) {
    v.tab = static_cast<uint8_t>(tab % kTabCount); v.target = 0; quiet(v, now);
    if (v.tab <= 1) ask(v, now, random);
    if (v.tab == 3) { if (!v.preset && !v.heard[0]) v.preset = 1; showText(v, now); }
}
inline void judge(View& v, bool right, uint32_t now) {
    v.phase = right ? 1 : 2; v.phaseAt = now; ++v.total; v.right += right;
    if (!right) sound(v, code(v.target), now);
}
// 听码: an answer counts toward the level; true when it unlocked the next character.
inline bool record(View& v, bool right) {
    v.history = v.history << 1 | right; if (v.answered < 255) ++v.answered;
    if (v.answered < kWindow || v.recent() < kPass || v.level >= kLevels) return false;
    ++v.level; v.history = 0; v.answered = 0; v.fresh = true; return true;
}
// A key on the page. Returns 1 when it changed, 2 when the settings (wpm, tone, level) changed too.
inline int key(View& v, Press press, uint32_t now, uint32_t random) {
    const bool up = press == Press::Up, confirm = press == Press::Confirm;
    if (v.tab <= 1 && v.phase) { ask(v, now, random, v.tab == 1 && v.phase == 2); return 1; }  // any key goes on
    if (v.tab == 0) {
        if (!confirm) { v.pick = static_cast<uint8_t>((v.pick + (up ? v.count : 1)) % (v.count + 1)); return 1; }
        if (v.pick >= v.count) { sound(v, code(v.target), now); return 1; }
        const bool right = v.options[v.pick] == v.target;
        judge(v, right, now);
        return record(v, right) ? 2 : 1;
    }
    if (v.tab == 1) {
        if (confirm && !v.keyed[0]) { v.hint = true; sound(v, code(v.target), now); return 1; }
        if (confirm) { const char c = decode(v.keyed); v.sent = c; judge(v, c == v.target, now); return 1; }
        const size_t n = strlen(v.keyed);
        if (n + 1 < sizeof(v.keyed)) { v.keyed[n] = up ? '.' : '-'; v.keyed[n + 1] = 0; }
        v.keyAt = now; sound(v, up ? "." : "-", now); return 1;
    }
    if (v.tab == 2) {
        constexpr unsigned n = std::size(kSigns);
        if (!confirm) v.chart = static_cast<uint8_t>((v.chart + (up ? n - 1 : 1)) % n);
        else sound(v, kSigns[v.chart % n].code, now);
        return 1;
    }
    if (v.tab == 3) {
        constexpr unsigned n = std::size(kPresets) + 1;
        if (!confirm) { do v.preset = static_cast<uint8_t>((v.preset + (up ? n - 1 : 1)) % n); while (!v.preset && !v.heard[0]); showText(v, now); return 1; }
        if (v.playing(now)) { quiet(v, now); return 1; }
        char pattern[kPlay]; if (encode(v.text, pattern, sizeof(pattern))) sound(v, pattern, now);
        return 1;
    }
    // 设置: Confirm picks the row, Up/Down change it; each change plays a K at the new setting.
    if (confirm) { v.setting = static_cast<uint8_t>((v.setting + 1) % 3); return 1; }
    const int step = up ? 1 : -1;
    if (v.setting == 0) v.wpm = static_cast<uint8_t>(std::clamp<int>(v.wpm + step, kMinWpm, kMaxWpm));
    if (v.setting == 1) v.tone = static_cast<uint8_t>((v.tone + (up ? 1 : std::size(kTones) - 1)) % std::size(kTones));
    if (v.setting == 2) { v.level = static_cast<uint8_t>(std::clamp<int>(v.level + step, kFirstLevel, kLevels)); v.history = 0; v.answered = 0; }
    sound(v, v.setting == 2 ? code(kKoch[v.level - 1]) : "-.-", now);
    return 2;
}
// Time passing: 发报 checks a character a pause after its last sign; a result moves on by itself. True when it changed.
inline bool tick(View& v, uint32_t now, uint32_t random) {
    if (v.tab == 1 && !v.phase && v.keyed[0]) {
        const uint32_t pause = std::max<uint32_t>(5 * unitMs(v.wpm), 1000);
        if (now >= std::max(v.keyAt, v.playUntil) + pause) { const char c = decode(v.keyed); v.sent = c; judge(v, c == v.target, now); return true; }
    }
    if (v.tab <= 1 && v.phase && now >= std::max(v.phaseAt + (v.phase == 1 ? 900u : 1800u), v.playUntil + 400)) {
        ask(v, now, random, v.tab == 1 && v.phase == 2); return true;
    }
    return false;
}
// Long Up/Down: the tab before or after.
inline void tab(View& v, bool up, uint32_t now, uint32_t random) { enter(v, v.tab + (up ? kTabCount - 1 : 1), now, random); }
// 翻译: a phrase said (语音指令, 小智's add_item); false when nothing in it has a code.
inline bool say(View& v, const char* heard, uint32_t now) {
    char text[kText];
    if (!clean(heard, text, sizeof(text))) return false;
    strcpy(v.heard, text); v.preset = 0; v.tab = 3; showText(v, now);
    char pattern[kPlay]; if (encode(v.text, pattern, sizeof(pattern))) sound(v, pattern, now);
    return true;
}
// Which letter of text plays at now (for the highlight), or -1.
inline int playingLetter(const View& v, uint32_t now) {
    if (v.tab != 3 || !v.playing(now)) return -1;
    const unsigned unit = unitMs(v.wpm); uint32_t at = v.playAt; int letter = 0; bool sign = false;
    for (const char* p = v.play; *p; ++p) {
        if (*p == '.' || *p == '-') { at += ((sign ? 1 : 0) + (*p == '.' ? 1 : 3)) * unit; sign = true; if (now < at) return letter; }
        else { at += (*p == '/' ? 7 : 3) * unit; sign = false; if (now < at) return letter; ++letter; }  // the gap keeps the last one lit
    }
    return -1;
}
}  // namespace passport::morse
