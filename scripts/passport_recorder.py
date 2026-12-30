"""录音机: the badge's microphone over Bluetooth (or USB), decoded and written straight to WAV files on this computer.

Nothing is recognised and no audio is kept in memory: every ADPCM report from the badge (~19 ms of 16 kHz mono)
is decoded and appended to the recording file. Recording runs until the badge says stop or the link drops, so the
only limit is the disk: 16 kHz mono 16-bit WAV takes 32 KB/s, about 115 MB per hour."""
import json
import os
import socket
import struct
import sys
import threading
import time
from pathlib import Path

from passport_dictation import adpcm_block
from passport_paths import app_folder

RECORDER_APP = 57  # App::Recorder in the firmware (apps.hpp)
SAMPLE_RATE = 16000
BYTES_PER_SECOND = SAMPLE_RATE * 2
HEAD = 150  # bytes of text a device line holds
WIFI_UDP_PORT = 8267  # badge's existing WorkBuddy discovery
WIFI_TCP_PORT = 8268  # lightweight recording stream, opened only on the 录音机 page


def recordings_dir():
    """Recordings live in a 'recording' folder right next to the assistant, not hidden in AppData."""
    override = os.environ.get('PASSPORT_RECORDING_DIR')
    folder = Path(override) if override else app_folder() / 'recording'
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def wav_header(data_bytes=0):
    """A canonical 44-byte WAV header: PCM, mono, 16 kHz, 16-bit."""
    return struct.pack('<4sI4s4sIHHIIHH4sI', b'RIFF', 36 + data_bytes, b'WAVE', b'fmt ', 16, 1, 1,
                       SAMPLE_RATE, BYTES_PER_SECOND, 2, 16, b'data', data_bytes)


def duration_text(seconds):
    seconds = max(0, int(round(seconds)))
    hours, rest = divmod(seconds, 3600)
    minutes, sec = divmod(rest, 60)
    return '%d:%02d:%02d' % (hours, minutes, sec) if hours else '%02d:%02d' % (minutes, sec)


def size_text(size):
    if size >= 1 << 30:
        return '%.2f GB' % (size / (1 << 30))
    if size >= 1 << 20:
        return '%.1f MB' % (size / (1 << 20))
    return '%.0f KB' % (size / 1024)


def list_recordings(folder=None):
    """Saved WAV files, newest first. The length comes from the file size, so a file whose header was never
    updated (power cut) still shows its real duration."""
    folder = Path(folder) if folder else recordings_dir()
    rows = []
    for path in folder.glob('*.wav'):
        try:
            stat = path.stat()
        except OSError:
            continue
        if stat.st_size <= 44:
            continue
        rows.append({'name': path.name, 'seconds': (stat.st_size - 44) / BYTES_PER_SECOND,
                     'bytes': stat.st_size - 44, 'size': stat.st_size, 'at': stat.st_mtime})
    rows.sort(key=lambda row: row['at'], reverse=True)
    return rows


def safe_recording(name):
    """The path of a listed recording; anything with a path separator or another name is refused."""
    if not isinstance(name, str) or not name or name != os.path.basename(name) or not name.endswith('.wav') or name.startswith('.'):
        raise ValueError('invalid recording name')
    path = recordings_dir() / name
    if not path.is_file():
        raise FileNotFoundError(name)
    return path


def open_folder():
    folder = recordings_dir()
    if sys.platform == 'win32':
        os.startfile(str(folder))
    elif sys.platform == 'darwin':
        os.spawnlp(os.P_NOWAIT, 'open', 'open', str(folder))
    else:
        os.spawnlp(os.P_NOWAIT, 'xdg-open', 'xdg-open', str(folder))
    return {'path': str(folder)}


def remove(name):
    path = safe_recording(name)
    path.unlink()
    return {'removed': name}


def discover_badge(timeout=1.0):
    """Returns the badge's WiFi IP via its UDP 8267 discovery, or None when WiFi is unavailable."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(0.25)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    try:
        sock.sendto(b'{"wb":"discover"}', ('255.255.255.255', WIFI_UDP_PORT))
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            try:
                data, _ = sock.recvfrom(256)
            except socket.timeout:
                continue
            try:
                reply = json.loads(data.decode('utf-8', 'ignore'))
            except ValueError:
                continue
            if reply.get('wb') == 'device' and reply.get('ip'):
                return str(reply['ip'])
    except OSError:
        pass
    finally:
        sock.close()
    return None


class WifiReceiver:
    """Reads the badge's length-prefixed 176-byte audio reports from TCP 8268 and feeds them to Recorder."""

    def __init__(self, ip, on_frame, on_disconnect, port=WIFI_TCP_PORT):
        self.sock = socket.create_connection((ip, port), timeout=1.5)
        self.sock.settimeout(0.4)
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.on_frame = on_frame
        self.on_disconnect = on_disconnect
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def run(self):
        buf = bytearray()
        try:
            while not self.stop.is_set():
                try:
                    chunk = self.sock.recv(4096)
                except socket.timeout:
                    continue
                if not chunk:
                    break
                buf.extend(chunk)
                while len(buf) >= 2:
                    size = (buf[0] << 8) | buf[1]
                    if not 1 <= size <= 256:
                        raise ValueError('invalid WiFi audio frame')
                    if len(buf) < 2 + size:
                        break
                    frame = bytes(buf[2:2 + size])
                    del buf[:2 + size]
                    self.on_frame(frame)
        except (OSError, ValueError):
            pass
        finally:
            if not self.stop.is_set():
                try:
                    self.on_disconnect()
                except Exception:
                    pass
            self.close()

    def close(self):
        self.stop.set()
        try:
            self.sock.close()
        except OSError:
            pass
        if self.thread and self.thread is not threading.current_thread():
            self.thread.join(1)


