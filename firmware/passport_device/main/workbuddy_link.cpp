// WorkBuddy 伴生控制台 link: the badge is the TCP server on 8266 (line-delimited JSON) and answers the PC's UDP
// discovery on 8267. It mirrors the PC's tasks, credit, approvals and questions into WbView and handles the PC's
// commands (approve/deny/skip/answer/ask masks). Voice recording is intentionally not implemented on this badge.
// Protocol matched to the public wb_app.py (release AIWK-WiFi-20261221, https://gitee.com/thomasjade/ai-passport-workbuddy).
#include "workbuddy_link.hpp"
#include "recording_wifi.hpp"
#include "suite.hpp"
#include "board.hpp"
#include "cJSON.h"
#include "esp_netif.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/queue.h"
#include "freertos/semphr.h"
#include "lwip/sockets.h"
#include <algorithm>
#include <atomic>
#include <cerrno>
#include <cmath>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <fcntl.h>

namespace passport {
namespace {
constexpr uint16_t kTcpPort = 8266, kUdpPort = 8267;
constexpr unsigned kTaskStack = 6144;
constexpr unsigned kQueueDepth = 8;
constexpr size_t kMaxLine = 2048;
constexpr int64_t kApprovalTimeoutMs = 90000;
constexpr int64_t kAskTimeoutMs = 90000;

template<size_t N> void copyText(char (&dst)[N], const char* src) {
    if (!src) src = "";
    size_t n = std::min(strlen(src), N - 1);
    while (n && (static_cast<unsigned char>(src[n]) & 0xc0) == 0x80) --n;
    memcpy(dst, src, n);
    dst[n] = 0;
}

const cJSON* field(const cJSON* object, const char* name) { return cJSON_GetObjectItemCaseSensitive(object, name); }
const char* jstr(const cJSON* object, const char* name) {
    const auto* item = field(object, name);
    return cJSON_IsString(item) && item->valuestring ? item->valuestring : "";
}
double jnum(const cJSON* object, const char* name, double fallback) {
    const auto* item = field(object, name);
    return cJSON_IsNumber(item) && std::isfinite(item->valuedouble) ? item->valuedouble : fallback;
}
bool jtrue(const cJSON* object, const char* name) {
    const auto* item = field(object, name);
    if (cJSON_IsBool(item)) return cJSON_IsTrue(item);
    if (cJSON_IsNumber(item)) return item->valuedouble != 0 && std::isfinite(item->valuedouble);
    return cJSON_IsString(item) && item->valuestring && *item->valuestring && strcmp(item->valuestring, "0");
}

int64_t nowMs() { return esp_timer_get_time() / 1000; }

struct Command { char op[24]; };

struct LinkState {
    // Shared with the UI task (mutex) and other tasks (atomics).
    WbView view{};
    StaticSemaphore_t viewMutexStorage{};
    SemaphoreHandle_t viewMutex{};
    std::atomic<uint32_t> revision{1};
    std::atomic<uint8_t> attention{0};
    std::atomic<bool> listening{false};
    std::atomic<bool> networkUp{false};
    std::atomic<bool> started{false};
    QueueHandle_t commands{};
    // Sockets and protocol state, owned by the link task.
    int tcp{-1}, udp{-1}, client{-1};
    bool online{};
    int64_t nextTcpTry{}, nextUdpTry{};
    char rx[kMaxLine + 1]{};
    size_t rxLen{};
    // WorkBuddy state.
    bool statusSeen{}, hadRunning{};
    char runningName[64]{}, runningModel[24]{};
    int32_t approvalId{}, askId{};
    int64_t approvalAt{}, askAt{};
    int32_t lastApprovalElapsed{-1}, lastAskElapsed{-1};
    int64_t lastBatteryCheck{}, lastBatterySent{};
    uint32_t beepVol{100};
    bool pageActive{};
    // Scratch buffer (kept off the task's stack).
    char chunk[512]{};
};

LinkState& link() { static LinkState state; return state; }

void lockView() {
    auto& s = link();
    if (s.viewMutex) xSemaphoreTake(s.viewMutex, portMAX_DELAY);
}
void unlockView() {
    auto& s = link();
    s.revision.fetch_add(1, std::memory_order_release);
    if (s.viewMutex) xSemaphoreGive(s.viewMutex);
}
template<class F> void editView(F edit) {
    lockView();
    edit(link().view);
    unlockView();
}
void raiseAttention(uint8_t value) {
    auto& s = link();
    uint8_t current = s.attention.load(std::memory_order_relaxed);
    if (value == 1) s.attention.store(1, std::memory_order_release);  // approval/question outranks a running task
    else if (current == 0) {
        if (!s.attention.compare_exchange_strong(current, value, std::memory_order_release)) {
            if (value == 1) s.attention.store(1, std::memory_order_release);
        }
    }
}

enum class SendResult { Ok, Timeout, Closed };

SendResult sendBytes(int fd, const char* data, size_t len, int timeoutMs) {
    if (fd < 0) return SendResult::Closed;
    size_t offset = 0;
    const int64_t deadline = nowMs() + timeoutMs;
    while (offset < len) {
        const int n = send(fd, data + offset, len - offset, 0);
        if (n > 0) {
            offset += static_cast<size_t>(n);
            continue;
        }
        if (n < 0 && errno == EINTR) continue;
        if (n < 0 && (errno == EAGAIN || errno == EWOULDBLOCK
#ifdef ENOBUFS
                      || errno == ENOBUFS
#endif
        )) {
            const int64_t left = deadline - nowMs();
            if (left <= 0) return SendResult::Timeout;
            fd_set writable;
            FD_ZERO(&writable);
            FD_SET(fd, &writable);
            timeval tv{};
            const int wait = static_cast<int>(std::min<int64_t>(left, 20));
            tv.tv_sec = wait / 1000;
            tv.tv_usec = (wait % 1000) * 1000;
            const int ready = select(fd + 1, nullptr, &writable, nullptr, &tv);
            if (ready < 0 && errno != EINTR) return SendResult::Closed;
            continue;
        }
        return SendResult::Closed;
    }
    return SendResult::Ok;
}

void dropClient(const char* note);

bool setNonBlocking(int fd) {
    const int flags = fcntl(fd, F_GETFL, 0);
    return flags >= 0 && fcntl(fd, F_SETFL, flags | O_NONBLOCK) == 0;
}


void sendAck(const char* text) {
    auto& s = link();
    if (s.client < 0 || !s.online) return;
    char buf[64];
    const int n = snprintf(buf, sizeof(buf), "%s\n", text);
    if (n <= 0 || n >= static_cast<int>(sizeof(buf))) return;
    const auto result = sendBytes(s.client, buf, static_cast<size_t>(n), 250);
    if (result == SendResult::Closed) dropClient(nullptr);
}

// Sends a control frame the PC is waiting for; a stalled link is reset so the PC reconnects and resyncs.
bool sendCritical(const char* data, size_t len) {
    auto& s = link();
    if (s.client < 0 || !s.online) return false;
    const auto result = sendBytes(s.client, data, len, 600);
    if (result == SendResult::Closed) { dropClient(nullptr); return false; }
    return result == SendResult::Ok;
}

void dropClient(const char* note) {
    auto& s = link();
    const int fd = s.client;
    s.client = -1;
    s.online = false;
    if (fd >= 0) close(fd);
    s.rxLen = 0;
    s.statusSeen = false;
    s.hadRunning = false;
    s.runningName[0] = s.runningModel[0] = 0;
    s.approvalId = s.askId = 0;
    s.lastApprovalElapsed = s.lastAskElapsed = -1;
    s.pageActive = false;
    editView([&](WbView& v) {
        v.online = false;
        v.failed = note && *note;
        copyText(v.note, note ? note : "");
        v.view = 2;
        v.count = 0;
        v.approvalId = 0;
        v.askId = 0;
        v.elapsed = 0;
    });
}

void openTcp() {
    auto& s = link();
    const int fd = socket(AF_INET, SOCK_STREAM, 0);
    if (fd < 0) return;
    int yes = 1;
    setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &yes, sizeof(yes));
    if (!setNonBlocking(fd)) { close(fd); return; }
    sockaddr_in address{};
    address.sin_family = AF_INET;
    address.sin_port = htons(kTcpPort);
    address.sin_addr.s_addr = htonl(INADDR_ANY);
    if (bind(fd, reinterpret_cast<sockaddr*>(&address), sizeof(address)) != 0 || listen(fd, 1) != 0) {
        close(fd);
        return;
    }
    s.tcp = fd;
    s.listening.store(true, std::memory_order_release);
}

void openUdp() {
    auto& s = link();
    const int fd = socket(AF_INET, SOCK_DGRAM, 0);
    if (fd < 0) return;
    int yes = 1;
    setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &yes, sizeof(yes));
    if (!setNonBlocking(fd)) { close(fd); return; }
    sockaddr_in address{};
    address.sin_family = AF_INET;
    address.sin_port = htons(kUdpPort);
    address.sin_addr.s_addr = htonl(INADDR_ANY);
    if (bind(fd, reinterpret_cast<sockaddr*>(&address), sizeof(address)) != 0) {
        close(fd);
        return;
    }
    s.udp = fd;
}

