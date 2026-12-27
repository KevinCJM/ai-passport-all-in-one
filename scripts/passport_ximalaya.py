"""喜马拉雅账号与专辑导入胸牌「播客」（电脑助手侧，纯标准库；转码调用随包的 ffmpeg）。

胸牌的播客 App 直接播喜马拉雅公开接口上的免费 MP3（http 64k）。付费 / VIP 专辑要多一步：
  1. 用喜马拉雅 App 扫码登录（passport.ximalaya.com 网页登录二维码），拿到登录 Cookie；
  2. 用这个登录态读取「我的订阅」和「已购专辑」，或按链接 / 关键词找专辑；
  3. 把选中的专辑整理成 /podcasts 要求的 {"items":[{"id","n"}]}，由助手写入胸牌；
  4. 付费 / VIP 曲目（m4a，需账号授权）由电脑助手取地址、下载并转成 64k MP3，
     通过局域网 HTTP（passport_podproxy）给胸牌播放；免费曲目仍由胸牌直接连喜马拉雅。
"""
import base64
import http.cookiejar
import json
import os
import re
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36'
SITE = 'https://www.ximalaya.com'
PASSPORT = 'https://passport.ximalaya.com'
LOGIN_PAGE = PASSPORT + '/page/web/login'
AUTH_COOKIE = '1&_token'
MAX = 12
QR_TIMEOUT = 200


class _Expired(ValueError):
    """登录态已失效（Cookie 不再被接受）。"""


class _NeedBuy(ValueError):
    """当前账号没有该付费 / VIP 内容的收听权限。"""


def get(url, cookie=None, timeout=12):
    headers = {'User-Agent': UA, 'Accept': 'application/json, text/plain, */*'}
    if cookie:
        headers['Cookie'] = cookie.strip()
    request = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(request, timeout=timeout) as reply:
        return reply.read().decode('utf-8', 'replace')


# ---------------------------------------------------------------------------
# 登录态存取（%APPDATA%\AI Passport\ximalaya.json，仅本机用户可读）
# ---------------------------------------------------------------------------

def _data_file():
    import passport_paths
    return passport_paths.user_data() / 'ximalaya.json'


def _load():
    try:
        data = json.loads(_data_file().read_text(encoding='utf-8'))
        if isinstance(data, dict) and isinstance(data.get('cookie'), str) and data['cookie'].strip():
            return data
    except (OSError, ValueError, TypeError):
        pass
    return {}


def _save(data):
    path = _data_file()
    temp = path.with_name(path.name + '.tmp')
    with os.fdopen(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), 'w', encoding='utf-8') as handle:
        json.dump(data, handle, ensure_ascii=False)
    os.replace(temp, path)


def _clear():
    try:
        _data_file().unlink()
    except OSError:
        pass


# ---------------------------------------------------------------------------
# 网页端接口（www.ximalaya.com/revision/*，带 Cookie 即可，无需签名）
# ---------------------------------------------------------------------------

def _web(path, params=None, cookie=None, timeout=12):
    url = SITE + path
    if params:
        url += '?' + urllib.parse.urlencode(params)
    headers = {'User-Agent': UA, 'Referer': SITE + '/', 'Accept': 'application/json, text/plain, */*'}
    if cookie:
        headers['Cookie'] = cookie.strip()
    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as reply:
            body = reply.read().decode('utf-8', 'replace')
    except urllib.error.HTTPError as error:
        if error.code in (401, 403):
            raise _Expired('喜马拉雅登录已失效，请重新扫码登录')
        raise ValueError('喜马拉雅请求失败（HTTP %d）' % error.code)
    except OSError:
        raise ValueError('连接喜马拉雅失败，请检查网络')
    try:
        data = json.loads(body)
    except ValueError:
        raise ValueError('喜马拉雅返回了无法识别的数据')
    if not isinstance(data, dict):
        raise ValueError('喜马拉雅返回了无法识别的数据')
    ret = data.get('ret')
    if data.get('isNeedLogin') or data.get('needLogin') or ret == 401:
        raise _Expired('喜马拉雅登录已失效，请重新扫码登录')
    if ret not in (0, 200, '0', '200'):
        if ret in (404, '404'):
            raise ValueError('喜马拉雅内容不存在或已下架')
        if ret in (403, 407, 429):
            raise ValueError('喜马拉雅要求验证访问，请稍后重试')
        raise ValueError('喜马拉雅接口暂不可用（%s）' % (ret if ret is not None else '未知'))
    data = data.get('data')
    return data if isinstance(data, dict) else {}


