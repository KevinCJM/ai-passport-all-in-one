#!/usr/bin/env python3
"""Physical AI Passport companion. Prefers USB and falls back to paired BLE."""
import asyncio,collections,http.client,json,pathlib,queue,signal,struct,subprocess,sys,threading,time,urllib.parse,urllib.request
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from passport_services import Services
from passport_device_cloud import DeviceXiaoZhi
from passport_paths import access_help, config_file, user_data, PACKAGED
from passport_identity import paired_port
from passport_computer_link import ble_request,start_gateway,UsbReports,RPC_SERVICE,RPC_READ,LinkBusy
ROOT=pathlib.Path(__file__).resolve().parents[1]
HTTP=urllib.request.build_opener(urllib.request.ProxyHandler({}))
SERVICE='5d67d66a-70ed-4e30-9f6c-4fbddce3b010'
KEY='5d67d66a-70ed-4e30-9f6c-4fbddce3b011'
AUDIO='5d67d66a-70ed-4e30-9f6c-4fbddce3b012'
ACK='5d67d66a-70ed-4e30-9f6c-4fbddce3b013'
UI_PORT=8768
DEVICE=None     # the connected badge, set by the assistant (or __main__)
ASSISTANT=None  # passport_assistant.Controller: the page's 电脑助手 section

def bonded_passport(expected):
 """Windows: once bonded, the system's keyboard driver (the badge is also a BLE HID keyboard) holds its only
 connection, so it stops advertising and a scan never finds it again. Reach it by address instead, which shares that
 link: the badge's public Bluetooth address is its MAC (the name's last 12 digits) + 2."""
 from types import SimpleNamespace
 from bleak.backends.device import BLEDevice
 address=(int(expected[-12:],16)+2)&0xffffffffffff
 args=(':'.join('%02X'%(address>>shift&255) for shift in range(40,-8,-8)),expected,SimpleNamespace(adv=SimpleNamespace(bluetooth_address=address),scan=None))
 # bleak 3 (Windows build) takes no rssi; bleak 0.22 (Mac, tests) still needs it.
 try:return BLEDevice(*args)
 except TypeError:return BLEDevice(*args,0)

def connected_passport(expected):
 if sys.platform!='darwin':return None  # Windows: see bonded_passport
 from CoreBluetooth import CBUUID
 from bleak.backends.corebluetooth.CentralManagerDelegate import CentralManagerDelegate
 from bleak.backends.device import BLEDevice
 manager=CentralManagerDelegate.alloc().init()
 peers=manager.central_manager.retrieveConnectedPeripheralsWithServices_([CBUUID.UUIDWithString_(SERVICE)])
 matches=[p for p in peers if p.name()==expected]
 if len(matches)>1:raise ConnectionError('paired Bluetooth identity is ambiguous')
 if not matches:return None
 peer=matches[0]
 return BLEDevice(str(peer.identifier().UUIDString()),str(peer.name()),(peer,manager),-127)

class StaleBond(Exception):pass  # Windows: linked, but the encrypted characteristics are missing or refused

# macOS: the Mac still holds keys the badge no longer has (a full flash erased its bonds, or newer pairings pushed this
# one out). CoreBluetooth then fails every encrypted read and never pairs again by itself; only the user can forget it.
MAC_STALE_MARKS=('peer removed pairing information','encryption is insufficient','authentication is insufficient')
MAC_STALE_HINT='蓝牙配对已失效：请在「系统设置 › 蓝牙」里忽略 AI-Passport 胸牌，再回到胸牌首页，Mac 弹出配对请求时点「连接」'
def mac_stale_bond(error):return sys.platform=='darwin' and any(m in str(error).lower() for m in MAC_STALE_MARKS)

class Radio:
 def __init__(self,mac,token=''):
  self.loop=asyncio.new_event_loop();self.client=None;self.device=None;self.token=token
  self.events=collections.deque(maxlen=1024);self.lock=threading.Lock();self.dropped=0
  self.expected='AI-Passport-'+mac.replace(':','').upper()
  self.rpc_lock=asyncio.Lock();self.connect_lock=asyncio.Lock();self.sequence=0;self.repaired=False;self.stale_bond=False
  self.thread=threading.Thread(target=self.loop.run_forever,daemon=True);self.thread.start()
 async def open_client(self):
  """Connects and proves the encrypted characteristics answer; Windows: StaleBond when the link is up but they don't."""
  from bleak import BleakClient
  windows=sys.platform=='win32'
  # Windows (bleak 3): pair before the services are read, and read them from the badge, not the system's cache.
  # The uncached discovery needs more than the 6 s that do on macOS.
  options={'pair':True,'winrt':{'use_cached_services':False}} if windows else {}
  client=BleakClient(self.device,services=[SERVICE,RPC_SERVICE],disconnected_callback=lambda c:c is self.client and self.notify(0,b''),timeout=20 if windows else 6,**options)
  try:
   await client.connect()
   # Reading the encrypted key starts pairing; leave time to accept the macOS pairing prompt.
   try:
    async with asyncio.timeout(60):
     await client.read_gatt_char(KEY)
     await client.read_gatt_char(RPC_READ)
   except Exception as error:
    if windows:raise StaleBond() from error
    raise
  except BaseException:
   if client.is_connected:await client.disconnect()
   raise
  return client
 def rpc(self,action,**values):
  future=asyncio.run_coroutine_threadsafe(self.call(action,values),self.loop)
  # Connecting may wait 60 s for a pairing prompt, and Windows may unpair and pair again once.
  try:return future.result(180 if action=='connect' else 40)
  except TimeoutError:future.cancel();raise
 def request(self,token,path,data=None):
  future=asyncio.run_coroutine_threadsafe(self.request_async(token,path,data),self.loop)
  try:return future.result(40)
  except TimeoutError:future.cancel();raise
 async def request_async(self,token,path,data):
  from bleak.exc import BleakError
  async with self.rpc_lock:
   await self.call('connect',{})
   self.sequence=self.sequence%0xffffffff+1
   try:return await ble_request(self.client,self.sequence,token,path,data)
   except (BleakError,TimeoutError) as error:
    if mac_stale_bond(error):self.stale_bond=True
    # A system connection can survive failed security; retry with a fresh client.
    self.device=None
    await self.call('disconnect',{})
    raise
 def notify(self,report,data):
  with self.lock:
   if len(self.events)==1024:self.dropped+=1
   self.events.append({'report':report,'hex':bytes(data).hex()})
 async def call(self,action,values):
  from bleak import BleakClient,BleakScanner
  connected=bool(self.client and self.client.is_connected)
  if action=='status':return {'ok':True,'result':{'connected':connected,'physical_adapter':True}}
  if action=='diagnostics':
   services=list(self.client.services) if connected else []
   return {'connected':connected,'services':[s.uuid for s in services],'characteristics':[c.uuid for s in services for c in s.characteristics]}
  if action in ('scan','connect'):
   async with self.connect_lock:
    if not (self.client and self.client.is_connected):
     if self.device is None:
      # A peripheral connected by macOS may have stopped advertising.
      self.device=connected_passport(self.expected)
      if self.device is None:self.device=await BleakScanner.find_device_by_filter(lambda device,adv:adv.local_name==self.expected and SERVICE in [s.lower() for s in (adv.service_uuids or [])],timeout=6,service_uuids=[SERVICE])
      if self.device is None and sys.platform=='win32':self.device=bonded_passport(self.expected)
      if self.device is None:raise RuntimeError('paired Passport is not advertising')
     # A late callback from an earlier client must not report this session as dropped.
     old,self.client=self.client,None
     if old is not None:
      try:await old.disconnect()
      except Exception:pass
     try:
      try:client=await self.open_client()
      except StaleBond as error:
       if self.repaired:raise
       # Windows kept a bond (or a GATT table) the badge no longer has: forget it once and pair afresh.
       # Only once until a link works, so a badge that is merely off is not unpaired on every retry.
       print('BLE encrypted read failed, unpairing once:',error.__cause__,file=sys.stderr,flush=True);self.repaired=True
       try:await BleakClient(self.device).unpair()
       except Exception as failure:print('BLE unpair failed:',failure,file=sys.stderr,flush=True)
       client=await self.open_client()
     except StaleBond as error:self.device=None;raise RuntimeError('蓝牙加密连接失败：请在 Windows 设置 → 蓝牙 里删除 '+self.expected+'，重启胸牌后再连') from error
     except BaseException as error:
      if mac_stale_bond(error):self.stale_bond=True
      self.device=None;raise
     self.client=client;self.repaired=self.stale_bond=False
    return {'ok':True,'result':{'connected':self.client.is_connected}}
  if action=='rssi':
   # 离座锁屏: the badge measures its own BLE link RSSI. bleak 3's WinRT backend has no get_rssi(),
   # so Windows must ask the badge (/rssi); on a Mac with older firmware fall back to CoreBluetooth readRSSI.
   if not connected:return {'ok':True,'result':{'rssi':None}}
   try:
    async with self.rpc_lock,asyncio.timeout(3):
     self.sequence=self.sequence%0xffffffff+1
     reply=await ble_request(self.client,self.sequence,self.token,'/rssi')
    value=int(reply.get('rssi') or 0)
    if value:return {'ok':True,'result':{'rssi':value}}
   except Exception:pass
   if sys.platform=='darwin':
    try:
     async with asyncio.timeout(2):return {'ok':True,'result':{'rssi':int(await self.client.get_rssi())}}
    except Exception:pass
   return {'ok':True,'result':{'rssi':None}}
  if action=='pair':
   await self.client.read_gatt_char(KEY);return {'ok':True,'result':{'encrypted_characteristic_read':True}}
  if action=='voice_subscribe':
   with self.lock:self.events.clear();self.dropped=0
   for uuid in [KEY,AUDIO]:
    try:await self.client.stop_notify(uuid)
    except Exception:pass
   await self.client.start_notify(KEY,lambda _,data:self.notify(1,data));await self.client.start_notify(AUDIO,lambda _,data:self.notify(2,data));return {'ok':True,'result':{}}
  if action=='voice_events':
   with self.lock:events=list(self.events);self.events.clear();dropped=self.dropped;self.dropped=0
   return {'ok':True,'result':{'connected':connected,'events':events,'dropped':dropped}}
  if action=='voice_ack':
   data=struct.pack('<BII',values['kind'],values['generation'],values['session']).ljust(16,b'\0');await self.client.write_gatt_char(ACK,data,response=True);return {'ok':True,'result':{}}
  if action=='disconnect':
   async with self.connect_lock:
    if self.client and self.client.is_connected:await self.client.disconnect()
   return {'ok':True,'result':{}}
  raise ValueError('unsupported physical BLE action')
