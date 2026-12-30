"""The Windows assistant's own paths, checked on any system: key plans, COM serials, the serial bridge (a pty stands
in for the COM port), the web page's 电脑助手 API without a badge, and Start-menu programs."""
import importlib.util
import json
import os
import subprocess
import sys
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'scripts'))
import passport_windows as win  # noqa: E402
import passport_mac_open as opener  # noqa: E402

# Stands in for passport-ppp --port N: accepts one connection and echoes it.
ECHO = '''import socket,sys
server=socket.socket();server.bind(("127.0.0.1",int(sys.argv[sys.argv.index("--port")+1])));server.listen(1)
connection,_=server.accept()
while data:=connection.recv(4096):connection.sendall(data)'''


class KeyPlanTest(unittest.TestCase):
    def test_actions(self):
        self.assertEqual(win.plan('paste'), [(win.CONTROL, win.V)])
        self.assertEqual(win.plan('enter'), [(win.RETURN,)])
        self.assertEqual(win.plan('delete_line'), [(win.END,), (win.SHIFT, win.HOME), (win.BACK,)])
        self.assertEqual(win.plan('delete_line', terminal=True), [(win.ESCAPE,)])
        self.assertEqual(win.plan('enter', terminal=True), [(win.RETURN,)])


class SerialTest(unittest.TestCase):
    def test_com_port_serials_in_any_format(self):
        import passport_assistant as app
        port = lambda serial, pid=0x1001: SimpleNamespace(vid=0x303a, pid=pid, serial_number=serial, device='COM7')
        found = app.devices([port('34:85:18:AA:BB:CC'), port('348518AABBCD'), port('34-85-18-aa-bb-ce'), port('3485'), port('348518AABBCF', 0x1002)])
        self.assertEqual([d['mac'] for d in found], ['34:85:18:aa:bb:cc', '34:85:18:aa:bb:cd', '34:85:18:aa:bb:ce'])

    @unittest.skipIf(sys.platform == 'win32', 'needs a pty')
    def test_bridge_copies_both_ways_and_ends_with_the_gateway(self):
        import pty
        from passport_computer_link import SerialBridge
        master, slave = pty.openpty()
        import tty;tty.setraw(slave)
        with open(os.devnull, 'w') as log:
            bridge = SerialBridge([sys.executable, '-c', ECHO], os.ttyname(slave), log)
        try:
            os.write(master, b'\x7e\xff\x03hello\x7e')
            received = b''; until = time.monotonic() + 5
            while len(received) < 9 and time.monotonic() < until: received += os.read(master, 64)
            self.assertEqual(received, b'\x7e\xff\x03hello\x7e')
            time.sleep(1.5)  # an idle link (no PPP frames for over a second) must not end the bridge
            self.assertIsNone(bridge.poll())
            bridge.process.kill(); bridge.process.wait()
            until = time.monotonic() + 5
            while bridge.poll() is None and time.monotonic() < until: time.sleep(.05)
            self.assertIsNotNone(bridge.poll(), 'gateway gone: the bridge reports it so the device restarts it')
            self.assertFalse(bridge.serial.is_open)
        finally:
            bridge.terminate(); os.close(master); os.close(slave)

    def test_bonded_badge_by_address(self):
        # A bonded badge stops advertising on Windows: reached by its Bluetooth address, MAC + 2 (carry included).
        import passport_device
        badge = passport_device.bonded_passport('AI-Passport-4C11AE31B9FF')
        self.assertEqual((badge.address, badge.details.adv.bluetooth_address), ('4C:11:AE:31:BA:01', 0x4c11ae31ba01))

    def test_bluetooth_pairs_first_repairs_a_stale_bond_once_and_ignores_old_clients(self):
        import passport_device

        class Client:
            made, unpaired, failing = [], 0, 0
            def __init__(self, device, services=None, disconnected_callback=None, **options):
                self.options, self.callback, self.is_connected = options, disconnected_callback, False; Client.made.append(self)
            async def connect(self): self.is_connected = True
            async def read_gatt_char(self, uuid):
                if Client.failing: raise OSError('characteristic not found')
            async def disconnect(self):
                self.is_connected = False
                if self.callback: self.callback(self)
            async def unpair(self): Client.unpaired += 1; Client.failing -= 1

        with patch.dict(sys.modules, {'bleak': SimpleNamespace(BleakClient=Client, BleakScanner=None)}), patch.object(passport_device.sys, 'platform', 'win32'):
            radio = passport_device.Radio('4C:11:AE:31:B9:FF'); radio.device = object()
            try:
                Client.failing = 1  # a bond Windows kept but the badge lost: unpaired once, then paired afresh
                radio.rpc('connect')
                self.assertEqual((Client.unpaired, len(Client.made)), (1, 3))
                self.assertEqual(Client.made[0].options, {'pair': True, 'winrt': {'use_cached_services': False}, 'timeout': 20})
                old = radio.client; old.is_connected = False
                Client.failing = 2  # still refused after the fresh pairing: a clear error, unpaired only once
                with self.assertRaisesRegex(RuntimeError, '删除 AI-Passport-4C11AE31B9FF'): radio.rpc('connect')
                self.assertEqual(Client.unpaired, 2)
                self.assertIsNone(radio.client)
                Client.failing = 0; radio.device = object(); radio.rpc('connect')
                old.callback(old)  # a late callback from the replaced client
                self.assertEqual(radio.rpc('voice_events')['result']['events'], [])
            finally:
                radio.loop.call_soon_threadsafe(radio.loop.stop); radio.thread.join(2)

    def test_mac_flags_a_bond_the_badge_lost_until_a_link_works(self):
        import passport_device

        class Client:
            error = None
            def __init__(self, device, services=None, disconnected_callback=None, **options): self.is_connected = False
            async def connect(self): self.is_connected = True
            async def read_gatt_char(self, uuid):
                if Client.error: raise Client.error
            async def disconnect(self): self.is_connected = False

        with patch.dict(sys.modules, {'bleak': SimpleNamespace(BleakClient=Client, BleakScanner=None)}), patch.object(passport_device.sys, 'platform', 'darwin'):
            radio = passport_device.Radio('4C:11:AE:31:B9:FF')
            try:
                Client.error = OSError('Failed to read characteristic 12: Error Domain=CBATTErrorDomain Code=15 "Encryption is insufficient."')
                radio.device = object()
                with self.assertRaises(OSError): radio.rpc('connect')
                self.assertTrue(radio.stale_bond)
                Client.error = None; radio.device = object(); radio.rpc('connect')
                self.assertFalse(radio.stale_bond)
                radio.client.is_connected = False
                Client.error = TimeoutError(); radio.device = object()  # an ordinary failure is not a stale bond
                with self.assertRaises(TimeoutError): radio.rpc('connect')
                self.assertFalse(radio.stale_bond)
            finally:
                radio.loop.call_soon_threadsafe(radio.loop.stop); radio.thread.join(2)

    def test_windows_rssi_uses_badge_rpc_with_api_token(self):
        import passport_device
        from types import SimpleNamespace
        calls = []
        async def fake_request(client, identity, token, path, data=None):
            calls.append((identity, token, path, data))
            return {'rssi': -47}
        radio = passport_device.Radio('4C:11:AE:31:B9:FF', 'secret-token')
        radio.client = SimpleNamespace(is_connected=True)
        try:
            with patch.object(passport_device, 'ble_request', fake_request):
                self.assertEqual(radio.rpc('rssi'), {'ok': True, 'result': {'rssi': -47}})
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][1:], ('secret-token', '/rssi', None))
        finally:
            radio.loop.call_soon_threadsafe(radio.loop.stop); radio.thread.join(2)

    def test_windows_rssi_uses_badge_rpc_with_api_token(self):
        import passport_device
        from types import SimpleNamespace
        calls = []
        async def fake_request(client, identity, token, path, data=None):
            calls.append((identity, token, path, data))
            return {'rssi': -47}
        radio = passport_device.Radio('4C:11:AE:31:B9:FF', 'secret-token')
        radio.client = SimpleNamespace(is_connected=True)
        try:
            with patch.object(passport_device, 'ble_request', fake_request):
                self.assertEqual(radio.rpc('rssi'), {'ok': True, 'result': {'rssi': -47}})
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][1:], ('secret-token', '/rssi', None))
        finally:
            radio.loop.call_soon_threadsafe(radio.loop.stop); radio.thread.join(2)

    def test_gateway_command(self):
        from passport_computer_link import start_gateway
        with patch('passport_computer_link.subprocess.Popen') as popen:
            start_gateway('/dev/cu.usbmodem1', 18763, 19548, None, bridge=False)
        self.assertEqual(popen.call_args.args[0][1:], ['--forward', '18763', '--audio-forward', '19548', '--serial', '/dev/cu.usbmodem1'])
        with patch('passport_computer_link.SerialBridge') as bridge:
            start_gateway('COM7', 18763, 19548, None, bridge=True)
        self.assertEqual(bridge.call_args.args[1], 'COM7')


