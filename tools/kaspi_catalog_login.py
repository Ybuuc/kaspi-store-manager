# ruff: noqa: E402
"""Interactive local Kaspi login. Passwords/SMS are entered by the operator only."""
import json
import argparse
import secrets
import re
from contextlib import contextmanager
import sqlite3
import sys
import time
from pathlib import Path
from datetime import datetime, timezone

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from playwright.sync_api import sync_playwright, Error as BrowserError, TimeoutError as BrowserTimeout
from sqlalchemy.exc import SQLAlchemyError
from kaspibot.services.sync_schedule import Deferred as SyncDeferred
from tools.setup_local_catalog import provision
from kaspibot.services.catalog_source import atomic_write, refresh_source
from kaspibot.services.cabinet_session import save_session
from kaspibot.services.cabinet_export import export_from_page, ExportError, CABINET, is_closed_error
from kaspibot.services.catalog_download import download_xml
from kaspibot.services.seller_catalog import import_xml
from kaspibot.models import db
from app import create_app


def progress(state, message, **values):
    path = ROOT/'.runtime'/'kaspi-login-status.json'
    atomic_write(path, json.dumps(dict(state=state, message=message,
        updated_at=datetime.now(timezone.utc).isoformat(), **values), ensure_ascii=False).encode())
    print(message, flush=True)


def browser_failure(error):
    """Expose only a category/code; browser messages may contain session URLs."""
    if isinstance(error, BrowserTimeout):
        return ExportError('время загрузки страницы истекло; проверьте доступ к кабинету в Chrome.', 'timeout')
    if is_closed_error(error):
        return ExportError('окно браузера закрыто до завершения входа или выгрузки.', 'interrupted')
    code = re.search(r'\bERR_[A-Z_]+\b', str(error))
    if code:
        return ExportError('ошибка подключения Chrome (' + code[0] + '); проверьте соединение с Kaspi.', 'network_error')
    return ExportError('ошибка браузера при загрузке кабинета; проверьте локальный файл login-diagnostics.json.', 'failed')


