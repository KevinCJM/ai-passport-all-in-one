#pragma once
#include "apps.hpp"
#include "esp_heap_caps.h"
#include <cstddef>

namespace passport {
constexpr size_t kPagePool=25*1024,kChatPool=12*1024;
constexpr size_t uiPoolCapacity(App app){return app==App::Chat?kChatPool:kPagePool;}

// LVGL's pool. Every page shares one block that is allocated once and never freed, so BLE and the network
// cannot fragment it. Chat draws from a small block of its own and meanwhile lends the page block to the
// audio codecs: the Opus encoder needs 24KiB in one piece, which the shared heap no longer has beside the
// chat task's 32KiB stack once TLS is up.
class UiPoolBuffer {
    void* page_{};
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
        if(size!=kPagePool)return false;
        reset();
        return page_||(page_=allocate(size));
    }
    void* data(size_t size)const{return size==kChatPool?(chat_?chat_:page_):size==kPagePool?page_:nullptr;}
    bool lendable()const{return chat_;}  // the page block is free to lend: the chat draws from its own
};
}