def _whoami(cookie):
    data = _web('/revision/main/getCurrentUser', cookie=cookie)
    uid = data.get('uid') or data.get('id') or 0
    nick = data.get('nickname') or data.get('nickName') or data.get('name') or ''
    if not str(uid).isdigit():
        raise _Expired('无法确认喜马拉雅登录状态，请重新扫码登录')
    return int(uid), str(nick)


# ---------------------------------------------------------------------------
# 扫码登录
# ---------------------------------------------------------------------------

_qr_lock = threading.Lock()
_qr = None  # {'id','img','opener','jar','at'}


def login_start():
    """申请登录二维码：返回 {'qr': qrId, 'img': base64 PNG, 'ttl': 秒}。"""
    global _qr
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    request = urllib.request.Request(
        PASSPORT + '/web/qrCode/gen?level=L&source=ximalaya-web',
        headers={'User-Agent': UA, 'Referer': LOGIN_PAGE, 'Accept': 'application/json, text/plain, */*'})
    try:
        with opener.open(request, timeout=12) as reply:
            body = reply.read().decode('utf-8', 'replace')
    except OSError:
        raise ValueError('获取喜马拉雅登录二维码失败，请检查网络')
    try:
        data = json.loads(body)
    except ValueError:
        raise ValueError('喜马拉雅返回了无法识别的数据')
    if not isinstance(data, dict) or data.get('ret') != 0 or not data.get('qrId') or not data.get('img'):
        message = data.get('msg') if isinstance(data, dict) else ''
        raise ValueError('获取喜马拉雅登录二维码失败%s' % ('：' + str(message) if message else ''))
    with _qr_lock:
        _qr = {'id': str(data['qrId']), 'img': str(data['img']), 'opener': opener, 'jar': jar, 'at': time.time()}
    return {'qr': str(data['qrId']), 'img': str(data['img']), 'ttl': QR_TIMEOUT}


def _cookie_from_jar(jar):
    pairs = []
    for cookie in jar:
        domain = (cookie.domain or '').lstrip('.').lower()
        if domain != 'ximalaya.com' and not domain.endswith('.ximalaya.com'):
            continue
        pairs.append('%s=%s' % (cookie.name, cookie.value))
    return '; '.join(pairs)


def login_poll(qr):
    """轮询扫码状态：waiting / scanned / ok / expired。"""
    global _qr
    qr = str(qr or '')
    with _qr_lock:
        state = _qr
    if not state or state['id'] != qr:
        raise ValueError('二维码已失效，请重新点击「扫码登录」')
    if time.time() - state['at'] > QR_TIMEOUT:
        with _qr_lock:
            if _qr is state:
                _qr = None
        return {'state': 'expired'}
    url = PASSPORT + '/web/qrCode/check/%s/%d' % (qr, int(time.time() * 1000))
    request = urllib.request.Request(url, headers={'User-Agent': UA, 'Referer': LOGIN_PAGE, 'Accept': 'application/json, text/plain, */*'})
    try:
        with state['opener'].open(request, timeout=10) as reply:
            data = json.loads(reply.read().decode('utf-8', 'replace'))
    except (OSError, ValueError):
        return {'state': 'waiting'}  # 网络抖动：下一次轮询再试
    ret = data.get('ret') if isinstance(data, dict) else None
    cookie = _cookie_from_jar(state['jar'])
    if AUTH_COOKIE in cookie:
        # 拿到登录 Cookie 即成功（确认接口过了才保存）
        uid, nick = _whoami(cookie)
        _save({'cookie': cookie, 'nick': nick, 'uid': uid, 'checked': time.time()})
        with _qr_lock:
            if _qr is state:
                _qr = None
        return {'state': 'ok', 'nick': nick, 'uid': uid}
    if ret == 0 or ret is None or str(ret) == '32000':
        return {'state': 'waiting'}
    return {'state': 'scanned'}


def logout():
    global _qr
    with _qr_lock:
        _qr = None
    _clear()
    return {'ok': True}


