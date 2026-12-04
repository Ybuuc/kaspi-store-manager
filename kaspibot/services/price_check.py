"""Bounded public offer observations; merchant IDs identify the shop, not its name."""
import asyncio
import json
from urllib.parse import urljoin, urlsplit, parse_qs

from kaspibot.services.kaspi_parser import extract_product_id, product_url, parse_price, calculate_new_price, DEFAULT_RULES

MESSAGES = {
    'offers_unavailable': 'Предложения продавцов не загрузились. Проверьте город и доступность карточки.',
    'access_blocked': 'Kaspi ограничил доступ к предложениям. Повторная проверка остановлена.',
    'rate_limited': 'Kaspi ограничил частоту запросов. Повторная проверка остановлена.',
    'wrong_product': 'Открылась другая карточка Kaspi. Цена не подтверждена.',
    'our_offer_missing': 'Предложение вашего магазина не найдено для выбранного города.',
    'our_sku_mismatch': 'SKU предложения магазина отличается от проверяемого SKU. Цена не подтверждена.',
    'invalid_target': 'Нет подтверждённой привязки товара. Проверка пропущена.',
}


class PriceSourceError(ValueError):
    def __init__(self, code, retry_after=None):
        super().__init__(MESSAGES[code])
        self.code = code
        self.retry_after = retry_after


def pause_state():
    import time
    from pathlib import Path
    from flask import current_app, has_app_context
    if not has_app_context():
        return dict(next_attempt=0, active=False)
    try:
        state = json.loads((Path(current_app.config['DATABASE']).parent/'.local-catalog/price-parser-state.json').read_text(encoding='utf-8'))
        state['active'] = state.get('next_attempt', 0) > time.time()
        return state
    except (OSError, ValueError, TypeError):
        return dict(next_attempt=0, active=False)


def check_pause():
    state = pause_state()
    if state['active']:
        raise PriceSourceError(state.get('reason', 'rate_limited'))


def save_pause(error):
    import time
    from pathlib import Path
    from datetime import datetime, timezone
    from flask import current_app, has_app_context
    from kaspibot.services.sync_schedule import retry_after
    from kaspibot.services.catalog_source import atomic_write
    if not has_app_context():
        return
    deadline = retry_after(error.retry_after)
    seconds = (deadline-datetime.now(timezone.utc).replace(tzinfo=None)).total_seconds() if deadline else 900
    state = dict(next_attempt=max(pause_state().get('next_attempt', 0), time.time()+max(1, seconds)), reason=error.code)
    atomic_write(Path(current_app.config['DATABASE']).parent/'.local-catalog/price-parser-state.json',json.dumps(state).encode())


async def sellers(page, url):
    limits = []
    def observe(response):
        parts = urlsplit(response.url)
        if (parts.hostname == 'kaspi.kz' and response.status in (403, 429)
                and ('offer' in parts.path or response.request.resource_type == 'document')):
            limits.append((response.status, response.headers.get('retry-after')))
    page.on('response', observe)
    try:
        try:
            result = await read_sellers(page, url)
        except Exception:
            if limits:
                raise PriceSourceError('rate_limited' if limits[0][0] == 429 else 'access_blocked', limits[0][1]) from None
            raise
        if limits:
            raise PriceSourceError('rate_limited' if limits[0][0] == 429 else 'access_blocked', limits[0][1])
        return result
    finally:
        page.remove_listener('response', observe)


def merchant_from_link(href):
    import re
    url = urlsplit(urljoin('https://kaspi.kz', href or ''))
    match = re.fullmatch(r'/shop/m/([0-9]{1,20})/products/?', url.path)
    if url.scheme != 'https' or url.hostname != 'kaspi.kz' or url.port not in (None, 443) or not match:
        return None, None
    return match[1], (parse_qs(url.query).get('merchantSku') or [None])[0]


async def read_sellers(page, url):
    from playwright.async_api import TimeoutError as BrowserTimeout
    expected = extract_product_id(url)
    response = await page.goto(url, wait_until='domcontentloaded', timeout=45000)
    if response and response.status in (403, 429):
        raise PriceSourceError('rate_limited' if response.status == 429 else 'access_blocked', response.headers.get('retry-after'))
    try:
        await page.locator('.sellers-table__self tbody tr').first.wait_for(timeout=30000)
    except BrowserTimeout:
        raise PriceSourceError('offers_unavailable') from None
    canonical = page.locator('link[rel="canonical"]').first
    canonical_url = await canonical.get_attribute('href') if await canonical.count() else page.url
    if urlsplit(canonical_url).hostname != 'kaspi.kz' or extract_product_id(canonical_url) != expected:
        raise PriceSourceError('wrong_product')
    offers = []
    for row in await page.locator('.sellers-table__self tbody tr').all():
        link = row.locator('.sellers-table__cell a').first
        price = row.locator('.sellers-table__price-cell-text:not(._installments-price)').first
        if not await link.count() or not await price.count():
            continue
        merchant, sku = merchant_from_link(await link.get_attribute('href'))
        value = parse_price(await price.inner_text())
        if merchant and value and value > 0:
            offers.append(dict(seller_name=(await link.inner_text()).strip(), merchant_id=merchant,
                               merchant_sku=sku, price=value))
    if not offers:
        raise PriceSourceError('offers_unavailable')
    return offers


