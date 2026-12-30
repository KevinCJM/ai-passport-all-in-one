"""局域网音频代理：把电脑助手转码好的喜马拉雅付费 / VIP 节目 MP3 提供给胸牌「播客」。

胸牌播客支持「付费节目经电脑转播」：固件收到 /podcast-proxy 下发的主机与端口后，
对付费曲目改连 http://<电脑局域网 IP>:8769/xm/<trackId>。这里按需（首次访问时）
调用 passport_ximalaya 取付费地址、下载 m4a、用随包 ffmpeg 转成 64k MP3 并缓存，
随后支持 HTTP Range 断点续播（胸牌暂停 / 退出后从断点继续）。
"""
import http.server
import os
import re
import socket
import threading
import urllib.parse

import passport_ximalaya as xm

PORT = 8769

_server = None
_lock = threading.Lock()


def lan_ip():
    """电脑在局域网里的 IPv4（默认路由出口）；找不到返回空串。"""
    for target in (('223.5.5.5', 53), ('8.8.8.8', 53), ('192.168.1.1', 80)):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.settimeout(0.5)
            sock.connect(target)
            address = sock.getsockname()[0]
            if address and not address.startswith('127.') and address != '0.0.0.0':
                return address
        except OSError:
            pass
        finally:
            sock.close()
    try:
        address = socket.gethostbyname(socket.gethostname())
        if address and not address.startswith('127.'):
            return address
    except OSError:
        pass
    return ''


class _Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, *args):
        pass

    def _reply(self, code, text):
        body = text.encode('utf-8', 'replace')
        self.send_response(code)
        self.send_header('Content-Type', 'text/plain; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Connection', 'close')
        self.end_headers()
        try:
            self.wfile.write(body)
        except OSError:
            pass

    def do_HEAD(self):
        self._head_only = True
        self.do_GET()

    def do_GET(self):
        path = urllib.parse.urlsplit(self.path).path
        if path == '/ping':
            return self._reply(200, 'ok')
        match = re.fullmatch(r'/xm/(\d{1,14})(?:\.mp3)?', path)
        if not match:
            return self._reply(404, 'not found')
        track = int(match.group(1))
        try:
            audio = xm.prepare_audio(track)
        except xm._NeedBuy as error:
            return self._reply(402, str(error))
        except xm._Expired as error:
            return self._reply(403, str(error))
        except FileNotFoundError as error:
            return self._reply(503, str(error))
        except Exception as error:  # 下载 / 转码 / 网络失败
            return self._reply(502, str(error) or '音频准备失败')
        try:
            size = os.path.getsize(audio)
        except OSError:
            return self._reply(503, '音频缓存不可用')
        start, end, code = 0, size - 1, 200
        header = self.headers.get('Range', '')
        if header.startswith('bytes='):
            spec = header[6:].split(',')[0].strip()
            first, _, last = spec.partition('-')
            try:
                if first:
                    start = int(first)
                    if last:
                        end = min(int(last), size - 1)
                elif last:  # bytes=-N：最后 N 字节
                    start = max(0, size - int(last))
            except ValueError:
                start, end = 0, size - 1
            if start >= size or start < 0 or end < start:
                self.send_response(416)
                self.send_header('Content-Range', 'bytes */%d' % size)
                self.send_header('Content-Length', '0')
                self.send_header('Connection', 'close')
                self.end_headers()
                return
            code = 206
        length = end - start + 1
        self.send_response(code)
        self.send_header('Content-Type', 'audio/mpeg')
        self.send_header('Accept-Ranges', 'bytes')
        self.send_header('Content-Length', str(length))
        if code == 206:
            self.send_header('Content-Range', 'bytes %d-%d/%d' % (start, end, size))
        self.send_header('Connection', 'close')
        self.end_headers()
        if getattr(self, '_head_only', False):
            return
        try:
            with open(audio, 'rb') as handle:
                handle.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = handle.read(min(16384, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except OSError:
            pass  # 胸牌暂停 / 切集 / 断网：连接被对端关掉是常态


def start():
    """启动局域网音频服务（幂等）；端口被占用或失败返回 False。"""
    global _server
    with _lock:
        if _server is not None:
            return True
        try:
            server = http.server.ThreadingHTTPServer(('0.0.0.0', PORT), _Handler)
        except OSError:
            return False
        server.daemon_threads = True
        _server = server
        threading.Thread(target=server.serve_forever, name='podcast-proxy', daemon=True).start()
        return True


def stop():
    global _server
    with _lock:
        server, _server = _server, None
    if server is not None:
        try:
            server.shutdown()
            server.server_close()
        except OSError:
            pass


def status():
    running = _server is not None
    address = lan_ip()
    return {'running': running, 'lan_ip': address, 'port': PORT,
            'url': 'http://%s:%d' % (address, PORT) if running and address else '',
            'cache': str(xm.audio_cache_dir())}


def push(device):
    """把助手地址下发给胸牌（/podcast-proxy）；返回 {host, port, url}。"""
    if not start():
        raise ValueError('音频转发端口 %d 被占用或无法监听' % PORT)
    address = lan_ip()
    if not address:
        raise ValueError('找不到电脑的局域网地址，请检查电脑是否已连上 WiFi / 网线')
    if device is None:
        raise ValueError('胸牌未连接')
    device.request('/podcast-proxy', {'host': address, 'port': PORT})
    return {'host': address, 'port': PORT, 'url': 'http://%s:%d' % (address, PORT)}