class Device:
 physical_device=True
 cloud_class=DeviceXiaoZhi
 def __init__(self,config=None,gateway=None,gateway_log=None):
  self.config=config if config is not None else json.loads(config_file().read_text());self.token=self.config['api_token'];self.headers={'Authorization':'Bearer '+self.token}
  self.guest='http://127.0.0.1:'+str(self.config['http_forward']);self.audio_endpoint=('127.0.0.1',self.config['audio_forward'])
  self.http_local=threading.local();self.state={};self.lock=threading.Lock();self.command_lock=threading.Lock();self.native_lock=threading.Lock();self.next_id=0;self.next_control=0;self.stop=threading.Event();self.radio=None;self.services=None;self.thread=None;self.last_seen=0;self.transport='none';self.link_changed=True;self.usb_reports=UsbReports(self.audio_endpoint,self.token)
  self.gateway_log=gateway_log or ((user_data() if PACKAGED else ROOT/'results/passport-device')/'gateway.log').open('a');self.gateway=gateway
  try:self.initialize()
  except Exception:self.close();raise
 def initialize(self):
  self.radio=Radio(self.config['mac'],self.token)
  if self.gateway is not None:self.transport='usb'
  self.state={'app':0,'generation':0,'command_id':0,'ble_stack':False,'transport':'none'}
  self.services=Services(self);self.thread=threading.Thread(target=self.poll,daemon=True);self.thread.start()
 def select_transport(self):
  from serial.tools import list_ports
  ports=list(list_ports.comports())
  own=[p for p in ports if p.vid==0x303a and (p.serial_number or '').replace(':','').replace('-','').lower()==self.config['mac'].replace(':','').lower()]
  desired='usb' if own else 'ble'
  if len(own)>1:raise ConnectionError('paired USB identity is ambiguous')
  if desired!=self.transport:
   self.services.dictation_ble.close();self.services.recorder.close();self.usb_reports.close()
   if self.gateway:
    self.gateway.terminate()
    try:self.gateway.wait(3)
    except subprocess.TimeoutExpired:self.gateway.kill();self.gateway.wait()
    self.gateway=None
   if desired=='usb':
    try:self.radio.rpc('disconnect')
    except Exception:pass
   self.transport=desired;self.link_changed=True;self.services.active=None
  if desired=='usb' and (self.gateway is None or self.gateway.poll() is not None):self.start_gateway();self.link_changed=True
  if desired=='ble' and not self.radio.rpc('status')['result']['connected']:
   self.radio.rpc('connect');self.link_changed=True
 def start_gateway(self):
  from serial.tools import list_ports
  self.config['port']=paired_port(self.config['mac'],list_ports.comports())
  self.gateway=start_gateway(self.config['port'],self.config['http_forward'],self.config['audio_forward'],self.gateway_log)
 def request(self,path,data=None):
  if self.transport=='ble':return self.radio.request(self.token,path,data)
  if self.transport!='usb':raise ConnectionError('device transport not ready')
  return self.http_request(path,data)
 def http_request(self,path,data=None):
  raw=None if data is None else json.dumps(data,ensure_ascii=False).encode();headers=dict(self.headers)
  if raw is not None:headers['Content-Type']='application/json'
  for attempt in range(2 if data is None else 1):
   connection=getattr(self.http_local,'connection',None)
   if connection is None:
    connection=http.client.HTTPConnection('127.0.0.1',self.config['http_forward'],timeout=5);self.http_local.connection=connection
   try:
    connection.request('GET' if raw is None else 'POST',path,body=raw,headers=headers);response=connection.getresponse();body=response.read()
    if response.status==503 or (response.status==500 and b'queue full' in body):raise LinkBusy('device service queue busy')
    if path=='/menu' and response.status==409:raise ValueError('配置已变化或正在保存，请重新读取胸牌')
    if response.status!=200:raise RuntimeError('physical HTTP '+str(response.status))
    return json.loads(body)
   except Exception:
    connection.close();self.http_local.connection=None
    if attempt+1==(2 if data is None else 1):raise
 def snapshot(self):
  with self.lock:return dict(self.state,boot=True,physical_device=True,emulator_alive=False,transport=self.transport,status_age_seconds=round(time.monotonic()-self.last_seen,1) if self.last_seen else None,link_ready=bool(self.last_seen and time.monotonic()-self.last_seen<10 and self.state.get('transport')==self.transport))
 def command(self,name):
  with self.command_lock:return self.send_command(name)
 def status_labels(self,labels):
  # The status sign's own labels: up to five, under 40 UTF-8 bytes each; the device checks again.
  labels=[str(text).strip() for text in labels][:5]
  if any(len(text.encode())>=40 for text in labels):raise ValueError('status label too long')
  with self.command_lock:return self.send_command('status_labels',labels=[text for text in labels if text])
 def countdowns(self,events,offwork):
  # 倒数日: up to six {name, date YYYY-MM-DD, yearly, lunar} and the 下班 time; the device validates again.
  events=[{'name':str(e['name']).strip(),'date':str(e['date']),'yearly':bool(e.get('yearly')),'lunar':bool(e.get('lunar'))} for e in events][:6]
  if any(len(e['name'].encode())>=25 or not e['name'] for e in events):raise ValueError('countdown name')
  with self.command_lock:return self.send_command('countdowns',events=events,offwork=str(offwork))
 def qr_codes(self,codes):
  # One command per slot keeps each request under the device's 1 KiB limit.
  codes=(list(codes)+[{}]*4)[:4];result=None
  for index,code in enumerate(codes):
   title,text=str(code.get('title','')).strip(),str(code.get('text','')).strip()
   if len(title.encode())>=40 or len(text.encode())>=301:raise ValueError('qr entry too long')
   with self.command_lock:result=self.send_command('qr_code',index=index,title=title or ('二维码 %d'%(index+1)),text=text)
  return result
 def menu(self,data):
  with self.command_lock:return self.request('/menu',data)
 def send_command(self,name,**extra):
  allowed={'up','down','ok','back','settings','wake','wifi_connect','wifi_disconnect','ap_on','ap_off','ble_on','ble_off','scan','ppp_probe','configure_wifi','refresh_service','status_labels','countdowns','qr_code'}
  if name not in allowed:raise ValueError('unsupported physical command')
  with self.lock:self.next_id=max(self.next_id,self.state.get('command_id',0))+1;identity=self.next_id
  self.request('/command',{'id':identity,'command':name,**extra});until=time.monotonic()+20
  while time.monotonic()<until:
   state=self.request('/status')
   with self.lock:self.state=dict(state,transport=self.transport);self.last_seen=time.monotonic()
   if state.get('command_id',0)==identity:
    navigation={k:state.get(k) for k in ('app','generation','selection','dictation_phase','command_id')}
    return {'id':identity,'result':state['last_result'],'navigation':navigation}
   time.sleep(.05)
  raise TimeoutError('physical command acknowledgement missing')
 def native(self,data):
  with self.native_lock:
   self.next_control+=1;identity=self.next_control;self.request('/service',dict(data,id=identity));until=time.monotonic()+12
   while time.monotonic()<until:
    state=self.request('/app_state')
    if state['control_id']==identity:
     if state['control_result']:raise ValueError('device rejected control '+str(state['control_result']))
     return {'id':identity,'result':0}
    time.sleep(.05)
   raise TimeoutError('physical control acknowledgement missing')
 def ble(self,action,**values):
  if self.transport!='usb':return self.radio.rpc(action,**values)
  if action=='status':result={'connected':self.usb_reports.connected,'physical_adapter':False,'transport':'USB'}
  elif action in ('connect','scan'):
   self.usb_reports.open(self.state['generation']);result={'connected':True}
  elif action=='pair':result={'usb_authenticated':True}
  elif action=='voice_subscribe':self.usb_reports.clear();result={}
  elif action=='voice_events':result=self.usb_reports.poll()
  elif action=='voice_ack':self.usb_reports.ack(**values);result={}
  elif action=='disconnect':self.usb_reports.close();result={}
  else:raise ValueError('unsupported USB report action')
  return {'ok':True,'result':result}
 def submit_event(self,event):
  if event['operation'].startswith('open:'):return self.services.submit(event)  # 打开电脑程序's opening outlives its page
  with self.lock:state=dict(self.state)
  if (state.get('app'),state.get('generation'))!=(event['app'],event['generation']):
   state=self.request('/status')
   assert state.get('simulator') is False and state.get('hardware',{}).get('display')
   with self.lock:self.state=dict(state,transport=self.transport)
   self.last_seen=time.monotonic()
  if (state.get('app'),state.get('generation'))==(event['app'],event['generation']):self.services.submit(event)
 def poll(self):
  last=0;selected=0
  while not self.stop.wait(.25):
   try:
    if time.monotonic()-selected>1:
     self.select_transport();selected=time.monotonic()
    interval=.7 if self.transport=='usb' else 3
    if self.link_changed or time.monotonic()-last>interval:
     state=self.request('/status')
     assert state.get('simulator') is False and state.get('hardware',{}).get('display')
     state['transport']=self.transport
     with self.lock:self.state=state;self.next_id=max(self.next_id,state['command_id'])
     last=time.monotonic();self.last_seen=last
     if 'language' in state:  # the assistant's window follows the badge's 语言 on its next start
      import passport_i18n;passport_i18n.follow_badge(state['language'])
     if self.link_changed:
      self.link_changed=False
      self.next_control=self.request('/app_state')['control_id']
      self.command('refresh_service')
    if self.services.ledger.due(self.state):
     try:self.services.ledger.sync(self.request);self.services.details.pop('ledger_error',None)
     except Exception as error:self.services.details['ledger_error']=type(error).__name__
    if self.services.health.due(self.state):
     try:self.services.health.sync(self.request);self.services.details.pop('health_error',None)
     except Exception as error:self.services.details['health_error']=type(error).__name__
    # 电子书: one step a pass (one chunk at most), so the badge's events are never kept waiting long.
    books=self.services.books
    if books.due(self.state):
     try:books.sync(self.request);books.stats['error']=''
     except Exception as error:books.stats['error']=access_help(error) or type(error).__name__
    event=self.request('/events')
    if event:self.submit_event(event)
   except Exception as error:
    with self.lock:
     # The message, not just the class: a SerialException alone can't tell a port held by another program from a gone one.
     self.state['companion_error']=(type(error).__name__+': '+str(error))[:240]
     self.state['missing_characteristic']=str(getattr(error,'char_specifier',''))
     from bleak.exc import BleakError
     if isinstance(error,BleakError):self.state['bluetooth_error']=str(error)[:240]
 def close(self):
  self.stop.set()
  self.usb_reports.close()
  if self.services:self.services.close()
  if self.thread:self.thread.join(6)
  if self.radio:
   try:self.radio.rpc('disconnect')
   except Exception:pass
   self.radio.loop.call_soon_threadsafe(self.radio.loop.stop)
   self.radio.thread.join(2)
  if self.gateway and self.gateway.poll() is None:
   self.gateway.terminate()
   try:self.gateway.wait(4)
   except subprocess.TimeoutExpired:self.gateway.kill();self.gateway.wait()
  self.gateway_log.close()