def resource_allowed(url, resource_type):
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or '').lower()
        allowed = host == 'kaspi.kz' or host.endswith('.kaspi.kz') or host in (
            'resources.cdn-kaspi.kz', 'ks-static.cdn-kaspi.kz', 'cdn-kaspi.kz')
        return (parsed.scheme == 'https' and parsed.port in (None, 443) and allowed
                and resource_type not in ('image', 'media', 'font'))
    except ValueError:
        return False


async def collect_targets(config, on_product, on_progress):
    from playwright.async_api import async_playwright
    check_pause()
    targets = config['targets']
    async with async_playwright() as playwright:
        options = dict(headless=config['headless'])
        if config.get('channel') == 'chrome':
            options['channel'] = 'chrome'
        browser = await playwright.chromium.launch(**options)
        try:
            context = await browser.new_context(locale='ru-RU', viewport=dict(width=1280, height=900))
            async def guard(route):
                if not resource_allowed(route.request.url, route.request.resource_type):
                    await route.abort()
                else:
                    await route.continue_()
            await context.route('**/*', guard)
            page = await context.new_page()
            for number, target in enumerate(targets, 1):
                on_progress(json.dumps(dict(key='Проверка товара %(current)s из %(total)s', values=dict(current=number, total=len(targets)))))
                item = dict(target, city=config['city'], merchant_id=config['merchant_id'],
                            our_price=None, competitors=[], pricing=None, error=None, error_code=None)
                try:
                    item['url'] = product_url(target['url'], config['city'])
                    offers = await sellers(page, item['url'])
                    item['competitors'] = offers
                    own = [o for o in offers if o['merchant_id'] == config['merchant_id']]
                    exact = [o for o in own if not o.get('merchant_sku') or o['merchant_sku'] == target['sku']]
                    if not exact:
                        raise PriceSourceError('our_sku_mismatch' if own else 'our_offer_missing')
                    item['our_price'] = min(o['price'] for o in exact)
                    rules = config['settings'].get(target['kaspi_id'], DEFAULT_RULES)
                    item['pricing'] = calculate_new_price(item['our_price'], offers, rules['step'], rules['min_price'],
                        rules['max_price'], rules['allow_increase'], rules['fixed_price'], config.get('seller', ''), config['merchant_id'])
                    if item['pricing'] is None:
                        item['pricing'] = dict(action='keep', reason='no_competitors', new_price=item['our_price'])
                except PriceSourceError as error:
                    error_for_pause = error
                    item.update(error=str(error), error_code=error.code)
                except Exception:
                    item.update(error=MESSAGES['offers_unavailable'], error_code='offers_unavailable')
                on_product(item)
                if item['error_code'] in ('access_blocked', 'rate_limited'):
                    save_pause(error_for_pause)
                    raise error_for_pause
                await asyncio.sleep(1)
            on_progress(json.dumps(dict(key='Проверка завершена. Проверено товаров: %(total)s.', values=dict(total=len(targets)))))
        finally:
            await browser.close()


def message(text):
    """Translate presentation only; old observations remain immutable evidence."""
    from kaspibot.i18n import translate as t
    import re
    try:
        value = json.loads(text or '')
        if isinstance(value, dict) and isinstance(value.get('key'), str) and isinstance(value.get('values'), dict):
            return t(value['key'], **value['values'])
    except (ValueError, TypeError):
        pass
    if text and ('Timeout' in text or 'Locator.wait_for' in text):
        return t(MESSAGES['offers_unavailable'])
    if text and 'Не найдены карточки на странице' in text:
        page = re.search(r'странице (\d+)', text)
        return t('Витрина Kaspi не отдала страницу %(page)s. Сохранённые результаты доступны.', page=page[1] if page else '—')
    if text and ('Ошибка привязки:' in text or text.startswith(('RuntimeError:', 'Error:', 'Exception:'))):
        return t('Проверка прервана. Сохранённые результаты доступны.')
    return t(text or '')