void acceptClient() {
    auto& s = link();
    if (s.tcp < 0) return;
    for (;;) {
        sockaddr_in from{};
        socklen_t length = sizeof(from);
        const int fd = accept(s.tcp, reinterpret_cast<sockaddr*>(&from), &length);
        if (fd < 0) break;
        if (!setNonBlocking(fd)) { close(fd); continue; }
        int yes = 1;
        setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &yes, sizeof(yes));
        if (s.client >= 0) dropClient(nullptr);  // single client: the newest connection wins
        s.client = fd;
        s.online = true;
        s.rxLen = 0;
        s.statusSeen = false;
        s.hadRunning = false;
        s.runningName[0] = s.runningModel[0] = 0;
        s.lastBatterySent = 0;
        editView([&](WbView& v) {
            v.online = true;
            v.note[0] = 0;
            v.approvalId = v.askId = 0;
            v.elapsed = 0;
        });
    }
}

bool localIpv4(char* out, size_t size) {
    esp_netif_t* netif = esp_netif_get_handle_from_ifkey("WIFI_STA_DEF");
    if (!netif) return false;
    esp_netif_ip_info_t info{};
    if (esp_netif_get_ip_info(netif, &info) != ESP_OK || info.ip.addr == 0) return false;
    const uint32_t a = info.ip.addr;
    snprintf(out, size, "%u.%u.%u.%u", unsigned(a & 0xff), unsigned((a >> 8) & 0xff), unsigned((a >> 16) & 0xff),
             unsigned((a >> 24) & 0xff));
    return true;
}