def account():
    """当前登录态：{'logged_in', 'nick', 'uid'}。"""
    saved = _load()
    if not saved.get('cookie'):
        return {'logged_in': False, 'nick': '', 'uid': 0}
    now = time.time()
    try:
        checked = float(saved.get('checked') or 0)
    except (TypeError, ValueError):
        checked = 0
    if checked + 60 > now and saved.get('uid'):
        return {'logged_in': True, 'nick': saved.get('nick', ''), 'uid': int(saved.get('uid') or 0)}
    try:
        uid, nick = _whoami(saved['cookie'])
    except _Expired:
        _clear()
        return {'logged_in': False, 'nick': '', 'uid': 0}
    except ValueError:
        # 网络暂时不通：先按上次保存的登录态显示
        return {'logged_in': True, 'nick': saved.get('nick', ''), 'uid': int(saved.get('uid') or 0)}
    saved.update({'nick': nick, 'uid': uid, 'checked': now})
    try:
        _save(saved)
    except OSError:
        pass
    return {'logged_in': True, 'nick': nick, 'uid': uid}


# ---------------------------------------------------------------------------
# 专辑：公开接口的标题/付费判断、搜索、链接解析
# ---------------------------------------------------------------------------

def album_info(identity):
    """公开专辑接口：标题、是否付费、主播名（无需登录）。"""
    identity = int(identity)
    if not 1 <= identity < 4e9:
        raise ValueError('专辑 ID 无效')
    url = 'http://mobile.ximalaya.com/mobile/others/ca/album/track/%d/true/1/1' % identity
    try:
        data = json.loads(get(url))
    except (OSError, ValueError):
        raise ValueError('读取专辑 %d 失败，请检查网络' % identity)
    album = data.get('album') or {}
    if not album.get('title'):
        raise ValueError('没找到专辑 %d' % identity)
    tracks = ((data.get('tracks') or {}).get('list') or [{}])
    paid = bool(album.get('isPaid') or tracks[0].get('isPaid'))
    return {'id': identity, 'title': album['title'], 'by': album.get('nickname', ''), 'paid': paid}


def search(keyword):
    """按关键词搜索免费/付费专辑，返回最多 8 条。"""
    keyword = (keyword or '').strip()
    if not keyword:
        raise ValueError('请输入专辑名称')
    if len(keyword.encode()) > 120:
        raise ValueError('搜索词太长')
    url = 'http://search.ximalaya.com/front/v1?%s' % urllib.parse.urlencode(
        {'kw': keyword, 'core': 'album', 'page': 1, 'rows': 8})
    try:
        docs = (json.loads(get(url)).get('response') or {}).get('docs') or []
    except (OSError, ValueError):
        raise ValueError('搜索失败，请检查网络')
    out = []
    for doc in docs:
        identity = doc.get('id')
        title = doc.get('title')
        if identity and title:
            out.append({'id': int(identity), 'title': title, 'by': doc.get('nickname', ''),
                        'paid': bool(doc.get('is_paid')), 'tracks': doc.get('tracks', 0)})
    return out


def parse_ids(text):
    """从分享链接、分享口令或纯 ID 列表里提取喜马拉雅专辑 ID，去重保序。"""
    text = (text or '').strip()
    if not text:
        return []
    found = []
    for pattern in (r'ximalaya\.com/album/(\d{4,})', r'ximalaya\.com/[^/\s]*?/(\d{4,})',
                    r'(?:album[_-]?id|albumId)\s*[:=]\s*"?(\d{4,})', r'(?<!\d)(\d{5,10})(?!\d)'):
        for m in re.finditer(pattern, text, re.I):
            value = int(m.group(1))
            if value not in found:
                found.append(value)
    # xima.tv 短链：跟随跳转后从最终 URL 里取专辑 ID
    for m in re.finditer(r'https?://(?:www\.)?xima\.tv/[A-Za-z0-9]+', text, re.I):
        try:
            request = urllib.request.Request(m.group(0), headers={'User-Agent': UA})
            with urllib.request.urlopen(request, timeout=10) as reply:
                for value in parse_ids(reply.geturl()):
                    if value not in found:
                        found.append(value)
        except OSError:
            continue
    return found


