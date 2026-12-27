#pragma once
#include "apps.hpp"
#include "esp_heap_caps.h"
#include <cstddef>

namespace passport {
constexpr size_t kPagePool=25*1024,kChatPool=14*1024,kCompactPagePool=20*1024;
// Pages whose voice input runs the native cloud task: they draw in the small chat pool and lend the page block to
// the audio codecs, because the Opus encoder needs 24 KiB in one piece (the shared heap cannot give that beside
// the task's stack once TLS is up). 汇率 and 所在城市 keep the page block (their pages need it) and open the
// encoder before the connection instead (NativeServices::chat). Measured LVGL use of the pages below is at most
// 10.7 KiB, so the 14 KiB chat pool keeps over 3 KiB spare.
constexpr bool codecPage(App app){return app==App::Chat||app==App::Memo||app==App::Translate||app==App::Voice||speaksOnce(app)||app==App::Stock||app==App::Train;}
// 网易云/喜马拉雅: LVGL peaked at 16 KiB on these pages, so 20 KiB keeps 4 KiB spare and leaves 5 KiB more of the
// shared heap for the MP3 decoder and WiFi buffers while music streams (a full 25 KiB pool starved them).
constexpr size_t uiPoolCapacity(App app){return codecPage(app)?kChatPool:(app==App::Netease||app==App::Ximalaya)?kCompactPagePool:kPagePool;}

// LVGL's pool. Every page shares one block that is allocated once and never freed, so BLE and the network
// cannot fragment it. Chat draws from a small block of its own and meanwhile lends the page block to the
// audio codecs: the Opus encoder needs 24KiB in one piece, which the shared heap no longer has beside the
// chat task's 32KiB stack once TLS is up.
class UiPoolBuffer {
    void* page_{};
    size_t pageSize_{};
    void* chat_{};
    static void* allocate(size_t size){return heap_caps_malloc(size,MALLOC_CAP_INTERNAL|MALLOC_CAP_8BIT);}
public:
    UiPoolBuffer()=default;
    UiPoolBuffer(const UiPoolBuffer&)=delete;
    UiPoolBuffer& operator=(const UiPoolBuffer&)=delete;
    ~UiPoolBuffer(){reset();if(page_)heap_caps_free(page_);}
    // Releases what can be given back while waiting for other resources; the page block is kept.
    void reset(){if(chat_)heap_caps_free(chat_);chat_=nullptr;}
    // Without 12 KiB to spare the chat draws from the page block instead, which is then not lent (the codecs take
    // the shared heap and may report 音频内存不足): a failed chat block used to leave the page waiting with no screen.
    bool prepare(size_t size){
        if(size==kChatPool){if(!chat_)chat_=allocate(size);return chat_||page_;}
        if(size!=kPagePool&&size!=kCompactPagePool)return false;
        reset();
        if(page_&&pageSize_!=size){
            // Swap to the block this page needs. Allocate first so a failed grow keeps the old block usable;
            // if that fails, free the old one and retry once.
            void* fresh=allocate(size);
            if(!fresh){heap_caps_free(page_);page_=nullptr;pageSize_=0;fresh=allocate(size);}
            if(!fresh)return false;
            heap_caps_free(page_);page_=fresh;pageSize_=size;
        }
        if(!page_){page_=allocate(size);if(page_)pageSize_=size;}
        return page_!=nullptr;
    }
    void* data(size_t size)const{return size==kChatPool?(chat_?chat_:page_):page_;}
    size_t pageBytes()const{return pageSize_;}
    bool lendable()const{return chat_;}  // the page block is free to lend: the chat draws from its own
};
}
