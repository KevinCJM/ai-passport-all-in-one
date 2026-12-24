// 播客's second CDN, 百度热榜's parser and the phone page's WiFi errors, host check: c++ -std=c++20 -Wall -Wextra -Werror -Ifirmware/passport_device/main -Ifirmware/passport_suite/main scripts/test_device_parsers.cpp -o /tmp/test_parsers && /tmp/test_parsers [board.json]
// Optional argument: a real board (https://top.baidu.com/api/board?platform=pc&tab=realtime): no kept summary may be cut.
#include <algorithm>
#include <cassert>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <fstream>
#include <iterator>
#include <string>
#include "hot_board.hpp"
#include "podcast_catalog.hpp"
#include "portal_protocol.hpp"
using namespace passport;
int main(int argc,char** argv){
    char out[160];
    assert(podcastMirror(out,sizeof(out),"http://aod.cos.tx.xmcdn.com/storages/86eb/84/5B/a.mp3")&&!strcmp(out,"http://fdfs.xmcdn.com/storages/86eb/84/5B/a.mp3"));
    assert(podcastMirror(out,sizeof(out),"https://aod.xmcdn.com/a.mp3?x=1")&&!strcmp(out,"http://fdfs.xmcdn.com/a.mp3?x=1"));
    for(const char* url:{"","a.mp3","http://fdfs.xmcdn.com/a.mp3","http://xmcdn.com/a.mp3","http://cdn.example.com/a.mp3","http://aod.xmcdn.com"})assert(!podcastMirror(out,sizeof(out),url));
    assert(!podcastMirror(out,sizeof(out),("http://aod.xmcdn.com/"+std::string(160,'a')).c_str()));

    // Quotes inside a summary no longer end it; one past the buffer ends in "…" on a whole character.
    static HotItem items[kHotRows];HotBoardScan board(items);board.start();
    std::string longText;while(longText.size()<900)longText+="很长的摘要";
    const std::string json=R"({"content":[{"desc":"他说\"不\"，\n然后离开","hotScore":"123","hotTag":"3","word":"带引号"},{"desc":")"+longText+R"(","hotScore":"9","hotTag":"0","word":"长"}],"topContent":[{"desc":"置顶摘要","hotScore":"1","hotTag":"0","word":"顶"}]})";
    board.feed(json.data(),json.size());
    assert(board.count()==3&&items[0].tag==kHotPinned&&!strcmp(items[0].desc,"置顶摘要"));
    assert(!strcmp(items[1].desc,"他说\"不\"， 然后离开")&&items[1].score==123&&items[1].tag==3&&!strcmp(items[1].title,"带引号"));
    const std::string cut=items[2].desc;assert(cut.size()>kHotDesc-8&&cut.ends_with("…")&&longText.starts_with(cut.substr(0,cut.size()-3))&&(cut.size()%3)==0);
    if(argc>1){
        std::ifstream file(argv[1]);const std::string real((std::istreambuf_iterator<char>(file)),{});board.start();board.feed(real.data(),real.size());
        size_t longest=0;assert(board.count()==kHotRows);
        for(auto& item:items){longest=std::max(longest,strlen(item.desc));assert(real.find("\"desc\":\""+std::string(item.desc)+"\"")!=std::string::npos);}
        printf("board: %u items whole, longest %zu bytes\n",board.count(),longest);
    }

    using portal::joinProblem;
    const auto has=[](const char* text,const char* part){return strstr(text,part)!=nullptr;};
    assert(has(joinProblem(0,true,-40),"IP")&&has(joinProblem(0,false,-40),"超时")&&has(joinProblem(205,false,0),"超时"));
    assert(has(joinProblem(210,false,-50),"加密方式")&&has(joinProblem(211,false,-90),"加密方式")&&has(joinProblem(203,false,-50),"路由器拒绝"));
    assert(has(joinProblem(15,false,-85),"密码")&&has(joinProblem(201,false,0),"2.4 GHz")&&has(joinProblem(200,false,-85),"信号太弱"));
    for(int code=0;code<256;++code)for(bool in:{false,true})for(int rssi:{0,-50,-90})assert(strlen(joinProblem(code,in,rssi))+strlen("（代码 255）")<160);
    puts("parsers ok");
}
