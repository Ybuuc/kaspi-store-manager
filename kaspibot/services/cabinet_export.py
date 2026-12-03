"""Read the seller's own XML via the observed cabinet export UI, in a private session."""
import json
import re
import tempfile
import time
import random
import os
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright, Error as BrowserError, TimeoutError as BrowserTimeout

LIMIT = 16 * 1024 * 1024
CABINET = 'https://kaspi.kz/mc/#/products'
EXPORT_PATH = '/offers/api/v1/offer/export/'


class ExportError(ValueError):
    def __init__(self, message, code='failed', retry_after=None):
        super().__init__('Источник XML: ' + message)
        self.code = code
        self.retry_after = retry_after


def allowed_file_url(value):
    try:
        url = urlsplit(value)
        return (url.scheme == 'https' and url.hostname in ('kaspi.kz', 'mc.shop.kaspi.kz')
                and url.port in (None, 443) and url.username is None and url.password is None
                and not url.fragment and not any(ord(c) < 33 for c in value))
    except (ValueError, TypeError, AttributeError):
        return False


def download_links(value):
    """Use only actual file links returned by the observed export operation."""
    result = []
    if isinstance(value, dict):
        for key, item in value.items():
            if key in ('url', 'downloadUrl', 'download_url', 'fileUrl') and isinstance(item, str) and allowed_file_url(item):
                result.append(item)
            elif isinstance(item, (dict, list)):
                result.extend(download_links(item))
    elif isinstance(value, list):
        for item in value:
            result.extend(download_links(item))
    return result


def read_request_allowed(request):
    if request.method in ('GET', 'HEAD', 'OPTIONS'):
        return True
    url = urlsplit(request.url)
    if request.method != 'POST' or url.scheme != 'https' or url.hostname != 'mc.shop.kaspi.kz':
        return False
    if url.path == EXPORT_PATH + 'trigger':
        return True  # Creates only a downloadable export, never an offer update.
    if url.path == '/mc/facade/graphql':
        try:
            payload = request.post_data_json
            query = payload.get('query', '')
            return (payload.get('operationName') in ('getMerchant', 'getOrderCounters')
                    and isinstance(query, str) and re.match(r'^\s*query\b', query) is not None
                    and re.search(r'\b(mutation|subscription)\b', query) is None)
        except (ValueError, AttributeError, TypeError):
            return False
    if url.path == '/pricefeed/upload/merchant/upload/configuration':
        # Observed cabinet read: POST with no body. Never allow configuration values.
        return request.post_data in (None, '', 'null')
    return url.path in {
        '/bff/offer-view/v2/list',
        '/offers/api/v2/offer/filters/categories', '/offers/api/v2/offer/filters/brands',
        '/offers/api/v2/offer/filters/card', '/offers/api/v2/offer/filters/stock',
        '/offers/api/v2/offer/filters/discounts',
    }


def is_xml(content):
    return isinstance(content, bytes) and b'<kaspi_catalog' in content[:4096].replace(b'\x00', b'')