class WavWriter:
    """Appends 16-bit PCM to a WAV file as it arrives. The header's size fields are refreshed about once a
    second and on close, so a recording interrupted by a power cut loses at most a second of header (and the
    listing takes the duration from the file size anyway)."""

    def __init__(self, folder=None, now=None):
        folder = Path(folder) if folder else recordings_dir()
        stamp = time.strftime('%Y%m%d-%H%M%S', time.localtime(now))
        base = '录音-' + stamp
        path = folder / (base + '.wav')
        serial = 2
        while True:
            try:
                self.file = open(path, 'xb')
                break
            except FileExistsError:
                path = folder / ('%s-%d.wav' % (base, serial))
                serial += 1
        self.path = path
        self.data_bytes = 0
        self.synced_at = 0.0
        self.file.write(wav_header(0))
        self.sync(force=True)

    @property
    def seconds(self):
        return self.data_bytes / BYTES_PER_SECOND

    def write(self, pcm):
        if self.file is None:
            raise ValueError('recording is closed')
        self.file.write(pcm)
        self.data_bytes += len(pcm)
        if time.monotonic() - self.synced_at >= 1.0:
            self.sync(force=True)

    def sync(self, force=False):
        if self.file is None:
            return
        if not force and time.monotonic() - self.synced_at < 1.0:
            return
        position = self.file.tell()
        self.file.seek(4)
        self.file.write(struct.pack('<I', 36 + self.data_bytes))
        self.file.seek(40)
        self.file.write(struct.pack('<I', self.data_bytes))
        self.file.seek(position)
        self.file.flush()
        try:
            os.fsync(self.file.fileno())
        except OSError:
            pass
        self.synced_at = time.monotonic()

    def close(self):
        if self.file is None:
            return
        try:
            self.sync(force=True)
        except OSError:
            pass
        try:
            self.file.close()
        finally:
            self.file = None


