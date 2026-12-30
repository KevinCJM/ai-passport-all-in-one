#pragma once
#include <cstdint>
namespace passport {
struct WbView;
// WorkBuddy 伴生控制台: the badge-side Wi-Fi link to the public PC program wb_app.py
// (https://gitee.com/thomasjade/ai-passport-workbuddy, release package AIWK-WiFi-20261221).
// The badge is the TCP server on 8266 (line-delimited JSON), answers UDP discovery on 8267 ({"wb":"discover"}) and
// mirrors the computer's state into WbView (suite.hpp). Voice recording is not included on this badge.
bool workbuddyStart();               // creates the link task (once); WiFi must already be initialised
void workbuddyNetwork(bool up);      // the Wi-Fi station has an IPv4 address (called from the main loop)
void workbuddyCommand(const char* op);  // from the UI: "enter", "leave", "page:N", "approve", "deny", "skip",
                                        // "answer:N", "mask:M"
void workbuddySnapshot(WbView& out); // copy of the page state
uint32_t workbuddyRevision();        // bumped whenever the snapshot changes
uint8_t workbuddyTakeAttention();    // 0 none, 1 approval/question popup, 2 a task started running; consumed once
bool workbuddyKeepAwake();           // WiFi is up and the link task is listening: keep the radio on with screen dark
}