void serveDiscovery() {
    auto& s = link();
    if (s.udp < 0) return;
    for (;;) {
        char packet[160];
        sockaddr_in from{};
        socklen_t length = sizeof(from);
        const int n = recvfrom(s.udp, packet, sizeof(packet) - 1, 0, reinterpret_cast<sockaddr*>(&from), &length);
        if (n <= 0) break;
        packet[n] = 0;
        if (!strstr(packet, "discover")) continue;
        char ip[20];
        if (!localIpv4(ip, sizeof(ip))) continue;
        char response[160];
        snprintf(response, sizeof(response), "{\"wb\":\"device\",\"ip\":\"%s\",\"port\":%u,\"name\":\"%s\"}", ip,
                 unsigned(kTcpPort), "AI Passport");
        sendto(s.udp, response, strlen(response), 0, reinterpret_cast<sockaddr*>(&from), length);
    }
}

void sendKeyFrame(const char* key, int32_t approvalId) {
    char line[96];
    const int n = snprintf(line, sizeof(line), "{\"type\":\"key\",\"key\":\"%s\",\"approval_id\":%ld}\n", key,
                           static_cast<long>(approvalId));
    if (n > 0 && n < static_cast<int>(sizeof(line))) sendCritical(line, static_cast<size_t>(n));
}