class AssistantPageTest(unittest.TestCase):
    def test_assistant_api_works_before_the_badge_connects(self):
        spec = importlib.util.spec_from_file_location('windows_device_under_test', ROOT/'scripts/passport_device.py')
        device = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {'passport_services': SimpleNamespace(Services=object), 'passport_device_cloud': SimpleNamespace(DeviceXiaoZhi=object)}):
            spec.loader.exec_module(device)
        assistant = Mock(web_state=Mock(return_value={'status': '还没配对'}), web_action=Mock(side_effect=[{'ok': True}, ValueError('没找到这台胸牌，请检查 USB 线')]))
        server = device.ThreadingHTTPServer(('127.0.0.1', 0), device.Handler); port = server.server_port
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        post = lambda path, body: urllib.request.urlopen(urllib.request.Request(base+path, data=json.dumps(body).encode(), headers={'Content-Type': 'application/json'}))
        with patch.object(device, 'ASSISTANT', assistant), patch.object(device, 'UI_PORT', port):
            thread.start(); base = f'http://127.0.0.1:{port}'
            try:
                with urllib.request.urlopen(base+'/api/assistant') as response: self.assertEqual(json.load(response), {'status': '还没配对'})
                with urllib.request.urlopen(base+'/') as response: self.assertIn('电脑助手'.encode(), response.read())
                with self.assertRaises(urllib.error.HTTPError) as offline: urllib.request.urlopen(base+'/api/state')
                self.assertEqual((offline.exception.code, json.load(offline.exception)), (503, {'error': '胸牌未连接'}))
                with post('/api/assistant', {'action': 'toggle'}) as response: self.assertEqual(json.load(response), {'ok': True})
                with self.assertRaises(urllib.error.HTTPError) as refused: post('/api/assistant', {'action': 'pair', 'mac': 'x'})
                self.assertEqual((refused.exception.code, json.load(refused.exception)['error']), (400, '没找到这台胸牌，请检查 USB 线'))
                with self.assertRaises(urllib.error.HTTPError) as foreign:
                    urllib.request.urlopen(urllib.request.Request(base+'/api/assistant', data=b'{}', headers={'Content-Type': 'application/json', 'Origin': 'https://example.org'}))
                self.assertEqual(foreign.exception.code, 403)
            finally: server.shutdown(); server.server_close(); thread.join(2)

    def test_web_actions(self):
        import passport_assistant as app
        import tempfile
        with tempfile.TemporaryDirectory() as folder:
            controller = app.Controller(folder)
            controller.web_action({'action': 'toggle'}); self.assertFalse(controller.enabled)
            controller.web_action({'action': 'location', 'on': True}); self.assertTrue(controller.ip_location_allowed())
            with self.assertRaisesRegex(ValueError, '配对文件无效'): controller.web_action({'action': 'import', 'config': {'mac': 'x'}})
            controller.web_action({'action': 'import', 'config': {'mac': '34:85:18:aa:bb:cc', 'api_token': 'a'*64, 'binary': '/bin/sh'}})
            self.assertEqual(json.loads(controller.path.read_text())['mac'], '34:85:18:aa:bb:cc')
            self.assertNotIn('binary', json.loads(controller.path.read_text()))
            with self.assertRaisesRegex(ValueError, '还没有记账记录'): controller.web_action({'action': 'ledger'})
            with self.assertRaisesRegex(ValueError, '未知操作'): controller.web_action({'action': 'rm'})
            state = controller.web_state()
            self.assertTrue(state['ip_location'] and state['paired'] and state['help'])
            self.assertEqual([row[0] for row in state['features']], ['语音输入'])