def export_from_page(context, page, merchant_id, timeout=180, on_authenticated=None, diagnostics=None):
    """Click only the documented export control; never edit or upload seller data."""
    from kaspibot.services.seller_catalog import parse_xml
    from flask import has_app_context
    if has_app_context():
        from kaspibot.services.sync_schedule import check
        check('xml')
    from kaspibot.services.cabinet_diagnostics import CabinetDiagnostics
    diagnostics=diagnostics or CabinetDiagnostics()
    deadline = time.monotonic() + timeout
    downloads, bodies, links, observations = [], [], [], []

    def remaining_ms(cap):
        return max(1, min(cap, int((deadline - time.monotonic()) * 1000)))

    def observe(response):
        url = urlsplit(response.url)
        if url.hostname != 'mc.shop.kaspi.kz' or not url.path.startswith(EXPORT_PATH):
            return
        observations.append({'operation': url.path.rsplit('/', 1)[-1], 'status': response.status})
        try:
            length = int(response.headers.get('content-length', '0'))
            if response.status != 200 or length > LIMIT:
                return
            data = response.body()
            if len(data) > LIMIT:
                return
            if is_xml(data):
                bodies.append(data)
            else:
                payload = json.loads(data)
                observations[-1]['fields'] = list(payload) if isinstance(payload, dict) else type(payload).__name__
                links.extend(download_links(payload))
        except BrowserError as error:
            if not (page.is_closed() and is_closed_error(error)):
                raise
        except (ValueError,TypeError):
            pass

    page.on('requestfailed', diagnostics.request_failed)
    page.on('pageerror', diagnostics.script_error)
    page.on('response', diagnostics.response)
    page.on('response', observe)
    def on_download(download):
        downloads.append(download)
    page.on('download', on_download)
    try:
        # A cold cabinet loads many module chunks. DOMContentLoaded can wait for
        # these imports, so a 30-second document wait incorrectly rejected valid auth.
        page.goto(CABINET, wait_until='commit', timeout=min(timeout*1000, 30000))
        diagnostics.mark('navigation_committed')
        action = page.get_by_role('button', name='Действия с файлами')
        try:
            # Reserve time for trigger/download while keeping the entire cycle bounded.
            readiness_ms=max(1,min(120000,int((deadline-time.monotonic()-min(30,timeout/3))*1000)))
            action.wait_for(state='visible', timeout=readiness_ms)
            diagnostics.mark('cabinet_ready')
        except BrowserTimeout:
            failure=diagnostics.failure()
            if failure is not None:
                raise failure from None
            if 'login' in page.url or 'idmc.' in page.url:
                raise ExportError('сессия кабинета истекла; выполните локальный вход заново.', 'needs_login') from None
            raise ExportError('страница экспорта не загрузилась вовремя; проверка будет повторена.', 'timeout') from None
        # Match the account displayed by the cabinet, not a guessed merchant endpoint.
        headers = page.get_by_text('ID - ' + merchant_id, exact=True).all()
        if not any(header.is_visible() for header in headers):
            raise ExportError('вход выполнен в другой магазин; экспорт не применяется.', 'wrong_merchant')
        diagnostics.mark('merchant_verified')
        if on_authenticated is not None:
            on_authenticated()
        action.click(timeout=remaining_ms(10000))
        # The cabinet can download its previous file even when the new export is
        # rejected (for example HTTP 429). Require this click's successful trigger
        # before accepting any downloaded bytes as a newly requested export.
        downloads.clear()
        bodies.clear()
        links.clear()
        observations.clear()
        def is_trigger(response):
            url = urlsplit(response.url)
            return url.hostname == 'mc.shop.kaspi.kz' and url.path == EXPORT_PATH + 'trigger'
        try:
            with page.expect_response(is_trigger, timeout=remaining_ms(45000)) as triggered:
                page.get_by_text('Скачать прайс-лист в XML', exact=True).click(timeout=remaining_ms(10000))
        except BrowserTimeout:
            failure = diagnostics.failure()
            if failure is not None:
                raise failure from None
            # The click may have reached Kaspi. Do not trigger another export in this cycle.
            raise ExportError('не получено подтверждение запуска выгрузки; прежний XML сохранён.',
                              'trigger_unconfirmed') from None
        diagnostics.mark('export_trigger_received')
        trigger_status = triggered.value.status
        if trigger_status == 429:
            raise ExportError('Kaspi ограничил частоту экспорта (HTTP 429). Сохранён предыдущий XML; следующая попытка по расписанию.', 'rate_limited',triggered.value.headers.get('retry-after'))
        if trigger_status == 401:
            raise ExportError('кабинет отклонил сессию экспорта; выполните локальный вход.', 'needs_login')
        if trigger_status == 403:
            raise ExportError('кабинет запретил создание выгрузки (HTTP 403); проверьте доступ магазина.', 'response_error')
        if not 200 <= trigger_status < 300:
            raise ExportError('Kaspi не подтвердил создание новой выгрузки; предыдущий XML сохранён.', 'response_error')
        attempted = set()
        while time.monotonic() < deadline:
            if downloads:
                with tempfile.TemporaryDirectory() as directory:
                    path = Path(directory)/'export.xml'
                    downloads[0].save_as(path)
                    if path.stat().st_size > LIMIT:
                        raise ExportError('выгрузка больше 16 МиБ; прежний файл сохранён.')
                    bodies.append(path.read_bytes())
                break
            if bodies:
                break
            for url in list(links):
                if url in attempted:
                    continue
                attempted.add(url)
                if time.monotonic() >= deadline:
                    break
                try:
                    response = context.request.get(url, max_redirects=0, timeout=remaining_ms(5000))
                except BrowserTimeout:
                    continue  # The UI may still deliver the file independently.
                if response.status == 429:
                    raise ExportError('Kaspi ограничил скачивание (HTTP 429); прежний XML сохранён.',
                                      'rate_limited', response.headers.get('retry-after'))
                if response.status == 200:
                    data = response.body()
                    if len(data) <= LIMIT and is_xml(data):
                        bodies.append(data)
                        break
            if any(row['status'] == 401 for row in observations):
                raise ExportError('кабинет отклонил сессию экспорта; выполните локальный вход.', 'needs_login')
            if any(row['status'] == 403 for row in observations):
                raise ExportError('кабинет запретил создание выгрузки (HTTP 403); проверьте доступ магазина.', 'response_error')
            page.wait_for_timeout(250)
        if not bodies:
            error = ExportError('Kaspi не вернул XML за отведённое время; прежний файл сохранён.','timeout')
            error.observations = observations
            raise error
        content = bodies[0]
        payload = parse_xml(content)
        if payload['merchant_id'] != merchant_id:
            raise ExportError('XML принадлежит другому магазину; прежний файл сохранён.', 'wrong_merchant')
        diagnostics.mark('xml_received')
        return content
    finally:
        page.remove_listener('requestfailed', diagnostics.request_failed)
        page.remove_listener('pageerror', diagnostics.script_error)
        page.remove_listener('response', diagnostics.response)
        page.remove_listener('response', observe)
        page.remove_listener('download', on_download)


