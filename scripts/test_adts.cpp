// Radio AAC framing host check: c++ -std=c++20 -Wall -Wextra -Werror -Ifirmware/passport_connectivity/main scripts/test_adts.cpp -o /tmp/test_adts && /tmp/test_adts [segment.aac ...]
// Qingting's HLS segments are bare ADTS frames; the radio must find each frame and its length, not an MP3 header.
// Optional arguments: real segments (http://ls.qingting.fm/live/<id>/64k.m3u8, ".ts" -> ".aac") must chain end to end.
#include "mp3_frame.hpp"
#include <cassert>
#include <cstdio>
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
    for(int i=1;i<argc;++i){
        FILE* f=fopen(argv[i],"rb");assert(f);std::vector<uint8_t> b;int c;while((c=fgetc(f))!=EOF)b.push_back(c);fclose(f);
        size_t at=adtsSync(b.data(),b.size());unsigned frames=0;
        while(at+7<=b.size()){const auto size=adtsFrameSize(b.data()+at);assert(size);at+=size;++frames;}
        assert(at==b.size()&&frames>100);printf("%s: %u frames\n",argv[i],frames);
    }
    puts("adts ok");
}