def wait_for_merchant(page, merchant, diagnostics, timeout=600):
    """A verified shop header proves login on any landing page, including orders."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        failure = diagnostics.failure()
        if failure is not None and failure.code != 'needs_login':
            raise failure
        try:
            if any(header.is_visible() for header in page.get_by_text('ID - ' + merchant, exact=True).all()):
                return
            if any(header.is_visible() for header in page.get_by_text(re.compile(r'^ID\s*-\s*\d+$'), exact=True).all()):
                raise ExportError('вход выполнен в другой магазин; сессия не применяется.', 'wrong_merchant')
        except BrowserError as error:
            # SSO redirects invalidate the old DOM context while a locator is read.
            transient = ('Execution context was destroyed', 'Cannot find context with specified id',
                         'Frame was detached', 'Execution context is not available in detached frame')
            if not any(marker in str(error) for marker in transient):
                raise
        page.wait_for_timeout(1000)
    failure = diagnostics.failure()
    if failure is not None:
        raise failure
    raise ExportError('время ожидания входа или загрузки кабинета истекло.', 'timeout')


def prepare_login_context(context, diagnostics, private):
    """Cache only public versioned JS/CSS; keep seller operations read-only."""
    from urllib.parse import urlsplit
    from kaspibot.services.cabinet_export import read_request_allowed
    from kaspibot.services.cabinet_assets import CabinetAssets

    assets = CabinetAssets(private / 'asset-cache')

    def read_only(route):
        url = urlsplit(route.request.url)
        authentication = (url.scheme == 'https'
                          and url.hostname in ('idmc.shop.kaspi.kz', 'idmc.kaspi.kz', 'id.kaspi.kz')
                          and url.port in (None, 443))
        if authentication or read_request_allowed(route.request):
            if not assets.respond(route):
                route.continue_()
        else:
            diagnostics.blocked(route.request)
            route.abort()

    context.route('**/*', read_only)
    context.on('requestfinished', assets.capture)
    return assets


@contextmanager
def export_lease(app, login_only=False):
    from kaspibot.services import sync_schedule as schedule
    owner = secrets.token_hex(16)
    with app.app_context():
        row = schedule.get('xml')
        until = row['cooldown_until']
        deferred_until = until if until and until > schedule.now() else None
        session_only = login_only or deferred_until is not None
        if not session_only:
            schedule.check('xml')
        if not schedule.claim('xml', owner, manual=True, lease_only=session_only):
            raise ExportError('экспорт или вход XML уже выполняется; дождитесь завершения.')
        if not session_only:
            schedule.put('xml', state='needs_login', message='Ожидается вход в отдельном локальном окне Kaspi.')
    try:
        yield deferred_until
    except ExportError as error:
        if not session_only and error.code != 'rate_limited':
            kind = ('needs_login' if error.code == 'needs_login' else
                    'temporary_error' if error.code in ('timeout', 'network_error', 'response_error', 'interrupted') else 'failed')
            with app.app_context():
                schedule.finish('xml', kind, errors=1, message=str(error))
        raise
    except Exception:
        if not session_only:
            with app.app_context():
                schedule.finish('xml', 'failed', errors=1, message='Локальный вход или экспорт не завершён; прежний XML сохранён.')
        raise
    finally:
        with app.app_context():
            schedule.release('xml', owner)


def main(login_only=False):
    from kaspibot.services import sync_schedule as schedule
    private = ROOT/'.local-catalog'
    provision(private)  # Restricts the folder ACL before writing session credentials.
    app = create_app(dict(TESTING=True, KASPI_CATALOG_EXPORT=True))
    merchant = app.config.get('KASPI_CATALOG_MERCHANT_ID', '').strip()
    if not merchant:
        with sqlite3.connect(Path(app.config['DATABASE']).as_uri()+'?mode=ro', uri=True) as connection:
            row = connection.execute('SELECT merchant_id FROM seller_catalog_imports ORDER BY source_date DESC,id DESC LIMIT 1').fetchone()
        merchant = row[0] if row else ''
        app.config['KASPI_CATALOG_MERCHANT_ID'] = merchant
    if not merchant.isascii() or not merchant.isdigit():
        raise ExportError('укажите числовой KASPI_CATALOG_MERCHANT_ID для вашего магазина.')
    session_file = private/'kaspi-session.json'
    from kaspibot.services.cabinet_diagnostics import CabinetDiagnostics
    diagnostics = CabinetDiagnostics()
    with export_lease(app, login_only=login_only) as deferred_until, sync_playwright() as runtime:
        browser = None
        assets = None
        try:
            browser = runtime.chromium.launch(channel='chrome', headless=False)
            options = dict(accept_downloads=True, viewport={'width':1366,'height':900}, ignore_https_errors=False, service_workers='block')
            if session_file.is_file():
                options['storage_state'] = str(session_file)
            context = browser.new_context(**options)
            assets = prepare_login_context(context, diagnostics, private)
            context.set_default_timeout(10000)
            page = context.new_page()
            page.on('response',diagnostics.response)
            page.on('requestfailed',diagnostics.request_failed)
            progress('waiting_login', 'Войдите в открытом отдельном окне Kaspi. Пароль и SMS вводите только там.')
            page.on('pageerror', diagnostics.script_error)
            page.goto(CABINET, wait_until='commit', timeout=30000)
            diagnostics.mark('navigation_committed')
            try:
                wait_for_merchant(page, merchant, diagnostics)
            except ExportError as error:
                if error.code == 'rate_limited':
                    from kaspibot.services import sync_schedule as schedule
                    with app.app_context():
                        schedule.defer('xml', header=error.retry_after)
                raise
            diagnostics.mark('merchant_verified')
            # Preserve a verified login even if the next navigation/export fails.
            save_session(context, session_file)
            if login_only or deferred_until is not None:
                if deferred_until is not None:
                    progress('authenticated', 'Сессия своего магазина сохранена. XML не запрашивался: действует пауза экспорта. Дождитесь обновления по расписанию.',
                             retry_at=deferred_until.isoformat() + 'Z')
                else:
                    with app.app_context():
                        if schedule.get('xml')['state'] == 'needs_login':
                            schedule.put('xml', state='waiting', message='Сессия магазина проверена; ожидание плановой выгрузки.')
                    progress('authenticated', 'Сессия своего магазина сохранена. XML не запрашивался; расписание сохранено.')
                return
            progress('authenticated', 'Сессия своего магазина сохранена. Проверяется XML-выгрузка.')
            with app.app_context():
                try:
                    from kaspibot.services import sync_schedule as schedule
                    schedule.put('xml',state='running',message='Проверка выгрузки после входа.')
                    # export_from_page owns these listeners during export.
                    for event, listener in (('response', diagnostics.response),
                                            ('requestfailed', diagnostics.request_failed),
                                            ('pageerror', diagnostics.script_error)):
                        page.remove_listener(event, listener)
                    content = export_from_page(context, page, merchant,
                        on_authenticated=lambda:save_session(context,session_file), diagnostics=diagnostics)
                    save_session(context,session_file)
                except ExportError as error:
                    if error.code=='rate_limited':
                        from kaspibot.services.sync_schedule import defer
                        defer('xml',header=error.retry_after)
                    raise
            with app.app_context():
                publication = refresh_source(content)
                try:
                    served = download_xml(app.config['KASPI_CATALOG_URL'], allow_local=app.config['KASPI_ALLOW_LOCAL_CATALOG'],
                                          ca_bundle=app.config.get('KASPI_CATALOG_CA_BUNDLE'))
                    if served != content:
                        raise ExportError('локальный HTTPS-сервер вернул другой файл.')
                    result = import_xml(served)
                except Exception:
                    publication.rollback()
                    raise
                publication.accept()
                schedule.finish('xml','imported',result['offers'],message='Выгрузка после входа подтверждена и импортирована.')
                db.session.remove()
                db.engine.dispose()
            progress('ready', 'Свежий XML получен, опубликован через HTTPS и импортирован.',
                     offers=result['offers'], duplicate=result['duplicate'])
        except BrowserError as error:
            raise browser_failure(error) from None
        finally:
            if assets is not None:
                diagnostics.asset_cache = dict(hits=assets.hits, saved=assets.saved)
            diagnostics.save(private / 'login-diagnostics.json')
            failed = sys.exc_info()[0] is not None
            try:
                if 'context' in locals():
                    try:
                        context.unroute_all(behavior='wait')
                        if assets is not None:
                            context.remove_listener('requestfinished', assets.capture)
                        context.close()
                    except BrowserError as error:
                        if not failed and not is_closed_error(error):
                            raise browser_failure(error) from None
            finally:
                failed = failed or sys.exc_info()[0] is not None
                try:
                    if browser is not None:
                        browser.close()
                except BrowserError as error:
                    if not failed and not is_closed_error(error):
                        raise browser_failure(error) from None



if __name__ == '__main__':
    try:
        parser=argparse.ArgumentParser(description=__doc__)
        parser.add_argument("--login-only",action="store_true",help="Validate own merchant and save session without exporting XML")
        main(login_only=parser.parse_args().login_only)
    except ExportError as error:
        progress(error.code, str(error))
        sys.exit(1)
    except BrowserError as error:
        failure = browser_failure(error)
        progress(failure.code, str(failure))
        sys.exit(1)
    except SyncDeferred:
        progress('deferred', 'Экспорт XML отложен расписанием. Для входа без экспорта используйте --login-only.')
        sys.exit(1)
    except (OSError, ValueError, SQLAlchemyError):
        progress('failed', 'Не удалось завершить локальный вход или экспорт. Прежние данные сохранены.')
        sys.exit(1)

    except Exception:
        progress('failed', 'Внутренняя ошибка локального экспортёра; сессия и прежний XML сохранены.')
        sys.exit(1)