void handleStatusList(const cJSON* root) {
    auto& s = link();
    bool running = false;
    char runName[64]{}, runModel[24]{};
    lockView();
    auto& v = s.view;
    v.count = 0;
    const cJSON* tasks = field(root, "tasks");
    if (cJSON_IsArray(tasks)) {
        const cJSON* item = nullptr;
        cJSON_ArrayForEach(item, tasks) {
            if (v.count >= WbView::kTasks) break;
            auto& task = v.tasks[v.count++];
            task = WbTask{};
            copyText(task.state, jstr(item, "state"));
            copyText(task.name, jstr(item, "name"));
            copyText(task.model, jstr(item, "model"));
            copyText(task.msg, jstr(item, "msg"));
            const double credit = jnum(item, "credit", 0);
            task.credit = static_cast<float>(std::clamp(credit, -1e9, 1e9));
            if (!running && !strcmp(task.state, "RUNNING")) {
                running = true;
                copyText(runName, task.name);
                copyText(runModel, task.model);
            }
        }
    }
    unlockView();
    if (running) {
        const bool changed = !s.hadRunning || strcmp(s.runningName, runName) || strcmp(s.runningModel, runModel);
        if (!s.statusSeen) {
            s.hadRunning = true;
            copyText(s.runningName, runName);
            copyText(s.runningModel, runModel);
        } else if (changed) {
            s.hadRunning = true;
            copyText(s.runningName, runName);
            copyText(s.runningModel, runModel);
            const uint8_t view = s.view.view;
            if (view != 4 && view != 5) {
                editView([](WbView& w) { w.view = 3; w.elapsed = 0; });
                raiseAttention(2);
            }
        }
    } else {
        s.hadRunning = false;
        s.runningName[0] = s.runningModel[0] = 0;
    }
    s.statusSeen = true;
}

void handleApproval(const cJSON* root) {
    auto& s = link();
    const int32_t id = static_cast<int32_t>(std::clamp(jnum(root, "id", 0), -2e9, 2e9));
    char tool[32]{}, hint[256]{};
    copyText(tool, jstr(root, "tool"));
    copyText(hint, jstr(root, "hint"));
    s.approvalId = id;
    s.approvalAt = nowMs();
    s.lastApprovalElapsed = -1;
    editView([&](WbView& v) {
        v.view = 4;
        v.approvalId = id;
        v.elapsed = 0;
        copyText(v.tool, tool);
        copyText(v.hint, hint);
        v.note[0] = 0;
        v.failed = false;
    });
    raiseAttention(1);
}

void handleAsk(const cJSON* root) {
    auto& s = link();
    const int32_t id = static_cast<int32_t>(std::clamp(jnum(root, "id", 0), -2e9, 2e9));
    const bool isNew = s.askId != id || s.askId == 0;
    char tool[32]{}, text[128]{};
    copyText(tool, jstr(root, "tool"));
    copyText(text, jstr(root, "text"));
    char opts[WbView::kOpts][32]{};
    uint8_t optCount = 0;
    const cJSON* list = field(root, "opts");
    if (cJSON_IsArray(list)) {
        const cJSON* item = nullptr;
        cJSON_ArrayForEach(item, list) {
            if (optCount >= WbView::kOpts) break;
            copyText(opts[optCount++], cJSON_IsString(item) ? item->valuestring : "");
        }
    }
    s.askId = id;
    s.askAt = nowMs();
    s.lastAskElapsed = -1;
    const bool approvalShowing = s.approvalId != 0;
    editView([&](WbView& v) {
        v.askId = id;
        v.elapsed = 0;
        copyText(v.tool, tool);
        copyText(v.text, text);
        v.optCount = optCount;
        for (unsigned i = 0; i < WbView::kOpts; ++i) copyText(v.opts[i], opts[i]);
        v.ans = jtrue(root, "ans") ? 1 : 0;
        v.multi = jtrue(root, "multi") ? 1 : 0;
        v.note[0] = 0;
        v.failed = false;
        if (!approvalShowing) v.view = 5;  // keep a pending approval on screen; it outranks a question
    });
    if (!approvalShowing && isNew) raiseAttention(1);
}