def is_closed_error(error):
    return 'Target page, context or browser has been closed' in str(error) or 'Browser has been closed' in str(error)


def _fetch_export_once(session_path, merchant_id, timeout=180):
    from kaspibot.services.cabinet_browser import profile_enabled
    if profile_enabled(session_path):
        return _fetch_shared_export_once(session_path, merchant_id, timeout)
    if not Path(session_path).is_file():
        raise ExportError('нужен вход в локальном окне: запустите tools/kaspi_catalog_login.py.', 'needs_login')
    if not merchant_id or not merchant_id.isascii() or not merchant_id.isdigit():
        raise ExportError('настройте KASPI_CATALOG_MERCHANT_ID.')
    try:
        with sync_playwright() as browser_runtime:
            from flask import current_app,has_app_context
            channel=current_app.config['KASPI_CATALOG_BROWSER_CHANNEL'] if has_app_context() else ('chrome' if os.name=='nt' else 'chromium')
            browser = browser_runtime.chromium.launch(channel=None if channel=='chromium' else channel, headless=True)
            from kaspibot.services.cabinet_diagnostics import CabinetDiagnostics
            diagnostics=CabinetDiagnostics()
            from kaspibot.services.cabinet_assets import CabinetAssets
            assets=CabinetAssets(Path(session_path).parent/'asset-cache')
            context = None
            closing = False
            try:
                context = browser.new_context(storage_state=str(session_path), accept_downloads=True,
                                              viewport={'width': 1366, 'height': 900}, ignore_https_errors=False, service_workers='block')
                context.set_default_timeout(10000)
                # Some observed cabinet READ operations use POST. Keep an exact allowlist.
                def read_only(route):
                    try:
                        if not read_request_allowed(route.request):
                            diagnostics.blocked(route.request)
                            route.abort()
                        elif route.request.resource_type in ('image','font','media'):
                            route.abort()
                        elif not assets.respond(route):
                            route.continue_()
                    except BrowserError as error:
                        if not (closing and is_closed_error(error)):
                            raise
                context.route('**/*', read_only)
                context.on('requestfinished',assets.capture)
                from kaspibot.services.cabinet_session import save_session
                # A valid cabinet navigation may refresh auth even when export gets 429.
                # Save only after export_from_page verifies this exact merchant.
                result = export_from_page(context, context.new_page(), merchant_id, timeout,
                    on_authenticated=lambda:save_session(context,session_path),diagnostics=diagnostics)
                save_session(context,session_path)
                return result
            finally:
                diagnostics.asset_cache=dict(hits=assets.hits,saved=assets.saved)
                diagnostics.save(Path(session_path).parent/"source-diagnostics.json")
                closing=True
                try:
                    if context is not None:
                        try:
                            # Drain in-flight routes while the context is alive, then close it.
                            context.unroute_all(behavior='wait')
                            context.remove_listener('requestfinished',assets.capture)
                            context.close()
                        except BrowserError as error:
                            if not is_closed_error(error):
                                raise
                finally:
                    try:
                        browser.close()
                    except BrowserError as error:
                        if not is_closed_error(error):
                            raise
    except ExportError:
        raise
    except BrowserTimeout:
        raise ExportError('Kaspi не ответил вовремя; прежний каталог сохранён.', 'timeout') from None
    except BrowserError as error:
        if is_closed_error(error):
            raise ExportError('Браузер экспорта был закрыт; сохранённый XML доступен.','interrupted') from None
        # Inspect only the error category; never expose an embedded URL/session.
        if 'net::ERR_' in str(error):
            raise ExportError('соединение с Kaspi временно недоступно.', 'network_error') from None
        raise ExportError('не удалось выполнить экспорт; проверьте локальный вход, Chrome и сеть.') from None
    except (OSError, ValueError):
        raise ExportError('не удалось прочитать локальную сессию или сохранить выгрузку.') from None


