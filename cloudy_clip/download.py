"""Videos by link (YouTube, VK, Rutube, TikTok, …) through yt-dlp.

yt-dlp runs as a separate process (python -m yt_dlp): it can be stopped at once, and after
`pip install -U yt-dlp` the next download already uses the new version without restarting the app.
YouTube needs a JavaScript runtime since yt-dlp 2025.11: Deno is fetched on demand (with the
user's consent) from the official release and checked against a pinned SHA-256.
"""
from __future__ import annotations

import hashlib
import io
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
import zipfile
from pathlib import Path
from typing import Callable

from .media import NO_WINDOW, Cancelled, ffmpeg_path

DENO_VERSION = 'v2.9.8'
_DENO = {
    'windows': ('deno-x86_64-pc-windows-msvc.zip', 'cba84b26e0df5ae7f74fc66b86a95b866872a86292ebd84fa1e959927edd93bf', 42917472, 'deno.exe'),
    'ubuntu': ('deno-x86_64-unknown-linux-gnu.zip', 'e890975bc2549807bbcc0b584ffafda72cc7c93349dd99c80483dd784f6c4609', 41963064, 'deno'),
}
PLATFORM = 'windows' if sys.platform.startswith('win') else 'ubuntu'
DENO_MB = 43
URL_RE = re.compile(r'https?://\S+', re.I)
YOUTUBE_RE = re.compile(r'(^|\.)(youtube\.com|youtu\.be|youtube-nocookie\.com)$', re.I)


def find_urls(text: str) -> list[str]:
    seen, out = set(), []
    for u in URL_RE.findall(text or ''):
        u = u.rstrip('.,;)»"\'')
        if u not in seen: seen.add(u); out.append(u)
    return out


def is_youtube(url: str) -> bool:
    m = re.match(r'https?://([^/:?#]+)', url, re.I)
    return bool(m and YOUTUBE_RE.search(m.group(1)))


def tools_dir() -> Path:
    base = os.environ.get('LOCALAPPDATA') if PLATFORM == 'windows' else os.path.join(Path.home(), '.local', 'share')
    return Path(base or Path.home()) / 'CloudyClipStudio' / 'tools'


def deno_path() -> Path:
    return tools_dir() / 'deno' / _DENO[PLATFORM][3]


def deno_installed() -> bool:
    p = deno_path()
    return p.is_file() and p.stat().st_size > 10_000_000


def install_deno(progress: Callable[[float, str], None] | None = None, cancel: Callable[[], bool] | None = None) -> None:
    progress = progress or (lambda f, t: None); cancel = cancel or (lambda: False)
    name, sha, size, exe = _DENO[PLATFORM]
    url = f'https://github.com/denoland/deno/releases/download/{DENO_VERSION}/{name}'
    req = urllib.request.Request(url, headers={'User-Agent': 'CloudyClipStudio'})
    buf = io.BytesIO()
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            total = int(r.headers.get('Content-Length') or size) or size
            while True:
                if cancel(): raise Cancelled()
                chunk = r.read(1 << 16)
                if not chunk: break
                buf.write(chunk)
                progress(min(0.98, buf.tell() / total), f'Загрузка Deno {buf.tell() / 1e6:.0f} из {total / 1e6:.0f} МБ')
    except Cancelled:
        raise
    except Exception as exc:
        raise RuntimeError(f'Не удалось скачать Deno: {exc}. Проверьте интернет.') from exc
    data = buf.getvalue()
    if hashlib.sha256(data).hexdigest() != sha:
        raise RuntimeError('Скачанный Deno не прошёл проверку целостности. Попробуйте ещё раз.')
    target = deno_path(); target.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        tmp = target.with_suffix('.part'); tmp.write_bytes(z.read(exe)); os.replace(tmp, target)
    if PLATFORM != 'windows': target.chmod(0o755)
    progress(1.0, 'Deno установлен')


def _python() -> str:
    """python.exe next to pythonw.exe: same environment, but it has proper output streams."""
    exe = Path(sys.executable)
    if exe.name.lower() == 'pythonw.exe' and exe.with_name('python.exe').exists():
        return str(exe.with_name('python.exe'))
    return str(exe)


def ytdlp_version() -> str:
    try:
        p = subprocess.run([_python(), '-m', 'yt_dlp', '--version'], capture_output=True, text=True, timeout=60, **NO_WINDOW)
        return p.stdout.strip() if p.returncode == 0 else ''
    except Exception:
        return ''


def update_ytdlp() -> bool:
    """Sites change often; a fresh yt-dlp usually fixes a download that suddenly fails."""
    try:
        p = subprocess.run([_python(), '-m', 'pip', 'install', '-U', '--disable-pip-version-check', 'yt-dlp[default]'],
                           capture_output=True, text=True, timeout=300, **NO_WINDOW)
        return p.returncode == 0
    except Exception:
        return False


