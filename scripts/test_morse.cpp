// 摩斯电码 host check: c++ -std=c++20 -Wall -Wextra -Werror -Ifirmware/passport_suite/main scripts/test_morse.cpp -o /tmp/test_morse && /tmp/test_morse
#include "morse.hpp"
#include <cassert>
#include <cstdio>
using namespace passport::morse;
int main(){
  // Every code is unique and decodes back; the Koch order covers distinct known characters.
  for(auto& s:kSigns){assert(decode(s.code)==s.c);assert(code(s.c)==s.code);}
  for(unsigned i=0;i<kLevels;++i){assert(code(kKoch[i]));for(unsigned j=0;j<i;++j)assert(kKoch[i]!=kKoch[j]);}
  assert(code('k')&&!code('#')&&!decode("........"));
  char text[kText],pattern[kPlay];
  assert(clean("sos",text,sizeof text)==3&&!strcmp(text,"SOS"));
  assert(clean("用摩斯发 hello world!",text,sizeof text)==11&&!strcmp(text,"HELLO WORLD!"));
  assert(clean("你好",text,sizeof text)==0&&!*text);
  assert(clean("  i  love   you ",text,sizeof text)==8&&!strcmp(text,"I LOVE YOU"));
  assert(encode("SOS",pattern,sizeof pattern)&&!strcmp(pattern,"... --- ..."));
  assert(encode("HI U",pattern,sizeof pattern)&&!strcmp(pattern,".... ../..-"));
  assert(duration(pattern,12)==(7+3+3+7+7)*100u);
  char tiny[6];assert(!encode("SOS",tiny,sizeof tiny));
  // 听码: options hold the target, distinct; a wrong pick replays it; 18 of 20 unlock the next character.
  View v{};v.wpm=kWpm;v.tone=kTone;v.level=kFirstLevel;
  enter(v,0,1000,7);
  assert(v.tab==0&&v.count==2&&strchr(v.options,v.target)&&v.options[0]!=v.options[1]&&!strcmp(v.play,code(v.target))&&v.playing(1001));
  for(unsigned i=0;i<20;++i){
    const unsigned at=1000+i*10000;
    while(v.options[v.pick]!=v.target)key(v,Press::Down,at,i);
    const int r=key(v,Press::Confirm,at,i);
    assert(v.phase==1);
    if(i<19)assert(r==1&&!tick(v,at+100,i)&&tick(v,at+5000,i)&&v.phase==0);else assert(r==2&&v.level==3&&v.fresh);
  }
  assert(tick(v,300000,1)&&v.target=='U'&&!v.fresh&&v.count==3);  // the new character comes next
  while(v.options[v.pick]==v.target)key(v,Press::Down,300100,1);
  if(v.pick<v.count){key(v,Press::Confirm,300100,1);assert(v.phase==2&&!strcmp(v.play,code(v.target)));}
  key(v,Press::Up,300200,3);assert(v.phase==0);  // any key goes on
  v.pick=v.count;key(v,Press::Confirm,300300,3);assert(!strcmp(v.play,code(v.target)));  // 重听
  // 发报: Up · Down —, checked a pause after the last sign; wrong asks the same character with its code shown.
  enter(v,1,400000,5);v.target='K';
  key(v,Press::Down,400000,0);key(v,Press::Up,400200,0);key(v,Press::Down,400400,0);
  assert(!strcmp(v.keyed,"-.-")&&!tick(v,400500,0)&&tick(v,402000,0)&&v.phase==1&&v.sent=='K');
  assert(tick(v,404000,0)&&!v.phase&&!*v.keyed);
  v.target='A';key(v,Press::Up,410000,0);key(v,Press::Confirm,410100,0);
  assert(v.phase==2&&v.sent=='E'&&!strcmp(v.play,".-"));
  assert(tick(v,415000,9)&&v.target=='A'&&v.hint);
  key(v,Press::Confirm,416000,0);assert(!strcmp(v.play,".-")&&!*v.keyed);  // nothing keyed: Confirm plays the target
  // 码表 wraps; 翻译 cycles presets, plays and stops; 设置 clamps.
  enter(v,2,500000,0);key(v,Press::Up,500000,0);assert(v.chart==std::size(kSigns)-1);key(v,Press::Confirm,500000,0);assert(!strcmp(v.play,kSigns[std::size(kSigns)-1].code));
  enter(v,3,510000,0);assert(v.preset==1&&!strcmp(v.text,"SOS"));
  key(v,Press::Up,510000,0);assert(v.preset==std::size(kPresets)&&!strcmp(v.text,"THANK YOU"));
  key(v,Press::Down,510000,0);assert(v.preset==1);  // nothing heard: no empty slot
  key(v,Press::Confirm,511000,0);assert(v.playing(511001)&&playingLetter(v,511001)==0);
  assert(playingLetter(v,511000+700)==1);  // after S (5 units) and its gap (3) at 80 ms a unit
  key(v,Press::Confirm,511100,0);assert(!v.playing(511101));
  assert(say(v,"摩斯 sos",520000)&&v.tab==3&&!v.preset&&!strcmp(v.text,"SOS")&&v.playing(520001));
  assert(!say(v,"你好",520000)&&!strcmp(v.text,"SOS"));
  key(v,Press::Down,520000,0);key(v,Press::Up,520000,0);assert(!v.preset&&!strcmp(v.text,"SOS"));
  enter(v,4,530000,0);for(int i=0;i<40;++i)key(v,Press::Up,530000,0);assert(v.wpm==kMaxWpm);
  key(v,Press::Confirm,530000,0);key(v,Press::Down,530000,0);assert(v.tone==0);
  key(v,Press::Confirm,530000,0);for(int i=0;i<60;++i)key(v,Press::Down,530000,0);assert(v.level==kFirstLevel);
  tab(v,true,540000,0);assert(v.tab==3);tab(v,false,540000,0);tab(v,false,540000,0);assert(v.tab==0);
  puts("MORSE_OK");
}