void handleAskEnd(const cJSON* root) {
    auto& s = link();
    const int32_t id = static_cast<int32_t>(std::clamp(jnum(root, "id", 0), -2e9, 2e9));
    if (s.askId && (id == s.askId || id <= 0)) {
        s.askId = 0;
        s.lastAskElapsed = -1;
        const bool approval = s.approvalId != 0;
        editView([&](WbView& v) {
            v.askId = 0;
            v.optCount = 0;
            v.elapsed = 0;
            if (v.view == 5) v.view = approval ? 4 : 2;
        });
    }
}

void handleCfg(const cJSON* root) {
    auto& s = link();
    int vol = 100;
    if (cJSON_IsNumber(field(root, "beep_vol"))) {
        const double raw = jnum(root, "beep_vol", 100);
        vol = static_cast<int>(std::clamp(std::trunc(raw), 0.0, 100.0));
    }
    s.beepVol = static_cast<uint32_t>(vol);
    char ack[32];
    snprintf(ack, sizeof(ack), "OK_CFG:%d", vol);
    sendAck(ack);
}

void handleMsg(const cJSON* root) {
    auto& s = link();
    const bool ok = jtrue(root, "ok");
    char text[64]{};
    copyText(text, jstr(root, "text"));
    editView([&](WbView& v) {
        copyText(v.note, text);
        v.failed = !ok;
    });
}

void handleCredit(const cJSON* root) {
    auto clean = [](double x) { return std::min(x >= 0 ? x : 0.0, 1e9); };
    const double remain = clean(jnum(root, "remain", 0)), total = clean(jnum(root, "total", 0));
    // Newer consoles split the balance into plan credits and platform reward credits; old consoles
    // only send remain/total, so fall back to putting the whole balance in the plan part.
    const bool split = cJSON_IsNumber(cJSON_GetObjectItem(root, "base_remain"));
    const double baseRemain = clean(jnum(root, "base_remain", remain));
    const double baseTotal = clean(jnum(root, "base_total", total));
    const double bonusRemain = clean(jnum(root, "bonus_remain", 0));
    const double bonusTotal = clean(jnum(root, "bonus_total", 0));
    const double expireAmount = clean(jnum(root, "expire_amount", 0));
    const int expireDays = static_cast<int>(std::clamp(jnum(root, "expire_days", -1), -1.0, 3650.0));
    char expireTime[sizeof(WbView::expireTime)]{}, expireLabel[sizeof(WbView::expireLabel)]{};
    copyText(expireTime, jstr(root, "expire_time"));
    copyText(expireLabel, jstr(root, "expire_label"));
    editView([&](WbView& v) {
        v.remain = static_cast<float>(remain);
        v.total = static_cast<float>(total);
        v.baseRemain = static_cast<float>(split ? baseRemain : remain);
        v.baseTotal = static_cast<float>(split ? baseTotal : total);
        v.bonusRemain = static_cast<float>(split ? bonusRemain : 0);
        v.bonusTotal = static_cast<float>(split ? bonusTotal : 0);
        v.expireAmount = static_cast<float>(expireAmount);
        v.expireDays = static_cast<int16_t>(expireDays);
        copyText(v.expireTime, expireTime);
        copyText(v.expireLabel, expireLabel);
        v.creditKnown = true;
    });
}