def _friendly(text: str) -> str:
    t = text.lower()
    checks = (
        ('private video', 'Видео закрыто (приватное).'),
        ('sign in to confirm your age', 'Видео с ограничением по возрасту: без входа в аккаунт его не скачать.'),
        ('sign in to confirm you', 'Сайт просит подтвердить, что вы не бот. Попробуйте позже или другую ссылку.'),
        ('members-only', 'Видео только для спонсоров канала.'),
        ('is not available in your country', 'Видео недоступно в вашей стране.'),
        ('geo restrict', 'Видео недоступно в вашей стране.'),
        ('video unavailable', 'Видео недоступно или удалено.'),
        ('this video is unavailable', 'Видео недоступно или удалено.'),
        ('unsupported url', 'Этот сайт не поддерживается или ссылка неполная.'),
        ('is a live', 'Это прямая трансляция — дождитесь, когда она закончится.'),
        ('premieres in', 'Премьера ещё не началась.'),
        ('unable to download webpage', 'Не удалось открыть страницу: проверьте интернет и ссылку.'),
        ('getaddrinfo failed', 'Нет интернета или сайт недоступен.'),
        ('http error 403', 'Сайт отказал в загрузке (ошибка 403).'),
        ('no space left', 'На диске закончилось место.'),
    )
    for key, msg in checks:
        if key in t: return msg
    lines = [l for l in text.splitlines() if l.startswith('ERROR')]
    return (lines[-1] if lines else text.strip().splitlines()[-1] if text.strip() else 'неизвестная ошибка')[:300]


class DownloadError(RuntimeError):
    pass


def download(url: str, folder: str, progress: Callable[[float, str], None] | None = None,
             cancel: Callable[[], bool] | None = None, retry_update: bool = True) -> str:
    """Download one video (≤1080p, H.264 preferred, merged to MP4). Returns the file path.

    The same link again is instant: the file name contains the video id and an existing file is reused.
    """
    progress = progress or (lambda f, t: None); cancel = cancel or (lambda: False)
    os.makedirs(folder, exist_ok=True)
    cmd = [_python(), '-m', 'yt_dlp', '--newline', '--progress', '--no-playlist', '--no-mtime', '--windows-filenames', '--no-colors',
           '-f', 'bv*[height<=1080]+ba/b[height<=1080]/bv*+ba/b', '-S', 'res:1080,vcodec:h264,acodec:m4a',
           '--merge-output-format', 'mp4',
           '-o', os.path.join(folder, '%(title).80B [%(id)s].%(ext)s'),
           '--progress-template', 'download:[dl] %(progress._percent_str)s|%(progress._total_bytes_str)s|%(progress._total_bytes_estimate_str)s|%(progress._speed_str)s|%(progress._eta_str)s',
           '--print', 'after_move:[file] %(filepath)s', '--print', 'before_dl:[title] %(title)s']
    ff = shutil.which(ffmpeg_path()) or (ffmpeg_path() if os.path.isfile(ffmpeg_path()) else '')
    if ff: cmd += ['--ffmpeg-location', str(Path(ff).parent)]   # merges video and sound with the same FFmpeg
    if is_youtube(url) and deno_installed():
        cmd += ['--js-runtimes', f'deno:{deno_path()}']
    cmd.append(url)
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding='utf-8', errors='replace',
                         env={**os.environ, 'PYTHONIOENCODING': 'utf-8', 'PYTHONUTF8': '1'}, **NO_WINDOW)
    state = {'file': '', 'title': '', 'part': 0, 'tail': [], 'last': -1.0}

    def reader():
        for line in p.stdout:
            line = line.rstrip()
            state['tail'].append(line); del state['tail'][:-40]
            if line.startswith('[title] '): state['title'] = line[8:]
            elif line.startswith('[file] '): state['file'] = line[7:].strip()
            elif line.startswith('[dl] '):
                pct, total, est, speed, eta = (line[5:].split('|') + [''] * 5)[:5]
                try: f = float(pct.strip().rstrip('%')) / 100
                except ValueError: continue
                if f < state['last'] - 0.5: state['part'] += 1     # video finished, now the sound track
                state['last'] = f
                size = (total.strip() if 'NA' not in total else est.strip()).replace('MiB', ' МБ').replace('GiB', ' ГБ').replace('KiB', ' КБ')
                what = 'видео' if state['part'] == 0 else 'звук'
                eta = eta.strip()
                progress(min(0.99, (f if state['part'] == 0 else 0.92 + 0.07 * f) if state['part'] < 2 else 0.99),
                         f"Загрузка {what}: {f * 100:.0f}% из {size}" + (f' · осталось {eta}' if eta and 'NA' not in eta and 'Unknown' not in eta else ''))
            elif '[Merger]' in line or '[VideoConvertor]' in line:
                progress(0.995, 'Склейка видео и звука…')
            elif 'has already been downloaded' in line:
                progress(0.99, 'Это видео уже скачано')
    th = threading.Thread(target=reader, daemon=True); th.start()
    while p.poll() is None:
        if cancel():
            p.kill(); p.wait(); th.join(2)
            raise Cancelled()
        time.sleep(0.2)
    th.join(5)
    tail = '\n'.join(state['tail'])
    if p.returncode == 0 and state['file'] and os.path.isfile(state['file']):
        progress(1.0, 'Скачано'); return state['file']
    if p.returncode == 0:   # already downloaded earlier: find the file by the id in its name
        m = re.search(r'\[download\] (.+?) has already been downloaded', tail)
        if m and os.path.isfile(m.group(1)): return m.group(1)
    msg = _friendly(tail)
    permanent = any(k in msg for k in ('приватное', 'возрасту', 'спонсоров', 'стране', 'удалено', 'не поддерживается', 'трансляция',
                                         'Премьера', 'интернет', 'место'))
    if retry_update and not permanent and not cancel():
        progress(0.0, 'Обновляю загрузчик yt-dlp и пробую ещё раз…')
        if update_ytdlp():
            return download(url, folder, progress, cancel, retry_update=False)
    if is_youtube(url) and not deno_installed():
        msg += ' Для YouTube нужен компонент Deno — программа предложит его установить.'
    raise DownloadError(msg)