class StartMenuTest(unittest.TestCase):
    def test_start_apps_and_aliases_by_app_id(self):
        listing = [{'Name': '微信', 'AppID': r'{7C5A40EF-A0FB-4BFC-874A-C0F2E0B9FA8E}\Tencent\WeChat\WeChat.exe'},
                   {'Name': '计算器', 'AppID': 'Microsoft.WindowsCalculator_8wekyb3d8bbwe!App'},
                   {'Name': '卸载 微信', 'AppID': 'uninstall'}, {'Name': 'Google Chrome', 'AppID': 'Chrome'}]
        result = SimpleNamespace(stdout=json.dumps(listing, ensure_ascii=False).encode('utf-8-sig'))
        with patch.object(opener.subprocess, 'run', return_value=result):
            apps = opener.start_apps()
        self.assertEqual([a[1] for a in apps], ['微信', '计算器', 'Google Chrome'])
        self.assertEqual(opener.find('谷歌浏览器', apps)[0], 'Chrome')
        self.assertEqual(opener.find('浏览器', apps, {'浏览器': 'Microsoft.WindowsCalculator_8wekyb3d8bbwe!App'})[1], '计算器')
        launched = []
        mac = opener.MacOpener(launch=lambda path: launched.append(path) or True)
        with patch.object(opener, 'index', return_value=apps):
            self.assertTrue(mac.open('微信').endswith('打开 微信'))
        self.assertEqual(launched, [listing[0]['AppID']])


