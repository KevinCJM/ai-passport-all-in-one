#!/usr/bin/env python3
"""WorkBuddy companion console embedded in AI Passport Assistant.

`passport_workbuddy.py` is the console daemon published alongside Play 513 (TCP 8266 / UDP 8267 for the badge,
the WorkBuddy status/credit/approval/question bridge and the local approval IPC on 48765). Badge voice upload is not
used: the badge firmware and this Assistant page omit voice. Here it runs inside
the Assistant process, so the single Assistant app is all that is needed: the badge's WorkBuddy page talks to it
over WiFi, while the USB/Bluetooth pages keep using the Assistant's own link.

State lives beside the Assistant's other data (workbuddy.json etc.); an existing ~/.workbuddy/wb-console.json from
the standalone console is copied in once. WorkBuddy login credentials stay in ~/.workbuddy/.aiwk_auth.json and are
never written to the Assistant's configuration backup."""
import json
import re
import threading
import time
from pathlib import Path

import passport_workbuddy as wb

HOST_RE = re.compile(r'^[0-9A-Za-z][0-9A-Za-z_.-]{0,63}$')
DEFAULT_PORT = 8266
JOB_KEYS = ('cwd', 'agent', 'model')


def _valid_host(value):
    host = str(value or '').strip()
    if host and not HOST_RE.fullmatch(host):
        raise ValueError('胸牌 IP 格式不正确')
    return host


def _port(cfg):
    try:
        port = int(cfg.get('wifi_port') or DEFAULT_PORT)
    except (TypeError, ValueError):
        port = DEFAULT_PORT
    return port if 1 <= port <= 65535 else DEFAULT_PORT


def validate_settings(data):
    """Check an imported configuration backup's workbuddy section before anything is written."""
    if not isinstance(data, dict):
        raise ValueError('配置文件无效')
    out = {}
    if 'wifi_host' in data:
        try:
            out['wifi_host'] = _valid_host(data['wifi_host'])
        except ValueError:
            raise ValueError('配置文件无效') from None
    if 'wifi_port' in data:
        port = data['wifi_port']
        if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
            raise ValueError('配置文件无效')
        out['wifi_port'] = port
    if 'beep_vol' in data:
        vol = data['beep_vol']
        if isinstance(vol, bool) or not isinstance(vol, (int, float)):
            raise ValueError('配置文件无效')
        out['beep_vol'] = wb.beep_vol_clamp(vol)
    # voice_mode / voice_wb_hold from older backups are ignored: voice was removed from the badge and this page.
    if 'device_answer' in data:
        if not isinstance(data['device_answer'], bool):
            raise ValueError('配置文件无效')
        out['device_answer'] = data['device_answer']
    if 'job' in data:
        job = data['job']
        if not isinstance(job, dict):
            raise ValueError('配置文件无效')
        clean = {}
        for key in JOB_KEYS:
            if key in job:
                if not isinstance(job[key], str) or len(job[key]) > 200:
                    raise ValueError('配置文件无效')
                clean[key] = job[key].strip()
        out['job'] = clean
    return out