def fetch_export(session_path, merchant_id, timeout=180):
    deadline = time.monotonic() + timeout
    for attempt in range(2):
        remaining = max(1, int(deadline - time.monotonic()))
        try:
            return _fetch_export_once(session_path, merchant_id, timeout=remaining)
        except ExportError as error:
            if error.code not in ('timeout', 'network_error') or attempt or deadline-time.monotonic() < 20:
                raise
            time.sleep(1+random.uniform(0,.5))
    raise ExportError('выгрузка не завершена; следующая попытка по расписанию.')


def _fetch_shared_export_once(session_path, merchant_id, timeout=180):
    from flask import current_app, has_app_context
    from kaspibot.services.cabinet_browser import persistent_cabinet
    from kaspibot.services.cabinet_assets import CabinetAssets
    from kaspibot.services.cabinet_diagnostics import CabinetDiagnostics
    from kaspibot.services.cabinet_session import save_session

    if not merchant_id or not merchant_id.isascii() or not merchant_id.isdigit():
        raise ExportError('настройте KASPI_CATALOG_MERCHANT_ID.')
    channel = current_app.config['KASPI_CATALOG_BROWSER_CHANNEL'] if has_app_context() else ('chrome' if os.name == 'nt' else 'chromium')
    diagnostics = CabinetDiagnostics()
    assets = CabinetAssets(Path(session_path).parent / 'asset-cache')
    try:
        with persistent_cabinet(session_path, headless=True, channel=channel) as context:
            page = context.new_page()
            closing = False
            try:
                # Filter only our export tab. Human tabs keep their own navigation.
                cdp = context.new_cdp_session(page)
                cdp.send('Network.setBypassServiceWorker', {'bypass': True})
                page.set_default_timeout(10000)

                def read_only(route):
                    try:
                        if not read_request_allowed(route.request):
                            diagnostics.blocked(route.request)
                            route.abort()
                        elif route.request.resource_type in ('image', 'font', 'media'):
                            route.abort()
                        elif not assets.respond(route):
                            route.continue_()
                    except BrowserError as error:
                        if not (closing and is_closed_error(error)):
                            raise

                page.route('**/*', read_only)
                page.on('requestfinished', assets.capture)
                content = export_from_page(context, page, merchant_id, timeout,
                    on_authenticated=lambda: save_session(context, session_path), diagnostics=diagnostics)
                save_session(context, session_path)
                return content
            finally:
                closing = True
                try:
                    if not page.is_closed():
                        page.unroute_all(behavior='wait')
                        page.remove_listener('requestfinished', assets.capture)
                        page.close()
                except BrowserError as error:
                    if not is_closed_error(error):
                        raise
    except ExportError:
        raise
    except BrowserTimeout:
        raise ExportError('Kaspi не ответил вовремя; прежний каталог сохранён.', 'timeout') from None
    except BrowserError as error:
        code = 'interrupted' if is_closed_error(error) else 'network_error' if 'net::ERR_' in str(error) else 'failed'
        raise ExportError('не удалось прочитать XML через отдельный кабинет; проверьте Chrome и вход.', code) from None
    except (OSError, ValueError):
        raise ExportError('не удалось открыть постоянный профиль или сохранить сессию.') from None
    finally:
        diagnostics.asset_cache = dict(hits=assets.hits, saved=assets.saved)
        diagnostics.save(Path(session_path).parent / 'source-diagnostics.json')
