#pragma once
#include "stock_catalog.hpp"
#include "../../passport_suite/main/apps.hpp"
#include "../../passport_suite/main/weather.hpp"

namespace passport {
// 百度热搜's board (top.baidu.com/api/board?platform=pc&tab=realtime) as it arrives: 50 items of about 900 bytes,
// fields in alphabetical order (desc, hotScore, hotTag ... word), then "topContent" with the pinned one. The first
// kHotRows are kept, the pinned one first (tag kHotPinned).
struct HotItem { char title[72]; char desc[kHotDesc]; uint32_t score; uint8_t tag; };
class HotBoardScan {
public:
    explicit HotBoardScan(HotItem* items) : items_(items) { start(); }
    // Starts over (a retried download).
    void start() {
        count_ = 0; pinned_ = false; next_ = {};
        desc_.reset(this); for (auto* s : {&score_, &tag_, &word_, &top_}) s->reset(this);
    }
    // A byte at a time to every field, so each value lands on its own item.
    void feed(const char* data, size_t size) { for (size_t i = 0; i < size; ++i) { desc_.feed(data + i, 1); for (auto* s : {&score_, &tag_, &word_, &top_}) s->feed(data + i, 1); } }
    unsigned count() const { return count_; }
private:
    HotItem* items_; unsigned count_{}; bool pinned_{}; HotItem next_{};
    static HotBoardScan& self(void* context) { return *static_cast<HotBoardScan*>(context); }
    // A summary too long for the item ends in "…".
    FieldScanOf<kHotDesc + 1> desc_{"\"desc\":\"", [](void* c, const char* s) {
        auto& d = self(c).next_.desc; const size_t n = strlen(s); const bool cut = n >= sizeof(d);
        fitText(d, cut ? sizeof(d) - 3 : sizeof(d), s, n); if (cut) strcat(d, "…"); }, nullptr};
    FieldScan score_{"\"hotScore\":\"", [](void* c, const char* s) { self(c).next_.score = strtoul(s, nullptr, 10); }, nullptr};
    FieldScan tag_{"\"hotTag\":\"", [](void* c, const char* s) { self(c).next_.tag = uint8_t(atoi(s)); }, nullptr};
    FieldScan word_{"\"word\":\"", [](void* c, const char* s) { self(c).add(s); }, nullptr};
    FieldScan top_{"\"topContent\":", [](void* c, const char*) { self(c).pinned_ = true; }, nullptr};
    void add(const char* title) {
        auto item = next_; next_ = {};
        if (!pinned_ && count_ == kHotRows) return;
        fitText(item.title, sizeof(item.title), title, strlen(title));
        if (pinned_) {
            // First; the last one drops out of a full board.
            item.tag = kHotPinned; const unsigned kept = std::min(count_, kHotRows - 1);
            std::move_backward(items_, items_ + kept, items_ + kept + 1); items_[0] = item; count_ = kept + 1;
        } else items_[count_++] = item;
    }
};
}