# ---------------------------------------------------------------------------
# 我的订阅 / 已购
# ---------------------------------------------------------------------------

def _row_item(row, source):
    if not isinstance(row, dict):
        return None
    identity = row.get('albumId') or row.get('id') or row.get('album_id')
    title = row.get('title') or row.get('albumTitle') or row.get('album_title') or row.get('name') or ''
    by = row.get('nickname') or row.get('anchorName') or row.get('anchor_name') or row.get('announcerName') or ''
    try:
        identity = int(identity)
    except (TypeError, ValueError):
        return None
    if not 1 <= identity < 4e9 or not str(title).strip():
        return None
    vip = row.get('vipType', row.get('vip_type'))
    paid = bool(row.get('isPaid') or row.get('is_paid') or row.get('isVipFree') or row.get('is_vip_free')
                or row.get('priceTypes') or row.get('price_types') or row.get('payType') or row.get('pay_type')
                or (vip not in (0, '0', None, False)))
    return {'id': identity, 'title': str(title).strip(), 'by': str(by or '').strip(), 'paid': paid, 'src': source}


def _pages(path, key, cookie, max_pages, page_size=50):
    rows, total = [], 0
    for page in range(1, max_pages + 1):
        data = _web(path, {'pageNum': page, 'pageSize': page_size}, cookie=cookie)
        current = data.get(key)
        if not isinstance(current, list):
            for alternative in ('albumsInfo', 'albumList', 'list', 'albums', 'docs'):
                if isinstance(data.get(alternative), list):
                    current = data[alternative]
                    break
        if not current:
            break
        rows.extend(current)
        try:
            total = int(data.get('totalCount') or data.get('total') or 0)
        except (TypeError, ValueError):
            total = 0
        if len(current) < page_size or (total and len(rows) >= total):
            break
    return rows


def subscriptions(cookie=''):
    """读取登录账号的「我的订阅」与「已购专辑」，返回 {'items','subscribed','bought'}。"""
    saved = _load()
    cookie = (cookie or '').strip() or saved.get('cookie', '')
    if not cookie:
        raise ValueError('请先点「扫码登录」，用喜马拉雅 App 扫码登录账号')
    if 'token' not in cookie.lower():
        raise ValueError('Cookie 无效：需要包含登录后的 1&_token')
    items, seen = [], set()
    counts = {'subscribed': 0, 'bought': 0}
    errors = []
    for source, field, path, key, pages in (
        ('订阅', 'subscribed', '/revision/my/getSubscriptionSynthesize', 'albumsInfo', 4),
        ('已购', 'bought', '/revision/my/getHasBroughtAlbums', 'albumList', 3),
    ):
        try:
            rows = _pages(path, key, cookie, pages)
        except _Expired:
            raise
        except ValueError as error:
            errors.append(str(error))
            continue
        for row in rows:
            item = _row_item(row, source)
            if not item:
                continue
            counts[field] += 1
            if item['id'] in seen:
                continue
            seen.add(item['id'])
            items.append(item)
    if not items:
        if errors:
            raise ValueError(errors[0])
        raise ValueError('账号里还没有读到订阅或已购专辑（先去喜马拉雅 App 订阅几个专辑）')
    return {'items': items[:80], 'subscribed': counts['subscribed'], 'bought': counts['bought']}


# ---------------------------------------------------------------------------
# 付费 / VIP 音频：取播放地址 → 下载 m4a → 转成胸牌能播的 64k MP3 并缓存
# ---------------------------------------------------------------------------

_MPAY_SALT = 'g3utf1k6yxdwi0'
_MPAY_ALPHABET = [19, 1, 4, 7, 30, 14, 28, 8, 24, 17, 6, 35, 34, 16, 9, 10, 13, 22, 32, 29, 31, 21, 18,
                  3, 2, 23, 25, 27, 11, 20, 5, 15, 12, 0, 33, 26]


def _mpay_key():
    """mpay 播放地址参数解密用的 RC4 密钥（由盐和置换表还原）。"""
    out = []
    for char in 'd' + _MPAY_SALT + '9':
        value = ord(char) - 97 if 'a' <= char <= 'z' else ord(char) - 48 + 26
        for index in range(36):
            if _MPAY_ALPHABET[index] == value:
                value = index
                break
        out.append(chr(value - 26 + 48) if value > 25 else chr(value + 97))
    return ''.join(out)


