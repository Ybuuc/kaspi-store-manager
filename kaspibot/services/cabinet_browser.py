"""One dedicated Chrome profile shared by manual tabs and read-only XML tabs."""
import json
import os
import re
import shutil
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path

from playwright.sync_api import Error as BrowserError, sync_playwright

from kaspibot.services.cabinet_export import ExportError


def profile_enabled(session_path):
    marker = Path(session_path).parent / 'chrome-profile-ready.json'
    try:
        return json.loads(marker.read_text(encoding='utf-8')) == {'version': 1}
    except (OSError, ValueError):
        return False


def enable_profile(session_path):
    from kaspibot.services.catalog_source import atomic_write
    atomic_write(Path(session_path).parent / 'chrome-profile-ready.json', b'{"version":1}')


def debug_endpoint(profile):
    try:
        lines = (Path(profile) / 'DevToolsActivePort').read_text(encoding='ascii').splitlines()
        port = int(lines[0])
        if len(lines) == 2 and 1024 <= port <= 65535 and re.fullmatch(r'/devtools/browser/[0-9a-fA-F-]{16,80}', lines[1]):
            return 'ws://127.0.0.1:' + str(port) + lines[1]
    except (OSError, ValueError, IndexError):
        pass
    return None


def chrome_executable(runtime, channel):
    if channel == 'chromium':
        candidate = Path(runtime.chromium.executable_path)
        if candidate.is_file():
            return str(candidate)
    elif channel == 'chrome':
        for base in (os.environ.get('PROGRAMFILES'), os.environ.get('PROGRAMFILES(X86)'), os.environ.get('LOCALAPPDATA')):
            if base:
                candidate = Path(base) / 'Google/Chrome/Application/chrome.exe'
                if candidate.is_file():
                    return str(candidate)
        for name in ('google-chrome', 'google-chrome-stable', 'chrome'):
            candidate = shutil.which(name)
            if candidate:
                return candidate
    raise ExportError('не найден установленный Chrome для отдельного профиля.', 'browser_unavailable')


@contextmanager
def startup_lock(private, timeout=30):
    # OS locks are released on process death; never delete a Chrome lock file.
    lock = (Path(private) / 'chrome-startup.lock').open('a+b')
    try:
        if lock.tell() == 0:
            lock.write(b'0')
            lock.flush()
        deadline = time.monotonic() + timeout
        while True:
            try:
                lock.seek(0)
                if os.name == 'nt':
                    import msvcrt
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise ExportError('отдельный Chrome запускается другим процессом; повторите позже.', 'profile_busy') from None
                time.sleep(.1)
        try:
            yield
        finally:
            lock.seek(0)
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
    finally:
        lock.close()


def connect(runtime, profile):
    endpoint = debug_endpoint(profile)
    if endpoint:
        try:
            return runtime.chromium.connect_over_cdp(endpoint, timeout=1500)
        except BrowserError:
            pass  # A closed Chrome leaves a stale DevToolsActivePort file.
    return None


def restore_session_cookies(context, session_path):
    """Chrome may discard session cookies on exit; never replace newer live ones."""
    if not profile_enabled(session_path):
        return
    try:
        state = json.loads(Path(session_path).read_text(encoding='utf-8'))
        existing = {(c['name'], c['domain'], c['path']) for c in context.cookies()}
        cookies = [c for c in state.get('cookies', []) if c.get('expires') == -1
                   and (c['name'], c['domain'], c['path']) not in existing]
        if cookies:
            context.add_cookies(cookies)
    except (OSError, ValueError, KeyError, TypeError):
        raise ExportError('не удалось прочитать сохранённые cookies отдельного кабинета.', 'session_error') from None


@contextmanager
def persistent_cabinet(session_path, *, headless=True, channel='chrome'):
    private = Path(session_path).parent
    private.mkdir(parents=True, exist_ok=True)
    profile = private / 'chrome-profile'
    profile.mkdir(exist_ok=True)
    process = None
    browser = None
    with sync_playwright() as runtime:
        try:
            with startup_lock(private):
                browser = connect(runtime, profile)
                if browser is None:
                    command = [chrome_executable(runtime, channel), '--user-data-dir=' + str(profile.resolve()),
                               '--remote-debugging-address=127.0.0.1', '--remote-debugging-port=0',
                               '--no-first-run', '--no-default-browser-check', '--disable-background-mode',
                               '--window-size=1366,900']
                    if headless:
                        command.append('--headless=new')
                    command.append('about:blank')
                    process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    deadline = time.monotonic() + 30
                    while browser is None and time.monotonic() < deadline:
                        if process.poll() is not None:
                            raise ExportError('профиль Chrome занят окном без локального управления; закройте только отдельный кабинет и повторите.', 'profile_busy')
                        browser = connect(runtime, profile)
                        if browser is None:
                            time.sleep(.2)
                    if browser is None:
                        raise ExportError('отдельный Chrome не запустился вовремя.', 'timeout')
            if not browser.contexts:
                raise ExportError('недоступен контекст отдельного Chrome.', 'browser_unavailable')
            if not headless and process is None:
                info = browser.new_browser_cdp_session().send('Browser.getVersion')
                if 'HeadlessChrome/' in info.get('userAgent', ''):
                    raise ExportError('фоновая выгрузка использует закрытый профиль; дождитесь её завершения и откройте кабинет снова.', 'profile_busy')
            context = browser.contexts[0]
            if process is not None:
                restore_session_cookies(context, session_path)
            yield context
        finally:
            # Never close a browser attached to the user's already open cabinet.
            # Stopping Playwright disconnects CDP; only an owned headless process exits.
            if process is not None and (headless or browser is None):
                if browser is not None and process.poll() is None:
                    try:
                        browser.new_browser_cdp_session().send('Browser.close')
                    except BrowserError:
                        pass
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.terminate()
                    process.wait(timeout=5)