void handleCommand(const char* op) {
    auto& s = link();
    if (!strcmp(op, "enter")) {
        s.pageActive = true;
        editView([](WbView&) {});
        return;
    }
    if (!strcmp(op, "leave")) {
        s.pageActive = false;
        if (!s.approvalId && !s.askId) {
            editView([](WbView& v) {
                if (v.view > 3) v.view = 2;
            });
        }
        return;
    }
    if (!strncmp(op, "page:", 5)) {
        const int page = std::atoi(op + 5);
        if (page >= 0 && page <= 3) {
            editView([&](WbView& v) {
                if (v.view <= 3) v.view = static_cast<uint8_t>(page);
            });
        }
        return;
    }
    if (!strcmp(op, "approve") || !strcmp(op, "deny")) {
        if (s.approvalId && s.view.view == 4) {
            const bool allow = !strcmp(op, "approve");
            const int32_t id = s.approvalId;
            sendKeyFrame(allow ? "ok" : "down", id);
            s.approvalId = 0;
            s.lastApprovalElapsed = -1;
            const bool ask = s.askId != 0;
            if (ask) { s.askAt = nowMs(); s.lastAskElapsed = -1; }
            editView([&](WbView& v) {
                v.approvalId = 0;
                v.elapsed = 0;
                v.view = ask ? 5 : 2;
            });
        }
        return;
    }
    if (!strcmp(op, "skip")) {
        if (s.askId && s.view.view == 5) {
            const int32_t id = s.askId;
            sendKeyFrame("skip", id);
            s.askId = 0;
            s.lastAskElapsed = -1;
            const bool approval = s.approvalId != 0;
            editView([&](WbView& v) {
                v.askId = 0;
                v.optCount = 0;
                v.elapsed = 0;
                v.view = approval ? 4 : 2;
            });
        }
        return;
    }
    if (!strncmp(op, "answer:", 7)) {
        if (s.askId && s.view.view == 5) {
            const int index = std::atoi(op + 7);
            char line[96];
            const int n = snprintf(line, sizeof(line), "{\"type\":\"ask_answer\",\"id\":%ld,\"index\":%d}\n",
                                   static_cast<long>(s.askId), index);
            if (n > 0 && n < static_cast<int>(sizeof(line))) sendCritical(line, static_cast<size_t>(n));
            s.askId = 0;
            s.lastAskElapsed = -1;
            const bool approval = s.approvalId != 0;
            editView([&](WbView& v) {
                v.askId = 0;
                v.optCount = 0;
                v.elapsed = 0;
                v.view = approval ? 4 : 2;
            });
        }
        return;
    }
    if (!strncmp(op, "mask:", 5)) {
        const unsigned mask = static_cast<unsigned>(strtoul(op + 5, nullptr, 10));
        if (s.askId && s.view.view == 5 && s.view.multi && mask) {
            char line[96];
            const int n = snprintf(line, sizeof(line), "{\"type\":\"ask_answer\",\"id\":%ld,\"mask\":%u}\n",
                                   static_cast<long>(s.askId), mask);
            if (n > 0 && n < static_cast<int>(sizeof(line))) sendCritical(line, static_cast<size_t>(n));
            s.askId = 0;
            s.lastAskElapsed = -1;
            const bool approval = s.approvalId != 0;
            editView([&](WbView& v) {
                v.askId = 0;
                v.optCount = 0;
                v.elapsed = 0;
                v.view = approval ? 4 : 2;
            });
        }
        return;
    }
}

void processLine(const char* raw) {
    while (*raw == ' ' || *raw == '\t') ++raw;
    if (!*raw) return;
    auto* root = cJSON_Parse(raw);
    if (!root || !cJSON_IsObject(root)) {
        cJSON_Delete(root);
        sendAck("ERR_JSON");
        return;
    }
    const cJSON* voice = field(root, "voice");
    if (cJSON_IsString(voice)) {
        // Voice recording is removed on this badge: quietly ignore the PC's voice probes ({"voice":"poll"}/{"voice":"rec"}).
        cJSON_Delete(root);
        return;
    }
    const char* type = jstr(root, "type");
    if (!strcmp(type, "status_list")) {
        handleStatusList(root);
        sendAck("OK_STATUS");
    } else if (!strcmp(type, "approval")) {
        handleApproval(root);
        sendAck("OK_APPROVAL");
    } else if (!strcmp(type, "ask")) {
        handleAsk(root);
        sendAck("OK_ASK");
    } else if (!strcmp(type, "ask_end")) {
        handleAskEnd(root);
        sendAck("OK_ASK_END");
    } else if (!strcmp(type, "cfg")) {
        handleCfg(root);
    } else if (!strcmp(type, "msg")) {
        handleMsg(root);
        sendAck("OK_MSG");
    } else if (cJSON_IsString(field(root, "wifi"))) {
        if (!strcmp(jstr(root, "wifi"), "drop")) dropClient(nullptr);
    } else if (cJSON_IsNumber(field(root, "remain")) || cJSON_IsNumber(field(root, "total"))) {
        handleCredit(root);
    } else if (*type) {
        // Unknown frame types are ignored, like the original firmware's forward-compatible parser.
    } else {
        sendAck("ERR_JSON");
    }
    cJSON_Delete(root);
}