def _rc4(key, data):
    box = list(range(256))
    j = 0
    for i in range(256):
        j = (j + box[i] + ord(key[i % len(key)])) % 256
        box[i], box[j] = box[j], box[i]
    i = j = 0
    out = bytearray()
    for byte in data:
        i = (i + 1) % 256
        j = (j + box[i]) % 256
        box[i], box[j] = box[j], box[i]
        out.append(byte ^ box[(box[i] + box[j]) % 256])
    return bytes(out)


def _mpay_play_url(data):
    """把 mpay 接口返回的 seed/fileId/ep/domain 拼成真实音频地址（网页播放器同款算法）。"""
    parts = _rc4(_mpay_key(), base64.b64decode(data['ep'])).decode('latin1').split('-')
    if len(parts) < 4:
        raise ValueError('喜马拉雅返回的音频参数不完整')
    alphabet = 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ/\\:._-1234567890'
    seed = int(data['seed'])
    shuffled = ''
    for _ in range(len(alphabet)):
        seed = (211 * seed + 30031) % 65536
        index = int(seed / 65536 * len(alphabet))
        shuffled += alphabet[index]
        alphabet = alphabet[:index] + alphabet[index + 1:]
    name = ''
    for index in str(data['fileId']).split('*')[:-1]:
        name += shuffled[int(index)]
    if not name.startswith('/'):
        name = '/' + name
    query = urllib.parse.urlencode({'sign': parts[1], 'buy_key': parts[0], 'token': parts[2],
                                    'timestamp': parts[3], 'duration': data.get('duration', 0)})
    return '%s/download/%s%s?%s' % (data['domain'], data['apiVersion'], name, query)


def _mpay_info(track_id, cookie=None):
    url = 'https://mpay.ximalaya.com/mobile/track/pay/%d?device=pc&isBackend=false&_=%d' % (
        int(track_id), int(time.time() * 1000))
    headers = {'User-Agent': UA, 'Referer': SITE + '/', 'Accept': 'application/json, text/plain, */*'}
    if cookie:
        headers['Cookie'] = cookie.strip()
    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=12) as reply:
            body = reply.read().decode('utf-8', 'replace')
    except urllib.error.HTTPError as error:
        if error.code in (401, 403):
            raise _Expired('喜马拉雅登录已失效，请重新扫码登录')
        raise ValueError('获取音频信息失败（HTTP %d）' % error.code)
    except OSError:
        raise ValueError('连接喜马拉雅失败，请检查网络')
    try:
        data = json.loads(body)
    except ValueError:
        raise ValueError('喜马拉雅返回了无法识别的数据')
    if not isinstance(data, dict):
        raise ValueError('喜马拉雅返回了无法识别的数据')
    ret = data.get('ret')
    if ret == 0 and data.get('fileId') and data.get('ep') and data.get('domain') and data.get('apiVersion'):
        return data
    if ret in (726, 727):
        raise _NeedBuy('需要喜马拉雅会员或已购买该专辑')
    if ret in (401, 403):
        raise _Expired('喜马拉雅登录已失效，请重新扫码登录')
    message = str(data.get('msg') or '').strip()
    raise ValueError('喜马拉雅付费音频不可用%s' % ('：' + message if message else '（%s）' % ret))


def audio_cache_dir():
    path = _data_file().parent / 'xm_audio'
    path.mkdir(parents=True, exist_ok=True)
    return path


def cached_audio(track_id):
    """已转码好的 MP3 路径（没有则空字符串）。"""
    path = audio_cache_dir() / ('%d.mp3' % int(track_id))
    return str(path) if path.is_file() and path.stat().st_size > 1024 else ''


def _trim_cache(keep=500 * 1024 * 1024):
    """缓存超过上限时从最旧的转码文件开始删。"""
    try:
        files = sorted(audio_cache_dir().glob('*.mp3'), key=lambda p: p.stat().st_mtime)
        total = sum(p.stat().st_size for p in files)
        for path in files:
            if total <= keep:
                break
            size = path.stat().st_size
            try:
                path.unlink()
                total -= size
            except OSError:
                pass
    except OSError:
        pass


