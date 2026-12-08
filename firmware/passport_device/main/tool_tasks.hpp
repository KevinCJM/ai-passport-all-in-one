#pragma once
#include "suite.hpp"
#include "esp_netif.h"
namespace passport::tools {
// WiFi 工具箱 and 声音 do their slow work (scans, pings, the microphone, the metronome) on a task of their own
// while the page is open. Called from the main loop before LiveServices; true when the page should redraw.
bool wifiTick(Runtime& runtime,esp_netif_t* station,bool connected);
// 移动监控: CSI from the router while the page is open; a new movement wakes the screen.
bool motionTick(Runtime& runtime,esp_netif_t* station,bool connected);
// awake: the page will still be awake a moment from now (board::power(2) closes the codec on its own).
bool soundTick(Runtime& runtime,bool awake);
// 白噪音 and a ringing 闹钟 play on a task of their own, made up as they play (noise_gen.hpp); it keeps playing
// with the screen off. codecFree: no native task holds the speaker.
bool noiseTick(Runtime& runtime,bool codecFree);
// 语音唤醒: listens for 你好小智 while listen is true (the setting is on and the home page is idle); hearing it
// opens 小智语音, which starts listening at once. True when the page changed.
// 摩斯电码: plays what the page asks (page.morse.play) on a task of its own while the page is open and awake;
// codecFree: no native task holds the codec. True when the page should redraw.
bool morseTick(Runtime& runtime,bool awake,bool codecFree);
bool wakeTick(Runtime& runtime,bool listen);
bool wakeListening();
// True from the wake task's start until its memory is freed: NativeServices waits for that before starting.
bool wakeHolding();
// True while any tool task (语音唤醒, 声音, 白噪音/闹钟铃声, 对讲机) still owns the codec or its memory. Their stops wait
// 0.5-1.5 s and then go on: a native task started meanwhile was handed their codec, which they then closed under it.
bool codecHolding();
// 对讲机: the receiver runs while the page is open or 后台接收对讲 is on (connected: WiFi is up); a new call heard on
// another page opens the page. On the page a task plays what comes and sends while 说话 is on. codecFree: no native
// task holds the codec. True when the page should redraw.
bool walkieTick(Runtime& runtime,esp_netif_t* station,bool connected,bool codecFree);
// Diagnostics for /status: "walkie":[receiver on, packets in, frames played, frames sent, errors, audio stack left,
// heap free after the codecs opened, the last error (codec code, -1000-errno for the socket)].
void walkieStatus(char* output,size_t size);
// Diagnostics for /status: "wake":[state,error,heap after create,largest,chunk,frames,detects,detect us,stack,
// heap and largest block just after the last wake word was heard and the task had freed its memory].
void wakeStatus(char* output,size_t size);
}