void readClient() {
    auto& s = link();
    while (s.client >= 0) {
        const int n = recv(s.client, s.chunk, sizeof(s.chunk), 0);
        if (n > 0) {
            for (int i = 0; i < n; ++i) {
                const char c = s.chunk[i];
                if (c == '\r') continue;
                if (c == '\n') {
                    s.rx[s.rxLen] = 0;
                    const size_t length = s.rxLen;
                    s.rxLen = 0;
                    if (length) {
                        processLine(s.rx);
                        if (s.client < 0) return;
                    }
                } else if (s.rxLen < kMaxLine) {
                    s.rx[s.rxLen++] = c;
                } else {
                    s.rxLen = 0;
                    sendAck("ERR_JSON");
                }
            }
            continue;
        }
        if (n == 0) { dropClient(nullptr); return; }
        if (errno == EAGAIN || errno == EWOULDBLOCK) return;
        if (errno == EINTR) continue;
        dropClient(nullptr);
        return;
    }
}

void tickTimers(int64_t now) {
    auto& s = link();
    if (s.approvalId && s.view.view == 4) {
        const int32_t elapsed = static_cast<int32_t>((now - s.approvalAt) / 1000);
        if (elapsed != s.lastApprovalElapsed) {
            s.lastApprovalElapsed = elapsed;
            editView([&](WbView& v) { v.elapsed = elapsed; });
        }
        if (now - s.approvalAt >= kApprovalTimeoutMs) {
            const int32_t id = s.approvalId;
            s.approvalId = 0;
            s.lastApprovalElapsed = -1;
            sendKeyFrame("ok", id);  // fail-open, like the PC's own approval timeout
            const bool ask = s.askId != 0;
            if (ask) { s.askAt = now; s.lastAskElapsed = -1; }
            editView([&](WbView& v) {
                v.approvalId = 0;
                v.elapsed = 0;
                copyText(v.note, "审批超时 · 自动放行");
                v.failed = false;
                v.view = ask ? 5 : 2;
            });
        }
    }
    if (s.askId && s.view.view == 5) {
        const int32_t elapsed = static_cast<int32_t>((now - s.askAt) / 1000);
        if (elapsed != s.lastAskElapsed) {
            s.lastAskElapsed = elapsed;
            editView([&](WbView& v) { v.elapsed = elapsed; });
        }
        if (now - s.askAt >= kAskTimeoutMs) {
            s.askId = 0;
            s.lastAskElapsed = -1;
            const bool approval = s.approvalId != 0;
            editView([&](WbView& v) {
                v.askId = 0;
                v.optCount = 0;
                v.elapsed = 0;
                copyText(v.note, "提问已超时");
                v.failed = false;
                v.view = approval ? 4 : 2;
            });
        }
    }
    if (now >= s.lastBatteryCheck) {
        s.lastBatteryCheck = now + 1000;
        const auto battery = board::battery();
        if (battery.known && battery.percent != s.view.battery) {
            const uint8_t percent = battery.percent;
            editView([&](WbView& v) { v.battery = percent; });
        }
        if (s.online && battery.known && now >= s.lastBatterySent + 5000) {
            s.lastBatterySent = now;
            char line[64];
            const int n = snprintf(line, sizeof(line), "{\"type\":\"battery\",\"soc\":%u}\n", unsigned(battery.percent));
            if (n > 0 && n < static_cast<int>(sizeof(line))) sendCritical(line, static_cast<size_t>(n));
        }
    }
}