_prep_locks = {}
_prep_locks_lock = threading.Lock()


def _track_lock(track_id):
    with _prep_locks_lock:
        lock = _prep_locks.get(track_id)
        if lock is None:
            lock = _prep_locks[track_id] = threading.Lock()
        return lock


def _download(url, target, cookie=None, timeout=90):
    headers = {'User-Agent': UA, 'Referer': SITE + '/'}
    if cookie:
        headers['Cookie'] = cookie.strip()
    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as reply, open(target, 'wb') as out:
            while True:
                chunk = reply.read(65536)
                if not chunk:
                    break
                out.write(chunk)
    except OSError:
        try:
            os.unlink(target)
        except OSError:
            pass
        raise ValueError('下载音频失败，请检查网络后重试')


def prepare_audio(track_id, cookie=None):
    """确保 track_id 有胸牌可播的 MP3：返回缓存路径；无权限抛 _NeedBuy，登录失效抛 _Expired。"""
    track_id = int(track_id)
    if not 1 <= track_id < 10 ** 12:
        raise ValueError('节目编号无效')
    ready = cached_audio(track_id)
    if ready:
        return ready
    with _track_lock(track_id):
        ready = cached_audio(track_id)
        if ready:
            return ready
        saved = _load()
        cookie = (cookie or '').strip() or saved.get('cookie', '')
        info = _mpay_info(track_id, cookie)
        url = _mpay_play_url(info)
        directory = audio_cache_dir()
        m4a = directory / ('%d.m4a.tmp' % track_id)
        mp3 = directory / ('%d.mp3.tmp' % track_id)
        final = directory / ('%d.mp3' % track_id)
        try:
            _download(url, str(m4a), cookie)
            try:
                import passport_paths
                ffmpeg = passport_paths.ffmpeg()
            except Exception:
                ffmpeg = 'ffmpeg'
            command = [ffmpeg, '-hide_banner', '-loglevel', 'error', '-y', '-i', str(m4a), '-vn',
                       '-map', '0:a:0', '-c:a', 'libmp3lame', '-b:a', '64k', '-ar', '44100', '-ac', '1',
                       '-map_metadata', '-1', '-id3v2_version', '0', '-write_id3v1', '0', '-write_xing', '0',
                       '-f', 'mp3', str(mp3)]
            flags = 0x08000000 if os.name == 'nt' else 0  # CREATE_NO_WINDOW
            try:
                done = subprocess.run(command, capture_output=True, timeout=600, creationflags=flags)
            except FileNotFoundError:
                raise ValueError('转码组件不可用，请重新安装电脑助手')
            except subprocess.TimeoutExpired:
                raise ValueError('音频转码超时，请重试')
            if done.returncode != 0 or not mp3.is_file() or mp3.stat().st_size < 1024:
                detail = done.stderr.decode('utf-8', 'replace').strip().splitlines()
                raise ValueError('音频转码失败%s' % ('：' + detail[-1] if detail else ''))
            os.replace(mp3, final)
            _trim_cache()
            return str(final)
        finally:
            for leftover in (m4a, mp3):
                try:
                    leftover.unlink()
                except OSError:
                    pass


def sync(device, items):
    """把选中的专辑写进胸牌的播客列表（1-12 个，去重，名字截到 39 字节）。"""
    if device is None:
        raise ValueError('胸牌未连接')
    clean, seen = [], set()
    for item in items or []:
        identity = int(item.get('id'))
        title = str(item.get('title') or item.get('n') or '').strip()
        if not 1 <= identity < 4e9 or not title or identity in seen:
            continue
        seen.add(identity)
        clean.append({'id': identity, 'n': title.encode('utf-8')[:39].decode('utf-8', 'ignore')})
        if len(clean) >= MAX:
            break
    if not clean:
        raise ValueError('请先勾选要同步的专辑')
    result = device.request('/podcasts', {'items': clean}) or {'saved': True}
    # 付费 / VIP 节目由电脑助手转码，把助手的局域网地址写给胸牌；旧固件不认这个接口时不影响免费节目。
    try:
        import passport_podproxy
        info = passport_podproxy.push(device)
        result = dict(result, proxy=info.get('url', ''))
    except Exception as error:
        result = dict(result, proxy_error=str(error) or '设置失败')
    return result