class Recorder:
    """Receives the badge's audio reports (the same BLE/USB stream 语音输入 uses) and writes them to WAV files.

    The badge never stops by itself: 确认 starts, 确认 ends and saves, 长按确认 (Back) ends and saves, and a
    dropped link saves what was received. One Recorder serves the 录音机 page while it is on screen."""

    def __init__(self, services, directory=None):
        self.services = services
        self.directory = Path(directory) if directory else None
        self.stop = threading.Event()
        self.thread = None
        self.wifi = None
        self.wifi_stop = threading.Event()
        self.wifi_thread = None
        self.report_lock = threading.Lock()  # BLE polling and the WiFi receiver deliver reports on two threads
        self.context = None
        self.session = None
        self.expected = None
        self.encoding = 1
        self.writer = None
        self.started_at = None
        self.last = None
        self.value = 'ready'
        self.state = '未连接'
        self.stats = {'state': '未连接', 'transport': '蓝牙', 'pcm_bytes': 0, 'sequence_errors': 0, 'sessions': 0,
                      'saved': 0, 'gaps': 0, 'bad_reports': 0, 'last_file': '', 'last_seconds': 0.0,
                      'last_bytes': 0, 'physical_adapter': False}

    def folder(self):
        return self.directory or recordings_dir()

    def rpc(self, action, **data):
        reply = self.services.sim.ble(action, **data)
        if not reply.get('ok'):
            raise RuntimeError(reply.get('error', 'BLE operation failed'))
        return reply['result']

    def open(self, context):
        if self.context == context and self.thread is not None and self.thread.is_alive():
            return
        self.close()
        self.context = context
        self.stop = threading.Event()
        self.stats.pop('error', None)
        wired = getattr(self.services.sim, 'transport', None) == 'usb'
        self.stats.update(transport='USB' if wired else 'BLE', physical_adapter=not wired)
        if not wired and not self.services.sim.snapshot().get('ble_stack'):
            self.services.sim.command('ble_on')
        if not self.rpc('status')['connected']:
            self.rpc('connect')
            self.rpc('pair')
        self.rpc('voice_subscribe')
        self.state = 'USB 就绪' if wired else '蓝牙就绪'
        self.value = 'saved' if self.last else 'ready'
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()
        if not wired and os.environ.get('PASSPORT_WIFI_RECORDER', '1') != '0':
            # WiFi first: discover the badge over UDP 8267 and connect its TCP 8268 audio stream. If that fails
            # (no shared WiFi, AP isolation, badge model without it), BLE polling above keeps recording.
            self.wifi_stop = threading.Event()
            self.wifi_thread = threading.Thread(target=self.wifi_loop, daemon=True)
            self.wifi_thread.start()

    def wifi_loop(self):
        while not self.wifi_stop.is_set() and self.services.requested_context == self.context:
            ip = discover_badge()
            if ip and not self.wifi_stop.is_set():
                try:
                    receiver = WifiReceiver(ip, self.wifi_frame, self.wifi_lost)
                    if self.wifi_stop.is_set():
                        receiver.close()
                        return
                    self.wifi = receiver
                    self.stats['transport'] = 'WiFi'
                    self.stats['wifi_host'] = ip
                    return
                except OSError:
                    pass
            self.wifi_stop.wait(0.8)

    def wifi_lost(self):
        self.wifi = None
        if self.stats['transport'] == 'WiFi':
            self.stats['transport'] = '蓝牙'
            self.stats.pop('wifi_host', None)
            try:
                self.publish()
            except Exception:
                pass
        if not self.wifi_stop.is_set() and self.services.requested_context == self.context:
            self.wifi_stop.wait(0.5)
            if not self.wifi_stop.is_set():
                self.wifi_thread = threading.Thread(target=self.wifi_loop, daemon=True)
                self.wifi_thread.start()

    def wifi_frame(self, frame):
        """A length-prefixed report from TCP 8268; same decoder and state as the BLE reports."""
        try:
            self.handle_report(frame, from_wifi=True)
        except RuntimeError as error:
            self.fail(error)
        except (ValueError, struct.error, IndexError, OSError) as error:
            self.stats['bad_reports'] += 1
            self.stats['last_error'] = type(error).__name__

    def ack(self, kind, session=None):
        self.rpc('voice_ack', kind=kind, generation=self.context[1], session=self.session if session is None else session)

    def current_seconds(self):
        return self.writer.seconds if self.writer is not None else 0.0

    def lines(self):
        transport = self.stats['transport']
        if self.writer is not None:
            return [self.writer.path.name, '已录 ' + duration_text(self.writer.seconds), transport,
                    '保存在助手 recording 文件夹']
        if self.last:
            return [self.last['name'], duration_text(self.last['seconds']) + ' · ' + size_text(self.last['bytes']),
                    transport, '保存在助手 recording 文件夹']
        return ['', '', transport, '优先 WiFi · 蓝牙备用']

    def status(self, value=None, state=None):
        if value is not None:
            self.value = value
        if state is not None:
            self.state = state
            self.stats['state'] = state
        if self.writer is not None:
            self.value = 'rec'
        return {'state': self.state, 'value': self.value, 'lines': [line.encode()[:HEAD].decode('utf-8', 'ignore') for line in self.lines()]}

    def publish(self, value=None, state=None, phase=None):
        payload = self.status(value, state)
        if phase:
            payload['phase'] = phase
        self.services.push(payload, self.context)
        return payload

    def begin(self):
        if self.writer is None:
            self.started_at = time.time()
            self.writer = WavWriter(self.folder())

    def write(self, pcm):
        self.begin()
        self.writer.write(pcm)
        self.stats['pcm_bytes'] += len(pcm)

    def finalize(self, publish=False, state='已保存'):
        """Closes the open file (an empty one is removed) and remembers it as the last recording."""
        writer, self.writer = self.writer, None
        self.stop_session()
        if writer is None:
            return None
        writer.close()
        if writer.data_bytes <= 0:
            try:
                writer.path.unlink()
            except OSError:
                pass
            if publish:
                self.publish('ready', state)
            return None
        self.last = {'name': writer.path.name, 'path': str(writer.path), 'bytes': writer.data_bytes,
                     'seconds': writer.seconds, 'at': time.time()}
        self.stats['saved'] += 1
        self.stats['last_file'] = self.last['name']
        self.stats['last_seconds'] = round(self.last['seconds'], 1)
        self.stats['last_bytes'] = self.last['bytes']
        if publish:
            self.publish('saved', state)
        return self.last

    def stop_session(self):
        self.session = None
        self.expected = None

    def handle(self, event):
        if event['report'] == 0:
            raise RuntimeError('BLE disconnected')
        if event['report'] == 1:
            return  # an older device's key taps: nothing to record
        if event['report'] != 2:
            raise ValueError('invalid C3 HID audio report')
        self.handle_report(bytes.fromhex(event['hex']), from_wifi=False)

    def handle_report(self, raw, from_wifi=False):
        """Decodes one 176-byte report, whether it arrived over WiFi (8268) or BLE notifications."""
        with self.report_lock:
            self._handle_report(raw, from_wifi)

    def _handle_report(self, raw, from_wifi):
        if len(raw) != 176:
            raise ValueError('invalid C3 HID audio report')
        kind, generation, session, sequence, length = struct.unpack_from('<BIIHB', raw)
        if generation != self.context[1]:
            self.stats['stale_reports'] = self.stats.get('stale_reports', 0) + 1
            return
        if length > 160:
            raise ValueError('invalid C3 audio length')
        if kind == 7:
            return  # 语音输入's typing shortcuts; 录音机 has none
        if kind == 1:
            if self.session == session:
                return
            if self.session is not None or self.writer is not None:
                # The badge began a fresh session without us seeing the old one end: keep what we have as a file.
                self.finalize()
            if raw[12:18] != struct.pack('<IBB', 16000, 16, 1):
                raise ValueError('unsupported C3 audio format')
            self.encoding = raw[18]
            if self.encoding not in (0, 1):
                raise ValueError('unsupported C3 audio encoding')
            self.session = session
            self.expected = (sequence + 1) & 65535
            self.stats['sessions'] += 1
            self.stats['state'] = self.state = '正在录音'
            self.ack(1)
            return
        if self.session is None or session != self.session:
            self.stats['stale_reports'] = self.stats.get('stale_reports', 0) + 1
            return
        if kind == 2 and not from_wifi and self.stats['transport'] == 'WiFi':
            return  # WiFi carries the audio; ignore any late BLE duplicate before it touches the sequence count
        if sequence != self.expected:
            # A lost report is ~19 ms of audio: count the gap and carry on with the next one that arrived.
            self.stats['sequence_errors'] += 1
            self.stats['gaps'] += 1
        self.expected = (sequence + 1) & 65535
        if kind == 2:
            data = raw[12:12 + length]
            if self.encoding:
                if len(data) < 6:
                    raise ValueError('short ADPCM block')
                predictor, index, count = struct.unpack_from('<hBH', data)
                if index > 88 or not 1 <= count <= 310 or len(data) != 5 + (count + 1) // 2:
                    raise ValueError('invalid ADPCM block')
                data = adpcm_block(data, predictor, index, count)
            elif length % 2:
                raise ValueError('unaligned PCM')
            self.write(data)
        elif kind == 5:
            self.begin()
            self.publish('rec', '正在录音')
        elif kind == 3:
            session = self.session
            self.ack(2, session)  # the badge waits up to 5 s before giving up on the end acknowledgement
            if self.writer is not None:
                self.finalize(publish=True, state='已保存')
            else:
                self.stop_session()
                self.publish('ready', '没有录到声音')
        elif kind == 4:
            self.stop_session()
        elif kind == 6:
            if self.writer is not None:
                self.finalize(publish=True, state='已保存')
            else:
                self.stop_session()
                self.publish('ready', '已取消')

    def run(self):
        try:
            while not self.stop.is_set() and self.services.requested_context == self.context:
                reply = self.rpc('voice_events')
                if not reply['connected']:
                    raise RuntimeError('BLE disconnected')
                if reply.get('dropped'):
                    self.stats['host_dropped'] = self.stats.get('host_dropped', 0) + reply['dropped']
                for event in reply['events']:
                    try:
                        self.handle(event)
                    except RuntimeError:
                        raise
                    except (ValueError, struct.error, IndexError, OSError) as error:
                        # One damaged report must not end an hour-long meeting: skip it and keep recording.
                        self.stats['bad_reports'] += 1
                        self.stats['last_error'] = type(error).__name__
                self.stop.wait(0.015)
        except Exception as error:
            self.fail(error)
        finally:
            self.finalize()

    def fail(self, error):
        self.stats['error'] = str(error)
        saved = self.finalize()
        if saved:
            payload = self.status('saved', '录音已保存（连接中断）')
            payload['phase'] = 'error'
        else:
            payload = self.status('fail', '录音连接异常')
            payload['phase'] = 'error'
        try:
            self.services.push(payload, self.context)
        except Exception:
            pass

    def close(self):
        self.stop.set()
        self.wifi_stop.set()
        wifi, self.wifi = self.wifi, None
        if wifi:
            wifi.close()
        if self.wifi_thread and self.wifi_thread is not threading.current_thread():
            self.wifi_thread.join(1)
        self.wifi_thread = None
        if self.thread and self.thread is not threading.current_thread():
            self.thread.join(5)
        self.thread = None
        self.finalize()
