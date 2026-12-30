"""Locations shared by the development tools and the self-contained Mac / Windows app."""
import os
from pathlib import Path
import shutil
import subprocess
import sys

PACKAGED = bool(getattr(sys, 'frozen', False))
WINDOWS = sys.platform == 'win32'
ROOT = Path(__file__).resolve().parents[1]
RESOURCES = Path(getattr(sys, '_MEIPASS', ROOT))


def private_folder(path):
    """Creates a folder for this user only. Windows: with the default mode, inheriting AppData's access list (this user,
    SYSTEM, administrators); Python turns 0o700 there into a list without the user, so what the assistant once made
    while run as administrator was closed to its normal runs."""
    if WINDOWS:
        path.mkdir(parents=True, exist_ok=True)
    else:
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        path.chmod(0o700)
    return path


def repair_access(path):
    """Windows: puts the inherited access list back on a data folder 0.1.30 or older made (see private_folder). What
    belongs to the administrators only changes when the assistant is run as administrator; the rest is left as it is."""
    icacls = Path(os.environ.get('SystemRoot', r'C:\Windows')) / 'System32/icacls.exe'
    try:
        return subprocess.run([str(icacls), str(path), '/reset', '/T', '/C', '/Q'], capture_output=True, timeout=60).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def access_help(error):
    """What to tell the user when a file or folder of the assistant's refuses access; None for any other error."""
    if not isinstance(error, PermissionError) or not error.filename:
        return None
    return '没有权限读写 %s。%s' % (error.filename, '请退出助手，右键助手选「以管理员身份运行」一次，再退出并正常打开'
                              if WINDOWS else '请检查这个文件的权限')


def user_data():
    if os.environ.get('PASSPORT_DATA_DIR'):
        path = Path(os.environ['PASSPORT_DATA_DIR'])
    elif WINDOWS:
        path = Path(os.environ.get('APPDATA') or Path.home()) / 'AI Passport'
    else:
        path = Path.home() / 'Library/Application Support/AI Passport'
    return private_folder(path)


def config_file():
    if os.environ.get('PASSPORT_CONFIG'):
        return Path(os.environ['PASSPORT_CONFIG'])
    return user_data() / 'device.json' if PACKAGED else ROOT / 'experiments/passport-device-data/device.json'


def live_data():
    return user_data() / 'live' if PACKAGED or os.environ.get('PASSPORT_DATA_DIR') else ROOT / 'experiments/passport-live-data'


def helper(name):
    if WINDOWS and '.' not in name:
        name += '.exe'
    return RESOURCES / 'helpers' / name if PACKAGED else ROOT / 'experiments/passport-connectivity-tools/bin' / name


def ffmpeg():
    bundled = helper('ffmpeg')
    if bundled.is_file():
        return str(bundled)
    found = shutil.which('ffmpeg') or ('/opt/usr/bin/ffmpeg' if Path('/opt/usr/bin/ffmpeg').is_file() else None)
    if not found:
        raise FileNotFoundError('媒体解码组件不可用')
    return found


def codex_command():
    # Only discover the user's own installation; never install or bundle Codex.
    candidates = [Path('/Applications/Codex.app/Contents/Resources/codex'),
                  Path.home() / 'Applications/Codex.app/Contents/Resources/codex',
                  Path('/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex')]
    found = next((str(p) for p in candidates if p.is_file() and os.access(p, os.X_OK)), None)
    found = found or shutil.which('codex')
    if not found:
        raise FileNotFoundError('请自行安装并登录 Codex')
    return [found]

