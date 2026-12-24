#pragma once
// 我的电台: up to 8 stations added on the phone setup page by name and address. They are a region of their own,
// after the built-in ones (kMyRadioRegion), and their station ids are kMyRadioId + slot.
#include "radio_stations.hpp"
#include <cstdint>
#include <cstdlib>
#include <cstring>
#include <iterator>
#include <strings.h>

namespace passport {
inline constexpr unsigned kMyRadioRegion=std::size(kRadioRegions)+1,kMyRadioMax=8,kMyRadioName=32,kMyRadioUrl=160;
inline constexpr uint16_t kMyRadioId=0x8000;
// 选台 region values: 0 = the city's own, kRadioRegions index + 1, or kMyRadioRegion.
inline const char* radioRegionName(unsigned region){return region==kMyRadioRegion?"我的电台":region&&region<=std::size(kRadioRegions)?kRadioRegions[region-1]:"本地";}
struct MyRadios{
    static constexpr uint32_t kVersion=1;
    struct Item{char name[kMyRadioName];char url[kMyRadioUrl];};
    uint32_t version{kVersion};uint8_t count{};Item items[kMyRadioMax]{};
};
// A Qingting station page or channel ("https://www.qingting.fm/radios/4915/", ".../live/4915/64k.mp3", "4915") plays
// as Qingting's HLS like the built-in ones: its channel number, else 0.
inline uint32_t qingtingChannel(const char* url){
    const char* digits=url;
    if(!strstr(url,"qingting.fm")&&!strstr(url,"qtfm.cn")){for(const char* c=url;*c;++c)if(*c<'0'||*c>'9')return 0;}
    else if(const char* at=strstr(url,"/radios/"))digits=at+8;
    else if(const char* live=strstr(url,"/live/"))digits=live+6;
    else return 0;
    char* end;const unsigned long channel=strtoul(digits,&end,10);
    return end>digits&&(!*end||*end=='/'||*end=='?')&&channel<=0xffffffffUL?static_cast<uint32_t>(channel):0;
}
// Why the badge cannot play this address, or nullptr. Only plain HTTP fits beside the decoder (no TLS), and only a
// stream of MP3 or AAC frames (or Qingting's own HLS), not an m3u8 playlist.
inline const char* myRadioUrlProblem(const char* url){
    const size_t length=strlen(url);
    if(!length)return "请填写播放地址";
    if(length>=kMyRadioUrl)return "地址太长，最多 159 个字符";
    for(const char* c=url;*c;++c)if(static_cast<unsigned char>(*c)<=' ')return "地址里不能有空格";
    if(qingtingChannel(url))return nullptr;
    if(!strncasecmp(url,"https://",8))return "暂不支持 https 地址：请换成 http 地址，或填蜻蜓 FM 的电台链接";
    if(strncasecmp(url,"http://",7)||length<8)return "地址要以 http:// 开头";
    for(const char* c=url;*c;++c)if(!strncasecmp(c,".m3u8",5))return "暂不支持 m3u8 直播（蜻蜓 FM 电台除外）";
    return nullptr;
}
}