void drainCommands() {
    auto& s = link();
    if (!s.commands) return;
    Command command{};
    while (xQueueReceive(s.commands, &command, 0) == pdTRUE) {
        handleCommand(command.op);
        command = Command{};
    }
}

void linkTask(void*) {
    auto& s = link();
    for (;;) {
        const int64_t now = nowMs();
        const bool network = s.networkUp.load(std::memory_order_acquire);
        if (!network) {
            if (s.client >= 0) dropClient(nullptr);
            if (s.tcp >= 0) { close(s.tcp); s.tcp = -1; }
            if (s.udp >= 0) { close(s.udp); s.udp = -1; }
            s.listening.store(false, std::memory_order_release);
            s.rxLen = 0;
        } else {
            if (s.tcp < 0 && now >= s.nextTcpTry) {
                openTcp();
                if (s.tcp < 0) s.nextTcpTry = now + 1000;
            }
            if (s.udp < 0 && now >= s.nextUdpTry) {
                openUdp();
                if (s.udp < 0) s.nextUdpTry = now + 1000;
            }
        }
        drainCommands();
        tickTimers(nowMs());
        fd_set readable;
        FD_ZERO(&readable);
        int maxFd = -1;
        const auto watch = [&](int fd) {
            if (fd >= 0) {
                FD_SET(fd, &readable);
                if (fd > maxFd) maxFd = fd;
            }
        };
        watch(s.tcp);
        watch(s.udp);
        watch(s.client);
        if (maxFd < 0) {
            vTaskDelay(pdMS_TO_TICKS(20));
            continue;
        }
        timeval tv{};
        const int timeoutMs = 25;
        tv.tv_sec = 0;
        tv.tv_usec = timeoutMs * 1000;
        const int ready = select(maxFd + 1, &readable, nullptr, nullptr, &tv);
        if (ready < 0) {
            if (errno != EINTR) vTaskDelay(pdMS_TO_TICKS(20));
            continue;
        }
        if (ready == 0) continue;
        if (s.tcp >= 0 && FD_ISSET(s.tcp, &readable)) acceptClient();
        if (s.udp >= 0 && FD_ISSET(s.udp, &readable)) serveDiscovery();
        if (s.client >= 0 && FD_ISSET(s.client, &readable)) readClient();
    }
}
}  // namespace

bool workbuddyStart() {
    auto& s = link();
    bool expected = false;
    if (!s.started.compare_exchange_strong(expected, true)) return true;
    s.viewMutex = xSemaphoreCreateMutexStatic(&s.viewMutexStorage);
    s.commands = xQueueCreate(kQueueDepth, sizeof(Command));
    if (!s.viewMutex || !s.commands) {
        s.started.store(false);
        return false;
    }
    s.view = WbView{};
    s.revision.store(1);
    if (xTaskCreate(linkTask, "wb_link", kTaskStack, nullptr, 3, nullptr) != pdPASS) {
        vQueueDelete(s.commands);
        s.commands = nullptr;
        s.started.store(false);
        return false;
    }
    return true;
}

void workbuddyNetwork(bool up) {
    link().networkUp.store(up, std::memory_order_release);
    recordingWifi.network(up);
}

void workbuddyCommand(const char* op) {
    auto& s = link();
    if (!s.commands || !op || !*op) return;
    Command command{};
    copyText(command.op, op);
    if (*command.op) xQueueSend(s.commands, &command, 0);
}

void workbuddySnapshot(WbView& out) {
    auto& s = link();
    if (!s.viewMutex) { out = WbView{}; return; }
    xSemaphoreTake(s.viewMutex, portMAX_DELAY);
    out = s.view;
    xSemaphoreGive(s.viewMutex);
}

uint32_t workbuddyRevision() { return link().revision.load(std::memory_order_acquire); }

uint8_t workbuddyTakeAttention() { return link().attention.exchange(0, std::memory_order_acq_rel); }

bool workbuddyKeepAwake() {
    auto& s = link();
    return s.started.load(std::memory_order_acquire) && s.networkUp.load(std::memory_order_acquire) &&
           s.listening.load(std::memory_order_acquire);
}
}  // namespace passport