class WindowsPathTest(unittest.TestCase):
    def test_ai_sessions_skip_the_macos_process_scan(self):
        # ps -axo / lsof do not exist on Windows; raising there emptied AI 控制器's conversation rows.
        import passport_ai_sessions
        with patch.object(passport_ai_sessions.sys, 'platform', 'win32'), patch('passport_ai_sessions.subprocess.run') as run:
            self.assertEqual(passport_ai_sessions.AISessions.processes(None), [])
        run.assert_not_called()

    def test_guard_over_bluetooth_tells_the_badge_and_lets_go_out_of_range(self):
        import passport_guard, passport_services
        linked, pushed, held = [True], [], []
        services = passport_services.Services.__new__(passport_services.Services)
        services.settings, services.details, services.guard_context = {}, {}, (41, 7)
        services.stop = SimpleNamespace(wait=lambda seconds: len(held) >= 6)  # six rounds, without the seconds
        services.push = lambda state, context: pushed.append(state['guard']['phase'])
        radio = SimpleNamespace(rpc=lambda action: {'result': {'connected': linked[0]}})
        services.sim = SimpleNamespace(physical_device=True, transport='ble', radio=radio, snapshot=lambda: {'app': 41, 'generation': 7})
        def hold(wanted): held.append(wanted); linked[0] = len(held) < 3
        services.guard = passport_guard.Guard(services.guard_rssi, services.settings, None, lock=Mock(), idle=lambda: 0,
                                              awake=SimpleNamespace(hold=hold), locked=lambda: False)
        with patch.object(passport_services.sys, 'platform', 'win32'): services.guard_loop((41, 7))
        self.assertEqual(pushed, [passport_guard.USB])
        self.assertEqual(held[:6], [True] * 3 + [False] * 3)
        services.guard.lock.assert_not_called()

    def test_guard_over_bluetooth_prefers_badge_rssi_and_falls_back_to_link_state(self):
        import passport_guard, passport_services
        reading, connected, asked = [-58], [True], []
        def rpc(action):
            asked.append(action)
            if action == 'rssi':
                if reading[0] == 'error': raise ConnectionError('badge has no /rssi')
                return {'result': {'rssi': reading[0]}}
            return {'result': {'connected': connected[0]}}
        services = passport_services.Services.__new__(passport_services.Services)
        services.sim = SimpleNamespace(physical_device=True, transport='ble', radio=SimpleNamespace(rpc=rpc))
        with patch.object(passport_services.sys, 'platform', 'win32'):
            self.assertEqual(services.guard_rssi(), -58)
            self.assertEqual(asked, ['rssi'])  # real dBm from the badge, no status fallback
            guard = passport_guard.Guard(services.guard_rssi, {}, None, lock=Mock(), idle=lambda: 0,
                                         awake=SimpleNamespace(hold=Mock()), locked=lambda: False)
            self.assertEqual(guard.tick()['guard']['phase'], passport_guard.PRESENT)
            guard.lock.assert_not_called()
            reading[0] = None
            self.assertEqual(services.guard_rssi(), 'usb')
            connected[0] = False
            self.assertEqual(services.guard_rssi(), 'down')
            reading[0] = 'error'
            self.assertEqual(services.guard_rssi(), 'down')
            self.assertEqual(guard.tick()['guard']['phase'], passport_guard.WAITING)

    def pair(self, statuses):
        """pair_device against a badge that answers `statuses` in turn; returns the error text or None."""
        import tempfile
        import passport_assistant as app
        answers = iter(statuses)
        class Connection:
            def __init__(self, *a, **k): pass
            def request(self, method, *a, **k): self.method = method
            def getresponse(self):
                status = next(answers)
                body = json.dumps({'state': 'approved', 'mac': 'aa:bb:cc:dd:ee:ff', 'api_token': 'x'}).encode()
                return SimpleNamespace(status=status, read=lambda n: body)
            def close(self): pass
        controller = app.Controller.__new__(app.Controller)
        with tempfile.TemporaryDirectory() as folder:
            controller.directory = Path(folder); controller.path = Path(folder) / 'device.json'; controller.stop = threading.Event()
            gateway = SimpleNamespace(poll=lambda: None, terminate=lambda: None, wait=lambda t=None: 0)
            with patch.object(app, 'paired_port', return_value='COM7'), patch.object(app, 'start_gateway', return_value=gateway), \
                 patch.object(app.http.client, 'HTTPConnection', Connection), patch.object(app, 'save_config') as save, \
                 patch.object(controller.stop, 'wait', return_value=False):
                try: controller.pair_device('aa:bb:cc:dd:ee:ff', [])
                except ValueError as error: return str(error)
                save.assert_called_once()

    def test_pairing_retry_refused_as_busy_polls_the_first_request(self):
        # The first POST reached the badge but its reply was lost: the retry's 400 must not end pairing.
        self.assertIsNone(self.pair([400, 200]))

    def test_pairing_busy_with_an_earlier_attempt_says_so(self):
        self.assertIn('上一次配对', self.pair([400, 403]))
        self.assertEqual(self.pair([403]), '配对已取消或过期')


