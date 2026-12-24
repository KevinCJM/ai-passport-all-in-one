// Radio AAC framing and 我的电台 host check: c++ -std=c++20 -Wall -Wextra -Werror -Ifirmware/passport_connectivity/main -Ifirmware/passport_suite/main scripts/test_adts.cpp -o /tmp/test_adts && /tmp/test_adts [segment.aac ...]
// Qingting's HLS segments are bare ADTS frames; the radio must find each frame and its length, not an MP3 header.
// Optional arguments: real segments (http://ls.qingting.fm/live/<id>/64k.m3u8, ".ts" -> ".aac") must chain end to end.
#include "mp3_frame.hpp"
#include "my_radio.hpp"
#include <cassert>
#include <cstdio>
#include <string_view>
#include <vector>
using namespace passport;
static void header(uint8_t* h,uint32_t size){  // MPEG-4, no CRC, LC, 24 kHz, stereo
    h[0]=0xff;h[1]=0xf1;h[2]=0x58;h[3]=0x80|(size>>11&3);h[4]=size>>3&0xff;h[5]=(size&7)<<5|0x1f;h[6]=0xfc;
}
int main(int argc,char** argv){
    uint8_t data[400]{};
    header(data+5,200);header(data+205,150);
    assert(adtsSync(data,sizeof(data))==5);
    assert(adtsFrameSize(data+5)==200&&adtsFrameSize(data+205)==150);
    data[206]=0xf3;assert(!adtsFrameSize(data+205));  // layer bits set: not ADTS
    const uint8_t tail[]{1,2,0xff};assert(adtsSync(tail,3)==2);  // a trailing 0xFF may start the next frame
    const uint8_t mpeg[]{0xff,0xfb,0x90,0x64,0,0,0};assert(!adtsFrameSize(mpeg));  // an MP3 header is not ADTS
    // 我的电台: a stream is told by two frames in a row.
    data[206]=0xf1;assert(streamFormat(data,sizeof(data))==2);
    std::vector<uint8_t> mp3(1200,0);for(unsigned at:{3u,3u+418}){mp3[at]=0xff;mp3[at+1]=0xfb;mp3[at+2]=0x90;mp3[at+3]=0x64;}  // 128k 44.1 kHz: 417 B + padding
    mp3[5]=0x92;mp3[5+418]=0x92;assert(mp3FrameSize(mp3.data()+3)==418&&streamFormat(mp3.data(),mp3.size())==1);
    const char html[]="<html><body>not audio</body></html>";assert(!streamFormat(reinterpret_cast<const uint8_t*>(html),sizeof(html)));
    assert(!streamFormat(mpeg,sizeof(mpeg)));  // one header alone is not enough
    assert(qingtingChannel("https://www.qingting.fm/radios/4915/")==4915&&qingtingChannel("http://lhttp.qingting.fm/live/20500150/64k.mp3")==20500150);
    assert(qingtingChannel("4915")==4915&&!qingtingChannel("http://example.com/4915")&&!qingtingChannel("https://m.qingting.fm/vchannels/1/"));
    assert(!myRadioUrlProblem("http://stream.example.com:8000/live.mp3")&&!myRadioUrlProblem("https://www.qingting.fm/radios/4915/"));
    assert(myRadioUrlProblem("")&&myRadioUrlProblem("https://example.com/a.mp3")&&myRadioUrlProblem("ftp://x")&&myRadioUrlProblem("http://a b"));
    assert(myRadioUrlProblem("http://example.com/live.M3U8")&&radioRegionName(kMyRadioRegion)==std::string_view("我的电台")&&radioRegionName(0)==std::string_view("本地"));
    for(int i=1;i<argc;++i){
        FILE* f=fopen(argv[i],"rb");assert(f);std::vector<uint8_t> b;int c;while((c=fgetc(f))!=EOF)b.push_back(c);fclose(f);
        size_t at=adtsSync(b.data(),b.size());unsigned frames=0;
        while(at+7<=b.size()){const auto size=adtsFrameSize(b.data()+at);assert(size);at+=size;++frames;}
        assert(at==b.size()&&frames>100);printf("%s: %u frames\n",argv[i],frames);
    }
    puts("adts ok");
}