PAGE=r'''<!doctype html><html lang=zh-CN><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1"><title>AI Passport 设置</title>
<style>
:root{color-scheme:dark;--bg:#10191f;--card:#172329;--line:#2a3a44;--text:#e4ecee;--muted:#94a8b0;--accent:#91e0b0;--warn:#f2c37a;--bad:#ff8f8f}
*{box-sizing:border-box}body{font:15px/1.55 -apple-system,BlinkMacSystemFont,"PingFang SC",system-ui,sans-serif;background:var(--bg);color:var(--text);margin:0}
main{max-width:920px;margin:0 auto;padding:24px 20px 60px}
header{display:flex;align-items:center;gap:14px;flex-wrap:wrap}h1{font-size:24px;margin:0}
.pill{display:inline-flex;align-items:center;gap:7px;padding:4px 12px;border-radius:99px;background:#1c2a32;border:1px solid var(--line);font-size:13px}
.pill::before{content:"";width:8px;height:8px;border-radius:50%;background:var(--muted)}.pill.ok::before{background:var(--accent)}.pill.bad::before{background:var(--warn)}
.lead{color:var(--muted);margin:6px 0 14px}
nav{position:sticky;top:0;z-index:2;background:var(--bg);display:flex;gap:4px;flex-wrap:wrap;padding:8px 0;border-bottom:1px solid var(--line)}
nav a{color:var(--text);text-decoration:none;padding:5px 11px;border-radius:8px;font-size:14px}nav a:hover{background:#1c2a32}
section{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:16px 18px;margin:16px 0;scroll-margin-top:56px}
h2{font-size:18px;margin:0 0 4px}h3{font-size:15px;margin:16px 0 6px}p{margin:4px 0 10px}.muted,.hint{color:var(--muted);font-size:13px}
input,textarea,select{font:inherit;color:var(--text);background:#111c22;border:1px solid #49606c;border-radius:8px;padding:7px 9px;max-width:100%}
input[type=checkbox]{accent-color:var(--accent);width:17px;height:17px;vertical-align:-3px}
button{font:inherit;min-height:34px;padding:5px 12px;border-radius:9px;border:1px solid #49606c;background:#20343d;color:var(--text);cursor:pointer}
button:hover{border-color:var(--accent)}button.primary{background:var(--accent);border-color:var(--accent);color:#10231a;font-weight:600}
:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
.row{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin:6px 0}.rows{margin:8px 0}
.actions{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-top:12px}
.out{font-size:14px}.out.ok{color:var(--accent)}.out.err{color:var(--bad)}
.note{font-size:13px;color:var(--warn);background:#2a2618;border-radius:8px;padding:6px 10px;margin:6px 0 10px}
.count{font-size:12px;color:var(--muted)}.count.err{color:var(--bad)}
.code{font:600 34px/1.2 ui-monospace,Menlo,Consolas,monospace;letter-spacing:.25em;color:var(--accent);margin:4px 0 8px}
.feat{display:grid;grid-template-columns:22px 76px 1fr;gap:6px;align-items:center;margin:4px 0}.feat b{font-weight:600}
.remote button{min-width:64px}pre{white-space:pre-wrap;font-size:12px;color:var(--muted);max-height:420px;overflow:auto}
</style>
<main>
<header><h1>AI Passport 设置</h1><span id=conn class=pill>正在检查连接…</span></header>
<p class=lead>胸牌的设置保存在胸牌里，胸牌通过 USB 或蓝牙连着这台电脑时才能读取和保存。</p>
<nav><a href="#assistant" class=assistant hidden>电脑助手</a><a href="#menu">菜单</a><a href="#status">状态牌</a><a href="#countdown">倒数日</a><a href="#qr">二维码</a><a href="#mac">打开电脑程序</a><a href="#book">电子书</a><a href="#ximalaya">喜马拉雅</a><a href="#workbuddy">WorkBuddy</a><a href="#recordings">录音机</a><a href="#remote">模拟遥控</a><a href="#diag">诊断</a></nav>

<section id=assistant class=assistant hidden><h2>电脑助手</h2>
<div class=row><span id=aStatus class=pill>正在检查…</span></div><p id=aMessage class=hint></p><div id=aCode class=code hidden></div>
<h3>设备</h3><div class=row><select id=aDevices aria-label=胸牌 style="min-width:300px" onchange="pairButton()"></select><button id=aPair class=primary onclick="assist({action:'pair',mac:$('#aDevices').value})">配对</button></div>
<h3>配置备份</h3><p class=hint>把胸牌配对信息和这台电脑的助手选项导出为一个配置文件。刷固件或换电脑后导入即可恢复连接；文件里有配对密钥，请妥善保管。</p>
<div class=row><button onclick="exportConfig()">导出配置文件…</button><button onclick="$('#aConfig').click()">导入配置文件…</button><input type=file id=aConfig accept=".json,application/json" hidden onchange="importConfigFile(this)"><span id=aConfigResult class=out></span></div>
<h3>电脑功能</h3><div id=aFeatures></div>
<h3>选项</h3><label class=row><input type=checkbox id=aLogin onchange="assist({action:'login',on:this.checked})"> 开机后自动启动助手</label>
<label class=row><input type=checkbox id=aIp onchange="assist({action:'location',on:this.checked})"> 允许按 IP 定位城市（天气、空气质量）</label><p class=hint>会向 ipwho.is 发送这台电脑的公网 IP。不开也可以在胸牌上说城市名。</p>
<div class=actions><button onclick="assist({action:'ledger'})">记账表格</button><button onclick="assist({action:'health'})">健康表格</button><button id=aToggle onclick="assist({action:'toggle'})">暂停助手</button><button onclick="$('#aHelp').hidden=!$('#aHelp').hidden">使用说明</button><span id=aResult class=out></span></div>
<pre id=aHelp hidden></pre></section>

<section id=menu><h2>菜单自定义</h2><p class=muted>选择显示哪些功能、怎么分页和排序，保存后胸牌菜单马上更新。隐藏的功能仍可以用语音打开。</p><div id=menu-editor></div></section>

<section id=status><h2>状态牌文字</h2><p class=muted>显示在胸牌「状态牌」页，排在预设标签前面。最多 5 条，每条最多 12 个字，留空表示不用。</p>
<p class=hint>下面是胸牌上现有的文字，包括在胸牌上说的。直接改，或点「删除」，再保存。</p>
<div id=labels class=rows></div><div class=actions><button class=primary onclick="saveLabels()">保存到胸牌</button><button onclick="loadLabels()">重新读取</button><span id=labelResult class=out></span></div></section>

<section id=countdown><h2>倒数日</h2><p class=muted>最多 6 个日子，名称最多 8 个字。勾「每年」按周年倒数；勾「农历」时，日期里的月和日按农历算。没勾「每年」且已经过去的，显示「已经 N 天」。</p>
<div class=row><label>下班时间 <input id=offwork type=time value="18:00"></label><span class=hint>留空表示不显示下班倒计时</span></div>
<div id=events class=rows></div><div class=actions><button class=primary onclick="saveEvents()">保存到胸牌</button><button onclick="loadEvents()">重新读取</button><span id=eventResult class=out></span></div></section>

<section id=qr><h2>二维码</h2><p class=muted>最多 4 个。内容可以是网址、微信或支付宝收款码里的链接、任意文字，最多 300 字节（约 100 个汉字）。WiFi 二维码由胸牌按已连接的 WiFi 自动生成。</p>
<div id=codes class=rows></div><div class=actions><button class=primary onclick="saveCodes()">保存到胸牌</button><button onclick="loadCodes()">重新读取</button><span id=codeResult class=out></span></div></section>

<section id=mac><h2>打开电脑程序</h2><p class=muted>对胸牌说「你好小智」，等它开始听，再说「打开电脑的 xxx」（Mac 上也可以说「打开 Mac 的 xxx」）。这里设的口令优先，没设的按程序名自动找。胸牌自带的功能名（计算器、日历、天气…）仍打开胸牌上的，要开电脑上的请说「打开电脑的计算器」。最多 40 条，口令最多 12 个字。</p>
<div id=macRows class=rows></div><datalist id=macApps></datalist>
<div class=actions><button onclick="macRow()">＋ 添加一条</button><button class=primary onclick="saveMac()">保存</button><span id=macResult class=out></span></div>
<h3>胸牌最近听到的</h3><p class=hint>没打开对的程序，可以把听到的词设为口令。</p><div id=macHeard class=rows></div></section>

<section id=book><h2>电子书</h2><p class=muted>上传 txt（UTF-8、GBK 都行），胸牌「电子书」页就能读：上下键翻页，长按上键字变大、长按下键字变小（4 档，换字号后从同一处接着排）。整本书留在电脑上助手目录下的电子书文件夹里（换电脑时跟着助手文件夹一起带走，不用重新上传）；胸牌只放 2 MB（约 66 万字），每次胸牌连上电脑（USB 或蓝牙），先删掉早已读过的部分（留下最近读过的 64 KB 可以往回翻），再补上后面没读的，一直保持 2 MB。胸牌上读到哪里会记回电脑。文件保存在助手目录下的 <span id=bkFolder class=hint></span>。</p>
<div class=row><input type=file id=bkFile accept=".txt,text/plain"><button onclick="bkUpload()">上传并在胸牌上读</button><span id=bkResult class=out></span></div>
<p id=bkState class=hint></p>
<h3>书架</h3><div id=bkList class=rows></div></section>
<section id=ximalaya><h2>喜马拉雅账号 → 播客</h2><p class=muted>用喜马拉雅 App 扫码登录，把你订阅 / 已购的专辑导入胸牌「播客」，最多 12 个专辑，节目列表和断点续播都留在胸牌上。免费专辑由胸牌直接播；付费 / VIP 专辑会由这台电脑助手按你的账号权限取音频、转成胸牌能播的 MP3 再传给它（需要电脑开着，并与胸牌在同一个局域网）。</p>
<h3>① 登录喜马拉雅账号</h3>
<div class=row><span id=xmAccount class=pill>未登录</span><button id=xmLoginBtn onclick="xmLogin()">扫码登录</button><button onclick="xmLogout()">退出登录</button><span id=xmLoginState class=hint></span></div>
<div id=xmQrBox style="display:none"><img id=xmQr alt="喜马拉雅登录二维码" style="width:180px;height:180px;background:#fff;padding:6px;border-radius:8px"><p class=hint>打开喜马拉雅 App → 我的 → 扫一扫，扫描上面的二维码，在手机上点确认登录。</p></div>
<h3>② 找到你的专辑</h3><p class=hint>登录后直接读取「我的订阅 / 已购」；也可以粘贴专辑链接或按名称搜索。</p>
<div class=row><button class=primary onclick="xmFetch()">读取我的订阅 / 已购</button><span id=xmFetchState class=hint></span></div>
<div class=row><input id=xmLinks placeholder="粘贴专辑链接或 ID，多条用换行或空格分开" style="min-width:340px"><button onclick="xmParse()">解析链接</button></div>
<div class=row><input id=xmKw placeholder="按名称搜索专辑"><button onclick="xmSearch()">搜索</button></div>
<details><summary class=hint>改用网页 Cookie（高级）</summary><div class=row><input id=xmCookie type=password placeholder="已登录喜马拉雅网页的 Cookie（含 1&amp;_token）" style="min-width:340px"></div></details>
<p id=xmResult class=out></p>
<h3>③ 勾选要同步的节目（最多 12 个；已选 <span id=xmCount>0</span> 个）</h3><div id=xmList class=rows></div>
<div class=actions><button class=primary onclick="xmSync()">同步到胸牌播客</button><button onclick="xmLoad()">读取胸牌现有列表</button><span id=xmSyncResult class=out></span></div>
<h3>④ 付费 / VIP 转发（电脑助手）</h3><p class=hint>选中的付费专辑、以及手机上已购买 / 会员有效的节目，打开时由助手转成 64k MP3 并经局域网传给胸牌；第一次打开某一期要先下载转码（几分钟的节目约几秒）。电脑休眠、助手退出或换了网络后需重新「检测并下发」，并让 Windows 防火墙放行助手（首次弹窗点「允许」）。</p>
<div class=row><span id=xmProxy class=pill>检查中</span><button onclick="xmProxyPush()">检测并下发</button><span id=xmProxyState class=hint></span></div></section>
<section id=workbuddy><h2>WorkBuddy 控制台</h2><p class=muted>把胸牌当 WorkBuddy 的遥控器：在胸牌上看积分、会话和运行状态，直接在胸牌上审批命令、回答问题。胸牌需和这台电脑连在同一个 2.4GHz WiFi 上（在胸牌设置里配网，或在胸牌 WorkBuddy 主页面长按上键）。</p>
<div class=row><span id=wbStatus class=pill>正在检查…</span><span id=wbAddr class=hint></span></div>
<h3>胸牌连接</h3><p class=hint>留空会自动在局域网里找胸牌（UDP 广播，并扫本网段的 8266 端口）；知道胸牌 IP 时填上最稳。如果还在单独运行原版 WorkBuddy 控制台，请先关掉它。</p>
<div class=row><input id=wbHost placeholder="胸牌 IP，例如 192.168.1.23" style="min-width:220px" aria-label="胸牌 IP"><button class=primary onclick="wbSetHost()">保存并重连</button><button onclick="wbAction('rediscover')">重新发现</button><button id=wbPause onclick="wbPause()">暂停自动搜索</button><span id=wbScan class=hint></span></div>
<h3>积分</h3><div class=row><span id=wbCredit>—</span><button onclick="wbAction('login')">登录 WorkBuddy</button><span id=wbLogin class=hint></span></div>
<h3>会话与任务</h3><p class=hint>每 2 秒刷新；胸牌同步显示最近 3 条。</p><div id=wbSessions class=rows><span class=hint>暂无</span></div>
<h3>提示音与选项</h3>
<div class=row><label>提示音音量 <input id=wbBeep type=range min=0 max=100 step=1 style="width:160px;padding:0" aria-label="提示音音量" oninput="$('#wbBeepVal').textContent=this.value"></label><span id=wbBeepVal class=hint>100</span><button onclick="wbBeep(false)">应用</button><button onclick="wbBeep(true)">试听</button></div>
<label class=row><input type=checkbox id=wbAnswer onchange="wbAction('device-answer',{on:this.checked})"> 允许在胸牌上直接作答审批和提问</label>
<div class=row><button onclick="wbAction('test-approval')">测试审批页</button><button onclick="wbAction('start')">启动控制台</button><button onclick="wbAction('stop')">停止控制台</button><span id=wbResult class=out></span></div>
<h3>日志</h3><pre id=wbLogs style="max-height:240px">—</pre></section>
<section id=recordings><h2>录音机</h2><p class=muted>胸牌「录音机」页把麦克风原声优先经 WiFi、不可用时自动切蓝牙（或 USB）实时写进这台电脑，不经过语音识别：时长只受电脑硬盘限制（约 115 MB/小时），保持胸牌与电脑同一 WiFi（或蓝牙）并运行助手即可。文件保存在助手目录下的 <span id=recFolder class=hint></span>。</p>
<div class=row><span id=recNow class=pill>正在检查…</span><button onclick="recOpen()">打开录音文件夹</button><button onclick="recLoad()">刷新</button></div>
<p class=hint>列表每 3 秒刷新；点文件名可播放或下载 WAV。</p><div id=recList class=rows><span class=hint>还没有录音文件</span></div></section>
<section id=remote><h2>模拟遥控</h2><p class=muted>点一下等于按一下胸牌上对应的键，长按也一样。</p>
<div class="row remote"><button onclick="act('up')">上</button><button onclick="act('down')">下</button><button onclick="act('ok')">确认</button><button onclick="act('ap_on')">长按上</button><button onclick="act('settings')">长按下</button><button onclick="act('back')">长按确认</button><span id=actResult class=out></span></div></section>
<section id=diag><h2>诊断</h2><p class=muted>助手和胸牌之间的连接状态，每 2 秒刷新。遇到问题时复制下来发给开发者。</p>
<div class=row><button onclick="copyDiag()">复制诊断信息</button><span id=diagResult class=out></span></div><pre id=state>正在读取…</pre></section>
</main>
<script src="/i18n.js"></script><script src="/menu-editor.js"></script><script>
const $=s=>document.querySelector(s);
PassportMenu.mount($('#menu-editor'),'/api');
function say(out,text,kind=''){out.textContent=text;out.className='out '+kind}
const bytes=s=>new TextEncoder().encode(s).length,chars=s=>[...s].length;
async function post(path,body){const r=await fetch(path,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});let j={};try{j=await r.json()}catch(e){}if(!r.ok)throw new Error(j.error||('HTTP '+r.status));return j}
async function send(path,body,out){say(out,'正在保存…');try{await post(path,body);say(out,'✓ 已保存到胸牌','ok');return true}catch(e){say(out,'保存失败：请确认胸牌已连接后重试（'+e.message+'）','err');return false}}

// 状态牌 / 倒数日 / 二维码: read what the badge has, edit or delete rows, save the whole list back.
// Saving waits for a successful read, so a failed read can never wipe the badge with empty rows.
const loaded={};
function del(row,out){row.querySelectorAll('input:not([type=checkbox]),textarea').forEach(i=>i.value='');row.querySelectorAll('input[type=checkbox]').forEach(i=>i.checked=false);row.dispatchEvent(new Event('input',{bubbles:true}));}
function changed(box,out){box.oninput=()=>{if(loaded[box.id])say(out,'有修改，记得保存')}}
function delButton(row,out){const b=document.createElement('button');b.textContent='删除';b.onclick=()=>del(row,out);return b}
async function read(path,box,out,fill){say(out,'正在读取胸牌…');loaded[box.id]=false;try{const r=await fetch(path);const j=await r.json();if(!r.ok)throw new Error(j.error);fill(j);loaded[box.id]=true;say(out,'已读取胸牌上的内容')}catch(e){say(out,'读取失败：请确认胸牌已连接（固件需 0.5.28 及以上），再点「重新读取」','err')}}
function ready(box,out){if(loaded[box.id])return true;say(out,'还没读到胸牌上的内容，请先点「重新读取」','err');return false}

const box=$('#labels'),labelOut=$('#labelResult');changed(box,labelOut);
for(let i=0;i<5;i++){const row=document.createElement('div');row.className='row';const input=document.createElement('input');input.maxLength=12;input.placeholder='空位，可填新的';input.style.width='220px';input.setAttribute('aria-label','状态牌文字 '+(i+1));row.append(input,delButton(row,labelOut));box.append(row)}
const labelInputs=()=>[...box.querySelectorAll('input')];
function loadLabels(){return read('/api/status-labels',box,labelOut,j=>labelInputs().forEach((input,i)=>input.value=j.labels[i]||''))}
async function saveLabels(){if(!ready(box,labelOut))return;const labels=labelInputs().map(i=>i.value.trim()).filter(Boolean);if(labels.some(t=>chars(t)>12||bytes(t)>=40))return say(labelOut,'每条最多 12 个字','err');if(await send('/api/status-labels',{labels},labelOut))await loadLabels().then(()=>say(labelOut,'✓ 已保存到胸牌','ok'))}

const events=$('#events'),eventOut=$('#eventResult');changed(events,eventOut);$('#offwork').oninput=()=>{if(loaded.events)say(eventOut,'有修改，记得保存')};
for(let i=0;i<6;i++){const row=document.createElement('div');row.className='row';row.innerHTML='<input class=name maxlength=8 placeholder="例如：发工资" style="width:140px" aria-label="名称"><input class=date type=date min=1901-01-01 max=2099-12-31 aria-label="日期"><label><input class=yearly type=checkbox> 每年</label><label><input class=lunar type=checkbox> 农历</label>';row.append(delButton(row,eventOut));events.append(row)}
function loadEvents(){return read('/api/countdowns',events,eventOut,j=>{$('#offwork').value=j.offwork||'';[...events.children].forEach((r,i)=>{const e=j.events[i]||{};r.querySelector('.name').value=e.name||'';r.querySelector('.date').value=e.date||'';r.querySelector('.yearly').checked=!!e.yearly;r.querySelector('.lunar').checked=!!e.lunar})})}
async function saveEvents(){if(!ready(events,eventOut))return;const list=[...events.children].map(r=>({name:r.querySelector('.name').value.trim(),date:r.querySelector('.date').value,yearly:r.querySelector('.yearly').checked,lunar:r.querySelector('.lunar').checked})).filter(e=>e.name),offwork=$('#offwork').value;
 for(const e of list){if(!e.date)return say(eventOut,'「'+e.name+'」还没选日期','err');const y=+e.date.slice(0,4),d=+e.date.slice(8);if(y<1901||y>2099)return say(eventOut,'「'+e.name+'」的年份要在 1901–2099 之间','err');if(e.lunar&&d>30)return say(eventOut,'「'+e.name+'」是农历，日子最大 30','err')}
 if(await send('/api/countdowns',{events:list,offwork},eventOut))await loadEvents().then(()=>say(eventOut,'✓ 已保存到胸牌','ok'))}

const codes=$('#codes'),codeOut=$('#codeResult');changed(codes,codeOut);
for(let i=0;i<4;i++){const row=document.createElement('div');row.className='rows';row.innerHTML='<div class=row><input class=title maxlength=12 placeholder="标题，例如：我的名片" style="width:200px" aria-label="标题"><span class=count></span></div><textarea class=text rows=2 style="width:100%" placeholder="内容，例如：https://…" aria-label="内容"></textarea>';const t=row.querySelector('.text'),n=row.querySelector('.count');row.count=()=>{const b=bytes(t.value.trim());n.textContent=b+' / 300 字节';n.className='count'+(b>300?' err':'')};t.addEventListener('input',row.count);row.firstChild.append(delButton(row,codeOut));row.addEventListener('input',row.count);codes.append(row)}
function loadCodes(){return read('/api/qr-codes',codes,codeOut,j=>[...codes.children].forEach((r,i)=>{const c=j.codes[i]||{};r.querySelector('.text').value=c.text||'';r.querySelector('.title').value=c.text?c.title||'':'';r.count()}))}
async function saveCodes(){if(!ready(codes,codeOut))return;const list=[...codes.children].map(r=>({title:r.querySelector('.title').value.trim(),text:r.querySelector('.text').value.trim()})).filter(c=>c.text);if(list.some(c=>bytes(c.text)>300))return say(codeOut,'有内容超过 300 字节','err');if(await send('/api/qr-codes',{codes:list},codeOut))await loadCodes().then(()=>say(codeOut,'✓ 已保存到胸牌','ok'))}
loadLabels();loadEvents();loadCodes();

let macApps=[];const macRows=$('#macRows'),macOut=$('#macResult');
function macRow(word='',path=''){const row=document.createElement('div');row.className='row';row.innerHTML='<input class=word maxlength=12 placeholder="说的词，例如：浏览器" style="width:170px" aria-label="口令"> → <input class=app list=macApps placeholder="输入或选择程序" style="width:260px" aria-label="程序"> <button class=try>试一下</button><button class=del>删除</button> <span class=out></span>';
 row.querySelector('.word').value=word;const a=macApps.find(x=>x.path==path);row.querySelector('.app').value=a?a.label:'';
 row.querySelector('.del').onclick=()=>row.remove();
 row.querySelector('.try').onclick=async()=>{const note=row.lastElementChild,p=macPath(row);if(!p)return say(note,'请从列表里选程序','err');try{say(note,(await post('/api/mac-open',{path:p})).note,'ok')}catch(e){say(note,'失败：'+e.message,'err')}};
 macRows.append(row);return row}
function macPath(row){const v=row.querySelector('.app').value.trim(),a=macApps.find(x=>x.label==v);return a?a.path:''}
async function macLoad(){try{const r=await (await fetch('/api/mac-apps')).json();macApps=r.apps;$('#macApps').replaceChildren(...macApps.map(a=>{const o=document.createElement('option');o.value=a.label;return o}));
 macRows.replaceChildren();for(const [w,p] of Object.entries(r.aliases||{}))macRow(w,p);if(!macRows.children.length)macRow();
 const heard=$('#macHeard'),history=r.history||[];heard.replaceChildren(...history.slice().reverse().map(h=>{const d=document.createElement('div');d.className='row';const s=document.createElement('span');s.textContent='「'+h.heard+'」 → '+(h.app?(h.ok?h.app:h.app+'（打不开）'):'没找到');const b=document.createElement('button');b.textContent='设为口令';b.onclick=()=>macRow(h.heard).querySelector('.app').focus();d.append(s,b);return d}));
 if(!history.length)heard.innerHTML='<span class=hint>还没有</span>'}catch(e){say(macOut,'读取失败：'+e.message,'err')}}
async function saveMac(){const aliases={},rows=[...macRows.children];for(let i=0;i<rows.length;i++){const w=rows[i].querySelector('.word').value.trim(),p=macPath(rows[i]);if(!w&&!rows[i].querySelector('.app').value.trim())continue;if(!w)return say(macOut,'第 '+(i+1)+' 条没填口令','err');if(!p)return say(macOut,'第 '+(i+1)+' 条请从列表里选程序','err');if(w in aliases)return say(macOut,'口令「'+w+'」重复了','err');aliases[w]=p}
 try{await post('/api/mac-apps',{aliases});say(macOut,'✓ 已保存，马上生效','ok')}catch(e){say(macOut,'保存失败：'+e.message,'err')}}
macLoad();

async function bkLoad(){try{const r=await (await fetch('/api/books')).json();const now=r.books.find(x=>x.id==r.current);
 const pct=x=>(x.place*100/x.size).toFixed(1)+'%';
 if(r.folder)$('#bkFolder').textContent=r.folder;
 $('#bkState').textContent=!now?'还没选书':r.cached?('胸牌上存着全书的 '+r.cached[0]+'%–'+r.cached[1]+'%，读到 '+pct(now)+(r.error?' · 同步出错：'+r.error:'')):'等胸牌连上电脑后开始同步「'+now.title+'」'+(r.error?' · 同步出错：'+r.error:'');
 $('#bkList').replaceChildren(...r.books.map(x=>{const d=document.createElement('div');d.className='row';const s=document.createElement('span');s.textContent=(x.id==r.current?'▶ ':'')+x.title+' · 约 '+Math.max(1,Math.round(x.size/30000))+' 万字 · 读到 '+pct(x);
  const read=document.createElement('button');read.textContent='在胸牌上读';read.disabled=x.id==r.current;read.onclick=()=>bkAct('read',x.id);
  const del=document.createElement('button');del.textContent='删除';del.onclick=()=>{if(confirm('删除「'+x.title+'」？'))bkAct('delete',x.id)};d.append(s,read,del);return d}))}catch(e){say($('#bkResult'),'读取失败：'+e.message,'err')}}
async function bkAct(action,id){try{await post('/api/books',{action,id});bkLoad()}catch(e){say($('#bkResult'),'失败：'+e.message,'err')}}
async function bkUpload(){const f=$('#bkFile').files[0];if(!f)return say($('#bkResult'),'先选一个 txt 文件','err');say($('#bkResult'),'正在排版…');
 try{const r=await fetch('/api/books/upload?name='+encodeURIComponent(f.name),{method:'POST',headers:{'Content-Type':'application/octet-stream'},body:f});const j=await r.json();if(!r.ok)throw new Error(j.error||('HTTP '+r.status));
  say($('#bkResult'),'✓ 已加入，胸牌连上电脑后开始同步','ok');bkLoad()}catch(e){say($('#bkResult'),'上传失败：'+e.message,'err')}}
bkLoad();setInterval(()=>{if(location.hash=='#book')bkLoad()},3000);

// 喜马拉雅账号 → 胸牌播客：扫码登录、读取我的订阅/已购、搜索/链接解析、勾选后一次写入。
let xmItems=[],xmPicked=new Set(),xmTimer=null;
function xmDraw(){const list=$('#xmList');list.replaceChildren(...xmItems.map(x=>{const d=document.createElement('label');d.className='row';
 const box=document.createElement('input');box.type='checkbox';box.checked=xmPicked.has(x.id);
 box.onchange=()=>{if(box.checked){if(xmPicked.size>=12){box.checked=false;return say($('#xmSyncResult'),'最多选 12 个，请先取消一些','err')}xmPicked.add(x.id)}else xmPicked.delete(x.id);say($('#xmSyncResult'),'')};
 const s=document.createElement('span');s.textContent=(x.paid?'付费 / VIP · 经电脑助手转发 · ':'')+(x.src?x.src+' · ':'')+x.title+(x.by?' · '+x.by:'');
 d.append(box,s);return d}));$('#xmCount').textContent=xmPicked.size}
function xmSetAccount(j){const p=$('#xmAccount');if(j&&j.logged_in){p.textContent='已登录：'+(j.nick||'喜马拉雅用户');p.className='pill ok'}else{p.textContent='未登录';p.className='pill'}}
async function xmAccount(){try{xmSetAccount(await (await fetch('/api/ximalaya/account')).json())}catch(e){}}
async function xmLogin(){clearTimeout(xmTimer);say($('#xmLoginState'),'正在获取二维码…');$('#xmQrBox').style.display='none';
 try{const j=await post('/api/ximalaya/login/start',{});$('#xmQr').src='data:image/png;base64,'+j.img;$('#xmQrBox').style.display='';say($('#xmLoginState'),'请用喜马拉雅 App 扫码…');xmPoll(j.qr)}catch(e){say($('#xmLoginState'),e.message,'err')}}
async function xmPoll(qr){clearTimeout(xmTimer);try{const j=await post('/api/ximalaya/login/poll',{qr});
 if(j.state==='ok'){$('#xmQrBox').style.display='none';xmSetAccount({logged_in:true,nick:j.nick,uid:j.uid});say($('#xmLoginState'),'✓ 已登录：'+(j.nick||'喜马拉雅用户')+'，可以读取订阅了','ok');return}
 if(j.state==='expired'){say($('#xmLoginState'),'二维码已过期，请重新点「扫码登录」','err');return}
 say($('#xmLoginState'),j.state==='scanned'?'已扫码，请在手机上确认登录…':'等待扫码…')}catch(e){if(/过期|失效/.test(e.message)){say($('#xmLoginState'),e.message,'err');return}}
 xmTimer=setTimeout(()=>xmPoll(qr),2000)}
async function xmLogout(){clearTimeout(xmTimer);$('#xmQrBox').style.display='none';try{await post('/api/ximalaya/logout',{});xmSetAccount({});say($('#xmLoginState'),'已退出登录','ok')}catch(e){say($('#xmLoginState'),e.message,'err')}}
async function xmFetch(){const cookie=($('#xmCookie')&&$('#xmCookie').value.trim())||'';say($('#xmResult'),'正在读取订阅和已购…');
 try{const j=await post('/api/ximalaya/subscriptions',{cookie});xmAdd(j.items);say($('#xmResult'),'读到 '+j.items.length+' 个专辑（订阅 '+(j.subscribed||0)+' · 已购 '+(j.bought||0)+'），勾选后同步','ok')}catch(e){say($('#xmResult'),e.message,'err')}}
async function xmParse(){const text=$('#xmLinks').value.trim();if(!text)return say($('#xmResult'),'先粘贴专辑链接或 ID','err');
 say($('#xmResult'),'正在解析…');try{const j=await post('/api/ximalaya/parse',{text});xmAdd(j.items);say($('#xmResult'),'找到 '+j.items.length+' 个专辑，勾选后同步','ok')}catch(e){say($('#xmResult'),'解析失败：'+e.message,'err')}}
async function xmSearch(){const kw=$('#xmKw').value.trim();if(!kw)return say($('#xmResult'),'先输入专辑名称','err');
 say($('#xmResult'),'正在搜索…');try{const j=await post('/api/ximalaya/search',{kw});xmAdd(j.items);say($('#xmResult'),'找到 '+j.items.length+' 个结果','ok')}catch(e){say($('#xmResult'),'搜索失败：'+e.message,'err')}}
async function xmAdd(rows){for(const x of rows||[])if(!xmItems.some(i=>i.id==x.id))xmItems.push(x);xmDraw()}
async function xmLoad(){say($('#xmSyncResult'),'正在读取…');try{const j=await (await fetch('/api/ximalaya/list')).json();
 xmItems=(j.items||[]).map(x=>({id:x.id,title:x.n,paid:false}));xmPicked=new Set(xmItems.map(x=>x.id));xmDraw();say($('#xmSyncResult'),'已读取胸牌现有 '+xmItems.length+' 个节目','ok')}catch(e){say($('#xmSyncResult'),'读取失败：'+e.message,'err')}}
async function xmSync(){const items=xmItems.filter(x=>xmPicked.has(x.id));if(!items.length)return say($('#xmSyncResult'),'请先勾选专辑','err');
 say($('#xmSyncResult'),'正在同步…');try{const j=await post('/api/ximalaya/sync',{items});
 if(j.proxy_error)say($('#xmSyncResult'),'已写入胸牌；付费转发设置失败：'+j.proxy_error+'（免费节目不受影响）','err');
 else say($('#xmSyncResult'),'✓ 已写入胸牌'+(j.proxy?'，付费 / VIP 节目经电脑转播（'+j.proxy+'）':'')+'，打开「播客」即可看到','ok');xmProxyInfo()}catch(e){say($('#xmSyncResult'),'同步失败：'+e.message,'err')}}
function xmSetProxy(j){const p=$('#xmProxy');if(j&&j.running&&j.lan_ip){p.textContent='助手 '+j.lan_ip+':'+j.port;p.className='pill ok'}else if(j&&j.running){p.textContent='已监听，但没找到局域网地址';p.className='pill'}else{p.textContent='转发未启动';p.className='pill'}}
async function xmProxyInfo(){try{xmSetProxy(await (await fetch('/api/ximalaya/proxy-info')).json())}catch(e){}}
async function xmProxyPush(){say($('#xmProxyState'),'正在下发到胸牌…');try{const j=await post('/api/ximalaya/proxy',{});xmSetProxy(j);
 if(j.pushed)say($('#xmProxyState'),'✓ 胸牌已更新为 '+j.url+'，请确认电脑与胸牌在同一局域网，并允许防火墙放行端口 '+j.port,'ok');
 else say($('#xmProxyState'),'助手已就绪（'+j.url+'），但胸牌未连接：胸牌用数据线连电脑后再点一次，或同步播客列表时自动下发','err')}catch(e){say($('#xmProxyState'),e.message,'err');xmProxyInfo()}}
xmLoad();xmAccount();xmProxyInfo();

async function act(command){const out=$('#actResult');try{await post('/api/action',{command});say(out,'')}catch(e){say(out,'胸牌没有响应','err')}}
async function copyDiag(){try{await navigator.clipboard.writeText($('#state').textContent);say($('#diagResult'),'已复制')}catch(e){say($('#diagResult'),'复制失败，请手动选中复制','err')}}
// The badge connects after the page opened (or comes back): read the sections that could not be read yet.
let wasReady;
async function poll(){try{const s=await (await fetch('/api/state')).json(),c=$('#conn');const ready=!!s.link_ready;if(s.language===1)PassportI18n.start(true);
 if(ready&&wasReady===false){if(!loaded.labels)loadLabels();if(!loaded.events)loadEvents();if(!loaded.codes)loadCodes();if(!macApps.length)macLoad()}wasReady=ready;const via=s.transport=='usb'?'USB':s.transport=='ble'?'蓝牙':'';c.textContent=ready?'胸牌已连接 · '+via:'胸牌未连接'+(via?'（正在通过'+via+'连接）':'');c.className='pill '+(ready?'ok':'bad');$('#state').textContent=JSON.stringify(s,null,2)}catch(e){$('#conn').textContent='助手未响应';$('#conn').className='pill bad'}}
poll();setInterval(poll,2000);
// 电脑助手: pairing, the computer's features and options (the Windows assistant's only window; the Mac window has them too).
async function assist(body){const out=$('#aResult');try{await post('/api/assistant',body);say(out,'');assistant()}catch(e){say(out,e.message,'err');assistant()}}
async function exportConfig(){const out=$('#aConfigResult');say(out,'正在导出…');
 try{const j=await post('/api/assistant',{action:'export'});const d=new Date(),p=n=>String(n).padStart(2,'0');
  const a=document.createElement('a');a.href=URL.createObjectURL(new Blob([JSON.stringify(j.config,null,2)+'\n'],{type:'application/json'}));
  a.download='AI-Passport-config-'+d.getFullYear()+p(d.getMonth()+1)+p(d.getDate())+'-'+p(d.getHours())+p(d.getMinutes())+'.json';
  document.body.append(a);a.click();a.remove();setTimeout(()=>URL.revokeObjectURL(a.href),5000);say(out,'✓ 已导出配置文件','ok')}catch(e){say(out,'导出失败：'+e.message,'err')}}
async function importConfigFile(input){const file=input.files[0];input.value='';if(!file)return;const out=$('#aConfigResult');let config;try{config=JSON.parse(await file.text())}catch(e){return say(out,'配置文件无效','err')}
 const ask='导入配置会替换当前的配对信息和助手选项，并重新连接胸牌。继续吗？';if(!confirm(window.PassportI18n?PassportI18n.tx(ask):ask))return;
 say(out,'正在导入…');try{await post('/api/assistant',{action:'import',config});say(out,'✓ 已导入配置','ok');assistant()}catch(e){say(out,'导入失败：'+e.message,'err');assistant()}}
let aShown='';
function pairButton(){const o=$('#aDevices').selectedOptions[0],b=$('#aPair');b.disabled=!(o&&o.dataset.port);b.textContent=o&&o.dataset.paired?(o.dataset.port?'重新配对':'已配对'):'配对'}
async function assistant(){try{const s=await (await fetch('/api/assistant')).json();if(!s.status)return;
 document.querySelectorAll('.assistant').forEach(e=>e.hidden=false);const c=$('#aStatus');c.textContent=s.status;c.className='pill '+(s.connected?'ok':'bad');
 $('#aMessage').textContent=s.code?'核对胸牌屏幕上的配对码，一致就在胸牌上按确认。':s.error;$('#aCode').textContent=[...s.code].join(' ');$('#aCode').hidden=!s.code;
 const list=JSON.stringify(s.devices);if(list!=aShown){aShown=list;const keep=$('#aDevices').value;$('#aDevices').replaceChildren(...(s.devices.length?s.devices:[{}]).map(d=>{const o=document.createElement('option');o.value=d.mac||'';o.textContent=d.mac?d.mac.toUpperCase()+' · '+d.transport+(d.paired?' · 已配对':''):'未发现胸牌，请用 USB 线连接';o.dataset.port=d.port?1:'';o.dataset.paired=d.paired?1:'';o.selected=d.mac==keep;return o}))}
 pairButton();
 $('#aFeatures').replaceChildren(...s.features.map(([name,ok,text])=>{const d=document.createElement('div');d.className='feat';d.innerHTML='<span></span><b></b><span class=hint></span>';d.children[0].textContent=ok===true?'✅':ok===false?'⚠️':'○';d.children[1].textContent=name;d.children[2].textContent=text;return d}));
 $('#aLogin').checked=s.login;$('#aIp').checked=s.ip_location;$('#aToggle').textContent=s.enabled?'暂停助手':'恢复助手';$('#aHelp').textContent=s.help}
 catch(e){$('#aStatus').textContent='助手没有响应';$('#aStatus').className='pill bad'}}
assistant();setInterval(assistant,2000);
// WorkBuddy 控制台: the embedded WorkBuddy companion console (passport_workbuddy_bridge), talking to the badge over WiFi.
let wbHostShown=null,wbLogShown='',wbSessionsShown='';
function wbState(j){const c=$('#wbStatus'),a=$('#wbAddr');
 if(!j||j.available===false){c.textContent='WorkBuddy 控制台不可用';c.className='pill bad';a.textContent=(j&&j.error)||'';return}
 let text,cls='bad';
 if(!j.running)text='控制台未运行';
 else if(j.connected){text='已连接胸牌';cls='ok'}
 else if(j.search_paused)text='已暂停自动搜索';
 else if(j.scanning)text='正在搜索胸牌…';
 else if(j.rescan_remaining>0)text='未找到胸牌，'+Math.ceil(j.rescan_remaining)+' 秒后重试';
 else text='正在连接…';
 c.textContent=text;c.className='pill '+cls;a.textContent=j.connected&&j.address?j.address:'';
 if(document.activeElement!==$('#wbHost')&&(j.wifi_host||'')!==wbHostShown){wbHostShown=j.wifi_host||'';$('#wbHost').value=wbHostShown}
 $('#wbPause').textContent=j.search_paused?'恢复自动搜索':'暂停自动搜索';$('#wbPause').dataset.on=j.search_paused?'1':'';
 $('#wbScan').textContent=j.scanning?('已扫 '+(j.scan_elapsed||0)+' / '+(j.scan_total||5)+' 秒'):(j.rescan_remaining>0?('重试倒计时 '+Math.ceil(j.rescan_remaining)+' 秒'):'');
 const cr=$('#wbCredit');
 if(j.credit&&typeof j.credit.remain==='number'){cr.textContent='剩余 '+Math.round(j.credit.remain)+' / 总额 '+Math.round(j.credit.total)+' 积分';cr.className=''}
 else{cr.textContent=j.credit_reason?('积分不可用：'+j.credit_reason):'积分未获取';cr.className='hint'}
 $('#wbLogin').textContent=j.login_msg||'';
 $('#wbBeep').value=j.beep_vol;$('#wbBeepVal').textContent=j.beep_vol;
 $('#wbAnswer').checked=!!j.device_answer;
 const list=j.sessions||[],key=JSON.stringify(list);
 if(key!==wbSessionsShown){wbSessionsShown=key;const box=$('#wbSessions');if(!list.length)box.innerHTML='<span class=hint>暂无会话</span>';
  else box.replaceChildren(...list.slice(0,8).map(t=>{const d=document.createElement('div');d.className='row';d.textContent=(t.name||t.model||'会话')+' · '+(t.state||'')+(t.credit?' · '+t.credit+' 积分':'')+(t.msg?' · '+t.msg:'');return d}))}
 const logs=(j.logs||[]).join('\n');if(logs!==wbLogShown){wbLogShown=logs;$('#wbLogs').textContent=logs||'暂无日志';$('#wbLogs').scrollTop=$('#wbLogs').scrollHeight}}
async function wbRefresh(){try{const r=await fetch('/api/workbuddy');wbState(await r.json())}catch(e){$('#wbStatus').textContent='助手没有响应';$('#wbStatus').className='pill bad'}}
async function wbDo(body){const out=$('#wbResult');try{const j=await post('/api/workbuddy',body);if(j.ok===false)say(out,j.err||'未执行：请确认胸牌已连接、控制台正在运行','err');else if(j.sent===false)say(out,'音量已保存，胸牌未连接，连上后自动下发','ok');else say(out,'✓ 已执行','ok');wbRefresh()}catch(e){say(out,'失败：'+e.message,'err')}}
function wbAction(action,extra){return wbDo(Object.assign({action},extra||{}))}
function wbSetHost(){return wbDo({action:'set-host',host:$('#wbHost').value.trim()})}
function wbPause(){return wbDo({action:'search-pause',on:$('#wbPause').dataset.on!=='1'})}
function wbBeep(test){return wbDo({action:'beep',vol:+$('#wbBeep').value,test:test?1:0})}
wbRefresh();setInterval(wbRefresh,2000);
// Opened at #status etc. from the assistant window: the menu editor loads above and grows, so keep the section in view
// until loading settles or the user scrolls.
const target=location.hash&&document.getElementById(location.hash.slice(1));
if(target){const follow=new ResizeObserver(()=>target.scrollIntoView());follow.observe(document.body);const stop=()=>follow.disconnect();setTimeout(stop,6000);for(const e of ['wheel','touchstart','keydown','mousedown'])addEventListener(e,stop,{once:true})}
// 录音机: the badge's audio saved by the Assistant; lists saved WAV files and the recording under way.
function recDur(s){s=Math.max(0,Math.round(s));const h=Math.floor(s/3600),m=Math.floor(s/60)%60,x=s%60;return (h?h+':':'')+String(m).padStart(2,'0')+':'+String(x).padStart(2,'0')}
function recSize(n){return n>=1073741824?(n/1073741824).toFixed(2)+' GB':n>=1048576?(n/1048576).toFixed(1)+' MB':Math.round(n/1024)+' KB'}
async function recLoad(){try{const r=await fetch('/api/recordings');const j=await r.json();if(!r.ok)throw new Error(j.error||('HTTP '+r.status));
 const now=$('#recNow'),cur=j.current||{};
 if(cur.active){now.textContent='正在录音（'+(cur.transport||'蓝牙')+'） · '+cur.file+' · 已录 '+recDur(cur.seconds)+'（'+recSize(cur.bytes)+'）';now.className='pill bad'}
 else if(cur.file&&cur.state&&cur.state.indexOf('已保存')>=0){now.textContent='上次录音已保存 · '+cur.file;now.className='pill ok'}
 else{now.textContent=j.files.length?('共 '+j.files.length+' 个录音 · '+recDur(j.files.reduce((a,f)=>a+f.seconds,0))):'还没有录音';now.className='pill ok'}
 if(j.folder)$('#recFolder').textContent=j.folder;
 const box=$('#recList');box.replaceChildren();
 for(const f of j.files){const row=document.createElement('div');row.className='row';
  const a=document.createElement('a');a.href='/api/recordings/file?name='+encodeURIComponent(f.name);a.target='_blank';a.rel='noopener';a.textContent=f.name;a.style.color='var(--accent)';a.style.fontWeight='600';
  const meta=document.createElement('span');meta.className='hint';meta.textContent=recDur(f.seconds)+' · '+recSize(f.bytes)+' · '+new Date(f.at*1000).toLocaleString();
  const del=document.createElement('button');del.textContent='删除';del.onclick=()=>recDelete(f.name);
  row.append(a,meta,del);box.append(row)}
 if(!j.files.length)box.innerHTML='<span class=hint>还没有录音文件</span>'}catch(e){const now=$('#recNow');now.textContent='读取失败：'+e.message;now.className='pill bad'}}
async function recOpen(){try{await post('/api/recordings',{action:'open'})}catch(e){alert('打开失败：'+e.message)}}
async function recDelete(name){if(!confirm('删除 '+name+' ？删除后不能恢复。'))return;try{await post('/api/recordings',{action:'delete',name})}catch(e){alert('删除失败：'+e.message)}recLoad()}
recLoad();setInterval(recLoad,3000);
</script></html>'''
class Handler(BaseHTTPRequestHandler):
 def log_message(self,*args):pass
 def send(self,code,data,kind='application/json'):
  raw=data.encode() if isinstance(data,str) else json.dumps(data,ensure_ascii=False).encode();self.send_response(code);self.send_header('Content-Type',kind);self.send_header('Content-Length',str(len(raw)));self.send_header('Cache-Control','no-store');self.end_headers();self.wfile.write(raw)
 def send_file(self,path,kind,name):
  size=path.stat().st_size;self.send_response(200);self.send_header('Content-Type',kind);self.send_header('Content-Length',str(size));self.send_header('Content-Disposition',"inline; filename*=UTF-8''"+urllib.parse.quote(name));self.send_header('Cache-Control','no-store');self.end_headers()
  with open(path,'rb') as source:
   while True:
    chunk=source.read(262144)
    if not chunk:break
    try:self.wfile.write(chunk)
    except (BrokenPipeError,ConnectionResetError):break
 def do_GET(self):
  try:
   if self.headers.get('Host')!='127.0.0.1:%d'%UI_PORT:return self.send(403,{'error':'host'})
   if self.path=='/':return self.send(200,PAGE,'text/html;charset=utf-8')
   # English (the badge's 语言 setting, else the computer's): the translator, started at once when English.
   if self.path=='/i18n.js':
    import passport_i18n
    return self.send(200,(pathlib.Path(__file__).parent/'passport_i18n.js').read_text(encoding='utf-8')+('PassportI18n.start(true);\n' if passport_i18n.english() else ''),'application/javascript;charset=utf-8')
   if self.path=='/menu-editor.js':return self.send(200,(pathlib.Path(__file__).parent/'passport_menu.js').read_text(encoding='utf-8'), 'application/javascript;charset=utf-8')
   if self.path=='/api/assistant':return self.send(200,ASSISTANT.web_state() if ASSISTANT else {})
   if self.path=='/api/workbuddy':
    if not ASSISTANT:return self.send(503,{'available':False,'error':'助手未启动'})
    return self.send(200,ASSISTANT.workbuddy_state())
   if self.path=='/api/ximalaya/account':
    import passport_ximalaya
    return self.send(200,passport_ximalaya.account())
   if self.path=='/api/recordings':
    import passport_recorder
    folder=passport_recorder.recordings_dir();current=None
    if DEVICE is not None:
     rec=getattr(DEVICE.services,'recorder',None)
     if rec is not None:current={'active':rec.writer is not None,'file':rec.writer.path.name if rec.writer else (rec.last['name'] if rec.last else ''),'seconds':round(rec.current_seconds(),1),'bytes':rec.writer.data_bytes if rec.writer else 0,'state':rec.state,'transport':rec.stats.get('transport','BLE')}
    return self.send(200,{'folder':str(folder),'current':current,'files':passport_recorder.list_recordings(folder)})
   if self.path.startswith('/api/recordings/file?'):
    import passport_recorder
    name=urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get('name',[''])[0]
    try:path=passport_recorder.safe_recording(name)
    except ValueError:return self.send(400,{'error':'name'})
    except FileNotFoundError:return self.send(404,{'error':'not found'})
    return self.send_file(path,'audio/wav',name)
   if DEVICE is None:return self.send(503,{'error':'胸牌未连接'})
   if self.path=='/api/menu' or self.path in {f'/api/menu/catalog?group={i}' for i in range(6)}:return self.send(200,DEVICE.request(self.path[4:]))
   if self.path=='/api/state':return self.send(200,DEVICE.snapshot())
   if self.path=='/api/services':return self.send(200,DEVICE.services.snapshot())
   if self.path=='/api/assistant-permissions':
    reader=getattr(DEVICE,'assistant_permissions',None)
    return self.send(200,reader() if reader else {})
   if self.path=='/api/link-state':return self.send(200,DEVICE.radio.rpc('diagnostics'))
   if self.path=='/api/worker-state':
    import sys,traceback
    return self.send(200,[[{'file':pathlib.Path(f.filename).name,'line':f.lineno,'function':f.name} for f in traceback.extract_stack(frame)] for frame in sys._current_frames().values()])
   if self.path=='/api/app-state':return self.send(200,DEVICE.request('/app_state'))
   if self.path=='/api/device-info':return self.send(200,DEVICE.request('/wifi/status'))
   if self.path=='/api/mac-apps':return self.send(200,DEVICE.services.mac_config())
   if self.path=='/api/ai':return self.send(200,DEVICE.services.ai.web())
   if self.path=='/api/books':return self.send(200,DEVICE.services.books.state())
   if self.path=='/api/ximalaya/list':return self.send(200,{'items':DEVICE.request('/podcast/list').get('items',[]) if DEVICE else []})
   # What the badge has saved now (0.5.28+), so the page edits that instead of a stale browser copy.
   if self.path=='/api/status-labels':return self.send(200,DEVICE.request('/content/status'))
   if self.path=='/api/countdowns':return self.send(200,DEVICE.request('/content/countdowns'))
   if self.path=='/api/qr-codes':return self.send(200,{'codes':[DEVICE.request('/content/qr?index=%d'%i) for i in range(4)]})
   return self.send(404,{'error':'not found'})
  except Exception as error:return self.send(500,{'error':access_help(error) or (str(error) if self.path.startswith('/api/menu') else type(error).__name__)})
 def do_POST(self):
  try:
   if self.headers.get('Host')!='127.0.0.1:%d'%UI_PORT:return self.send(403,{'error':'host'})
   origin=self.headers.get('Origin');allowed='http://127.0.0.1:%d'%UI_PORT
   if origin and origin!=allowed: return self.send(403,{'error':'origin'})
   # 电子书: the txt itself, up to 32 MB (a whole novel); the name rides in the query.
   if self.path.startswith('/api/books/upload?'):
    size=int(self.headers.get('Content-Length','0'))
    if DEVICE is None:return self.send(503,{'error':'胸牌未连接'})
    if self.headers.get('Content-Type','').split(';')[0]!='application/octet-stream' or not 0<size<=32<<20:return self.send(400,{'error':'文件太大或为空'})
    name=urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get('name',['未命名.txt'])[0]
    try:return self.send(200,DEVICE.services.books.add(name,self.rfile.read(size)))
    except ValueError as error:return self.send(400,{'error':str(error)})
   if self.headers.get('Content-Type','').split(';')[0]!='application/json':return self.send(415,{'error':'content type'})
   size=int(self.headers.get('Content-Length','0'))
   if size<=0 or size>16384:raise ValueError('invalid size')
   data=json.loads(self.rfile.read(size))
   if self.path=='/api/recordings':
    import passport_recorder
    try:
     action=data.get('action')
     if action=='open':return self.send(200,passport_recorder.open_folder())
     if action=='delete':return self.send(200,passport_recorder.remove(data.get('name')))
     raise ValueError('unknown action')
    except (OSError,ValueError) as error:return self.send(400,{'error':str(error) or type(error).__name__})
   if self.path=='/api/assistant' and ASSISTANT:return self.send(200,ASSISTANT.web_action(data))
   if self.path=='/api/workbuddy':
    if not ASSISTANT:return self.send(503,{'error':'助手未启动'})
    return self.send(200,ASSISTANT.workbuddy_action(data))
   if self.path.startswith('/api/ximalaya/'):
    import passport_ximalaya
    try:
     if self.path=='/api/ximalaya/login/start':result=passport_ximalaya.login_start()
     elif self.path=='/api/ximalaya/login/poll':result=passport_ximalaya.login_poll(data.get('qr',''))
     elif self.path=='/api/ximalaya/logout':result=passport_ximalaya.logout()
     elif self.path=='/api/ximalaya/parse':result={'items':[passport_ximalaya.album_info(i) for i in passport_ximalaya.parse_ids(data.get('text',''))[:12]]}
     elif self.path=='/api/ximalaya/search':result={'items':passport_ximalaya.search(data.get('kw',''))}
     elif self.path=='/api/ximalaya/subscriptions':result=passport_ximalaya.subscriptions(data.get('cookie',''))
     elif self.path=='/api/ximalaya/sync':result=passport_ximalaya.sync(DEVICE,data.get('items'))
     else:return self.send(404,{'error':'not found'})
    except (OSError,ValueError) as error:return self.send(400,{'error':str(error) or type(error).__name__})
    return self.send(200,result)
   if DEVICE is None:return self.send(503,{'error':'胸牌未连接'})
   if self.path=='/api/action':
    # Like the real keys: long Up/Down do nothing on Home (the raw commands would open the hotspot / settings).
    result=0 if data['command'] in ('ap_on','settings') and DEVICE.state.get('app')==0 else DEVICE.command(data['command'])
   elif self.path=='/api/menu':result=DEVICE.menu(data)
   elif self.path=='/api/native':result=DEVICE.native(data)
   elif self.path=='/api/status-labels':result=DEVICE.status_labels(data['labels'])
   elif self.path=='/api/countdowns':result=DEVICE.countdowns(data['events'],data['offwork'])
   elif self.path=='/api/qr-codes':result=DEVICE.qr_codes(data['codes'])
   elif self.path=='/api/mac-apps':result=DEVICE.services.set_mac_aliases(data['aliases'])
   elif self.path=='/api/books':result=(DEVICE.services.books.choose if data['action']=='read' else DEVICE.services.books.remove)(int(data['id']))
   elif self.path=='/api/ai-go':result={'note':DEVICE.services.ai.open(str(data['tool']),str(data['id']))}
   elif self.path=='/api/mac-open':result={'note':DEVICE.services.mac.open_path(data['path'])}
   else:return self.send(404,{'error':'not found'})
   return self.send(200,result)
  except ValueError as error:return self.send(400 if self.path in ('/api/assistant','/api/workbuddy') else 500,{'error':str(error) if self.path in ('/api/menu','/api/assistant','/api/workbuddy') else 'ValueError'})
  except Exception as error:return self.send(500,{'error':access_help(error) or (str(error) if self.path in ('/api/menu','/api/workbuddy') else type(error).__name__)})
if __name__=='__main__':
 DEVICE=Device();SERVER=ThreadingHTTPServer(('127.0.0.1',UI_PORT),Handler)
 print('PHYSICAL_PASSPORT_READY http://127.0.0.1:%d'%UI_PORT,flush=True)
 def stop(*_):threading.Thread(target=SERVER.shutdown,daemon=True).start()
 signal.signal(signal.SIGTERM,stop);signal.signal(signal.SIGINT,stop)
 try:SERVER.serve_forever()
 finally:DEVICE.close();SERVER.server_close()