class DataFolderTest(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.temporary = tempfile.TemporaryDirectory(); self.folder = Path(self.temporary.name); self.addCleanup(self.temporary.cleanup)

    def test_windows_folders_are_made_without_a_mode(self):
        import passport_paths
        with patch.object(passport_paths, 'WINDOWS', True), patch.object(Path, 'mkdir') as mkdir, patch.object(Path, 'chmod') as chmod:
            passport_paths.private_folder(self.folder / 'new')
        mkdir.assert_called_once_with(parents=True, exist_ok=True); chmod.assert_not_called()

    @unittest.skipIf(sys.platform == 'win32', 'POSIX modes')
    def test_other_systems_keep_the_folder_private(self):
        import passport_paths
        self.assertEqual(passport_paths.private_folder(self.folder / 'a/b').stat().st_mode & 0o777, 0o700)

    @unittest.skipUnless(sys.platform == 'win32', 'Windows access lists')
    def test_repair_puts_the_inherited_access_list_back(self):
        import passport_paths
        def access(path): return subprocess.run(['icacls', str(path)], capture_output=True, text=True, errors='replace').stdout
        parent = self.folder / 'roaming'; parent.mkdir()  # stands in for AppData: the user's own entry is inherited
        subprocess.run(['icacls', str(parent), '/grant', os.environ['USERNAME'] + ':(OI)(CI)F'], check=True, capture_output=True)
        old = parent / 'AI Passport'; old.mkdir(mode=0o700); (old / '电子书').mkdir(); (old / '电子书/books.json').write_text('{}')
        user = '\\' + os.environ['USERNAME'].lower() + ':'
        for path in (old, old / '电子书', old / '电子书/books.json'): self.assertNotIn(user, access(path).lower(), path)
        self.assertTrue(passport_paths.repair_access(old))
        for path in (old, old / '电子书', old / '电子书/books.json'): self.assertIn(user, access(path).lower(), path)

    def test_refused_file_says_what_to_do(self):
        import passport_paths
        error = PermissionError(13, 'Permission denied', 'C:/AI Passport/电子书/1.txt')
        with patch.object(passport_paths, 'WINDOWS', True): text = passport_paths.access_help(error)
        self.assertIn('电子书/1.txt', text); self.assertIn('以管理员身份运行', text)
        self.assertIsNone(passport_paths.access_help(PermissionError('Mac keyboard event permission required')))
        self.assertIsNone(passport_paths.access_help(FileNotFoundError(2, 'x', 'y')))

    def test_an_unreadable_shelf_is_not_written_over(self):
        from passport_books import Books
        shelf = self.folder / 'books.json'; shelf.write_text('{"current":0,"books":{}}')
        with patch.object(Path, 'read_text', side_effect=PermissionError(13, 'Permission denied', str(shelf))): books = Books(self.folder)
        with self.assertRaises(PermissionError): books.add('a.txt', '正文'.encode())
        self.assertEqual([p.name for p in self.folder.iterdir()], ['books.json'])
        self.assertEqual(len(Books(self.folder).add('a.txt', '正文'.encode())['books']), 1)


if __name__ == '__main__':
    unittest.main()