class WorkBuddyBridge:
    def __init__(self, directory, start=False):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = self.directory / 'workbuddy.json'
        if not self.path.exists():
            legacy = Path.home() / '.workbuddy' / 'wb-console.json'
            try:
                if legacy.is_file():
                    old = json.loads(legacy.read_text(encoding='utf-8'))
                    if isinstance(old, dict):
                        self.path.write_text(json.dumps(old, ensure_ascii=False), encoding='utf-8')
            except (OSError, ValueError):
                pass
        self._activate()
        self.state = wb.AppState()
        self.daemon = wb.DaemonController(self.state, address=None, port=wb.IPC_PORT,
                                          credit_interval=wb.CREDIT_INTERVAL)
        self._lock = threading.Lock()
        if start:
            self.start()

    def _activate(self):
        """Point the vendored daemon at this Assistant's data folder (it reads module-level paths)."""
        wb.CONSOLE_CFG = str(self.path)
        wb.SKIP_FILE = str(self.directory / 'workbuddy-skip.json')
        wb.KNOWN_FILE = str(self.directory / 'workbuddy-known.json')
        wb.VOICE_DIR = str(self.directory / 'workbuddy-voice')

    # ---- lifecycle ----
    def start(self):
        with self._lock:
            self._activate()
            if self.daemon.is_alive():
                return False
            cfg = wb.console_cfg_load()
            if wb._link_mode_norm(cfg.get('link_mode')) != 'wifi':
                # The all-in-one badge receives WorkBuddy frames on its WiFi task (TCP 8266), not over BLE.
                cfg['link_mode'] = 'wifi'
                wb.console_cfg_save(cfg)
            return self.daemon.start()

    def stop(self):
        self._activate()
        return self.daemon.stop()

    def _bounce(self):
        """Restart the daemon in the background after its address/configuration changed."""
        def worker():
            self.daemon.stop()
            deadline = time.monotonic() + 20
            while self.daemon.is_alive() and time.monotonic() < deadline:
                time.sleep(0.1)
            self.state.set(connected=False, address='', scanning=False, scan_since=0.0,
                           rescan_since=0.0, rescan_total=0.0)
            self._activate()
            if not self.daemon.is_alive():
                self.daemon.start()
        threading.Thread(target=worker, daemon=True, name='wb-bounce').start()
        return True

    def close(self):
        self.daemon.stop()

    # ---- page state ----
    def snapshot(self):
        self._activate()
        snap = self.state.snapshot()
        cfg = wb.console_cfg_load()
        try:
            lines = self.state.log_bundle().get('lines', [])
        except Exception:
            lines = []
        snap.pop('voice_mode', None)
        snap.pop('voice_wb_hold', None)
        snap.update(available=True, running=bool(self.daemon.is_alive()), link_mode='wifi',
                    wifi_host=str(cfg.get('wifi_host') or ''), wifi_port=_port(cfg),
                    logs=lines[-40:])
        return snap

    def settings(self):
        """The configuration-backup section: connection and options, never WorkBuddy credentials."""
        self._activate()
        cfg = wb.console_cfg_load()
        return {'link_mode': 'wifi', 'wifi_host': str(cfg.get('wifi_host') or ''), 'wifi_port': _port(cfg),
                'beep_vol': wb.beep_vol_get(cfg),
                'device_answer': bool(cfg.get('device_answer', True)), 'job': wb.wb_job_cfg_get(cfg)}

    def apply_settings(self, clean):
        """Write validated settings from an imported backup; running daemon picks them up after a bounce."""
        self._activate()
        cfg = wb.console_cfg_load()
        cfg['link_mode'] = 'wifi'
        for key in ('wifi_host', 'wifi_port', 'device_answer'):
            if key in clean:
                cfg[key] = clean[key]
        if 'beep_vol' in clean:
            cfg['beep_vol'] = int(clean['beep_vol'])
        if 'job' in clean:
            for key, value in clean['job'].items():
                cfg['wb_job_' + key] = value
        if not wb.console_cfg_save(cfg):
            raise ValueError('配置文件无效')
        if self.daemon.is_alive():
            self._bounce()

    # ---- actions from the Assistant page ----
    def action(self, body):
        self._activate()
        action = str(body.get('action') or '')
        if action == 'login':
            if self.daemon.trigger_login():
                return {'ok': True}
            return {'ok': False, 'err': '登录已在进行中，请留意浏览器；或先启动控制台'}
        if action == 'start':
            return {'ok': True, 'running': bool(self.start() or self.daemon.is_alive())}
        if action == 'stop':
            self.stop()
            return {'ok': True}
        if action in ('set-host', 'rediscover'):
            host = '' if action == 'rediscover' else _valid_host(body.get('host', ''))
            self._activate()
            cfg = wb.console_cfg_load()
            cfg['link_mode'] = 'wifi'
            cfg['wifi_host'] = host
            if not wb.console_cfg_save(cfg):
                raise ValueError('保存配置失败')
            self._bounce()
            return {'ok': True, 'host': host}
        if action == 'beep':
            vol = wb.beep_vol_clamp(body.get('vol', wb.BEEP_VOL_DEFAULT))
            ok = self.daemon.set_beep_vol(vol, test=bool(body.get('test')))
            return {'ok': True, 'sent': bool(ok), 'vol': vol}
        if action == 'device-answer':
            return {'ok': bool(self.daemon.set_device_answer(bool(body.get('on')))), 'on': bool(body.get('on'))}
        if action == 'search-pause':
            on = bool(body.get('on'))
            self.state.set(search_paused=on)
            return {'ok': True, 'on': on}
        if action == 'test-approval':
            return {'ok': bool(self.daemon.send_test_approval())}
        raise ValueError('未知操作')
