// WiFi recording transport for 录音机: a tiny TCP server on 8268, opened only while the page is active and the
// badge has a WiFi station IP. The PC discovers the badge over UDP 8267 (same as the WorkBuddy console), then
// connects here. Frames are 2-byte big-endian length + the 176-byte BleDictation report; audio is ADPCM at 16 kHz
// mono, identical to the BLE path, so the computer's WAV writer handles both without switching decoders.
#include "recording_wifi.hpp"
#include "startup_object.hpp"
#include "esp_netif.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "freertos/task.h"
#include "lwip/sockets.h"
#include <cerrno>
#include <cstring>
#include <fcntl.h>

namespace passport {
RecordingWifi& recordingWifi=startupObject<RecordingWifi>();
namespace {
constexpr uint16_t kPort=8268;
// Serializes tick() (closing a dead client) with send() on the audio task, so a descriptor is never closed or
// reused under a send in progress. A static binary semaphore: cheaper than std::mutex on this size-constrained app.
SemaphoreHandle_t gLock=nullptr;
StaticSemaphore_t gLockStorage{};
void lock(){ if(gLock) xSemaphoreTake(gLock,portMAX_DELAY); }
void unlock(){ if(gLock) xSemaphoreGive(gLock); }
struct Lock{ Lock(){lock();} ~Lock(){unlock();} };
bool nonBlocking(int fd){
    const int flags=fcntl(fd,F_GETFL,0);
    return flags>=0 && fcntl(fd,F_SETFL,flags|O_NONBLOCK)==0;
}
void closeClient(std::atomic<int>& slot){
    int fd=slot.exchange(-1);
    if(fd>=0) close(fd);
}
void run(void*){
    for(;;){
        recordingWifi.tick();
        vTaskDelay(pdMS_TO_TICKS(100));
    }
}
}
void RecordingWifi::start(){
    if(started_.exchange(true)) return;
    if(!gLock){gLock=xSemaphoreCreateBinaryStatic(&gLockStorage);if(gLock)xSemaphoreGive(gLock);}
    if(xTaskCreate(run,"rec_wifi",3072,this,2,nullptr)!=pdPASS) started_=false;
}
void RecordingWifi::network(bool up){
    network_.store(up,std::memory_order_release);
    if(!up) active_.store(false,std::memory_order_release);
    start();
}
void RecordingWifi::tick(){
    Lock guard;
    const bool on=network_.load(std::memory_order_acquire) && active_.load(std::memory_order_acquire);
    if(!on){
        closeClient(client_);
        int fd=listen_.exchange(-1);
        if(fd>=0) close(fd);
        return;
    }
    if(listen_.load()<0){
        const int fd=socket(AF_INET,SOCK_STREAM,0);
        if(fd<0) return;
        int yes=1;
        setsockopt(fd,SOL_SOCKET,SO_REUSEADDR,&yes,sizeof(yes));
        sockaddr_in addr{};addr.sin_family=AF_INET;addr.sin_port=htons(kPort);addr.sin_addr.s_addr=htonl(INADDR_ANY);
        if(bind(fd,reinterpret_cast<sockaddr*>(&addr),sizeof(addr))!=0 || listen(fd,1)!=0 || !nonBlocking(fd)){
            close(fd);return;
        }
        listen_.store(fd);
    }
    const int server=listen_.load();
    if(server>=0){
        const int fd=accept(server,nullptr,nullptr);
        if(fd>=0){
            if(nonBlocking(fd)){
                int yes=1;setsockopt(fd,IPPROTO_TCP,TCP_NODELAY,&yes,sizeof(yes));
                closeClient(client_);client_.store(fd);
            }else close(fd);
        }
    }
    const int fd=client_.load();
    if(fd>=0){
        char probe;
        const int n=recv(fd,&probe,1,MSG_PEEK|MSG_DONTWAIT);
        if(n==0 || (n<0 && errno!=EAGAIN && errno!=EWOULDBLOCK)){
            int expected=fd;
            client_.compare_exchange_strong(expected,-1);
            close(fd);
        }
    }
}
bool RecordingWifi::send(const uint8_t* frame,size_t size){
    if(size>256) return false;
    uint8_t wire[2+256];
    wire[0]=size>>8; wire[1]=size&255;
    if(size) memcpy(wire+2,frame,size);
    const size_t total=2+size;  // only the length prefix and the frame itself, never the rest of the buffer
    Lock guard;
    const int fd=client_.load(std::memory_order_acquire);
    if(fd<0) return false;
    size_t sent=0;
    while(sent<total){
        const ssize_t n=::send(fd,wire+sent,total-sent,MSG_DONTWAIT);
        if(n>0){sent+=static_cast<size_t>(n);continue;}
        if(n<0 && errno==EINTR) continue;
        int expected=fd;
        if(client_.compare_exchange_strong(expected,-1)) close(fd);
        return false;
    }
    return true;
}
}
