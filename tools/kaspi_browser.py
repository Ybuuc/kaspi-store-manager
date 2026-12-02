# ruff: noqa: E402
"""Open the dedicated persistent Kaspi Chrome and checkpoint its verified login."""
import os
import sqlite3
import sys
import time
from pathlib import Path
from contextlib import closing
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from playwright.sync_api import Error as BrowserError
from kaspibot.services.cabinet_browser import persistent_cabinet, enable_profile
from kaspibot.services.cabinet_export import CABINET, ExportError, is_closed_error
from kaspibot.services.cabinet_session import save_session
from kaspibot.services.cabinet_assets import CabinetAssets
from kaspibot.services.cabinet_diagnostics import CabinetDiagnostics
from kaspibot.settings import local_settings
from tools.kaspi_catalog_login import wait_for_merchant, browser_failure, progress
from tools.setup_local_catalog import provision


def configured_merchant(root):
    settings = local_settings(root)
    merchant = os.environ.get('KASPI_CATALOG_MERCHANT_ID', settings.get('KASPI_CATALOG_MERCHANT_ID', '')).strip()
    if not merchant:
        database = Path(os.environ.get('KASPIBOT_DATABASE') or settings.get('KASPIBOT_DATABASE') or root / 'app.db')
        if not database.is_absolute():
            database = root / database
        with closing(sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True)) as connection:
            row = connection.execute('SELECT merchant_id FROM seller_catalog_imports ORDER BY source_date DESC,id DESC LIMIT 1').fetchone()
        merchant = row[0] if row else ''
    if not merchant.isascii() or not merchant.isdigit():
        raise ExportError('укажите числовой KASPI_CATALOG_MERCHANT_ID вашего магазина.')
    return merchant


def checkpoint(context, page, merchant, session_file):
    if any(h.is_visible() for h in page.get_by_text('ID - ' + merchant, exact=True).all()):
        save_session(context, session_file)
        enable_profile(session_file)
        return True
    return False


def main():
    private = ROOT / '.local-catalog'
    provision(private)
    merchant = configured_merchant(ROOT)
    session_file = private / 'kaspi-session.json'
    diagnostics = CabinetDiagnostics()
    assets = CabinetAssets(private / "asset-cache")
    try:
        with persistent_cabinet(session_file, headless=False) as context:
            page = next((p for p in context.pages if urlsplit(p.url).hostname in
                         ('kaspi.kz', 'mc.shop.kaspi.kz', 'idmc.shop.kaspi.kz', 'idmc.kaspi.kz', 'id.kaspi.kz')), None)
            new_page = page is None
            if new_page:
                page = context.new_page()

            def public_asset(route):
                if not assets.respond(route):
                    route.continue_()

            page.route('https://kaspi.kz/mc/assets/**', public_asset)
            page.on('requestfinished', assets.capture)
            page.on('response', diagnostics.response)
            page.on('requestfailed', diagnostics.request_failed)
            page.on('pageerror', diagnostics.script_error)
            if new_page:
                page.goto(CABINET, wait_until='commit', timeout=30000)
            progress('waiting_login', 'Открыт постоянный кабинет Kaspi. При необходимости войдите вручную. Основной профиль Chrome не используется.')
            wait_for_merchant(page, merchant, diagnostics)
            save_session(context, session_file)
            enable_profile(session_file)
            progress('authenticated', 'Сессия своего магазина сохранена в постоянном профиле. Кабинетом можно пользоваться; XML обновляется отдельно по расписанию.')
            next_save = time.monotonic() + 30
            while not page.is_closed():
                try:
                    page.wait_for_timeout(1000)
                    if time.monotonic() >= next_save:
                        checkpoint(context, page, merchant, session_file)
                        next_save = time.monotonic() + 30
                except BrowserError as error:
                    if is_closed_error(error):
                        break
                    if 'Execution context was destroyed' not in str(error):
                        raise
    finally:
        diagnostics.asset_cache = dict(hits=assets.hits, saved=assets.saved)
        diagnostics.save(private / 'browser-diagnostics.json')


if __name__ == '__main__':
    try:
        main()
    except ExportError as error:
        progress(error.code, str(error))
        sys.exit(1)
    except BrowserError as error:
        failure = browser_failure(error)
        progress(failure.code, str(failure))
        sys.exit(1)
    except KeyboardInterrupt:
        print('Наблюдение остановлено. Отдельный Chrome можно закрыть вручную; сохранённая сессия остаётся локально.')
    except (OSError, ValueError):
        progress('failed', 'Не удалось открыть постоянный кабинет; профиль и прежний XML сохранены.')
        sys.exit(1)
