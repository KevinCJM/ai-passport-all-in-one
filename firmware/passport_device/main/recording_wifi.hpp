#pragma once
#include <atomic>
#include <cstddef>
#include <cstdint>

namespace passport {
// Optional WiFi transport for the 录音机 page. The badge listens on TCP 8268 only while the page is open and
// the WiFi station has an IPv4 address; the PC finds the badge through the existing UDP 8267 discovery.
// Every frame is the exact same 176-byte HID-style audio report BleDictation builds, prefixed with a 2-byte
// length, so the computer's WAV writer needs no separate decoder or protocol.
class RecordingWifi {
    std::atomic<bool> active_{false}, network_{false}, started_{false};
    std::atomic<int> listen_{-1}, client_{-1};
public:
    void start();
    void tick();
    void network(bool up);
    void setState(bool on) { active_.store(on, std::memory_order_release); }
    bool connected() const { return client_.load(std::memory_order_acquire) >= 0; }
    bool send(const uint8_t* frame, size_t size);
};
extern RecordingWifi& recordingWifi;
}
