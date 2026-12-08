"""Fetch missing photos only through an API-proven seller SKU -> public ID binding."""
import hashlib
import ipaddress
import json
import os
import re
import sqlite3
import threading
import time
from collections import defaultdict
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import requests
from flask import current_app, has_app_context
from sqlalchemy.exc import SQLAlchemyError

from kaspibot.models import db, Product, KaspiOrderSync, SellerCatalogImport, SellerCatalogOffer
from kaspibot.services.catalog_source import atomic_write
from kaspibot.services.catalog_download import PinnedAddressAdapter
from kaspibot.services.kaspi_parser import extract_product_id
from kaspibot.services.product_photos import folder as photo_folder, image_type, MAX_PHOTO


FORMAT_VERSION = 1


def trusted_image(value):
    if not isinstance(value, str) or any(ord(c) <= 32 for c in value):
        return None
    try:
        u = urlsplit(value)
        if (u.scheme == 'https' and u.hostname in ('cdn-kaspi.kz', 'resources.cdn-kaspi.kz')
                and u.port in (None, 443) and not u.username and not u.password and not u.fragment
                and u.path.startswith(('/shop/medias/', '/img/m/p/'))):
            return value
    except ValueError:
        pass
    return None


class PhotoError(ValueError):
    def __init__(self, code, retry_seconds=900, stop=False):
        super().__init__(code)
        self.code, self.retry_seconds, self.stop = code, retry_seconds, stop


def private():
    return Path(current_app.config['DATABASE']).parent / '.local-catalog'


def load_state():
    try:
        value = json.loads((private() / 'photo-sync-state.json').read_text(encoding='utf-8'))
        if isinstance(value, dict) and value.get('version') == 1:
            return value
    except (OSError, ValueError):
        pass
    return dict(version=1, items={}, priority=[], next_attempt=0, state='waiting')


def save_state(state):
    atomic_write(private() / 'photo-sync-state.json', json.dumps(state, ensure_ascii=False).encode())


@contextmanager
def lease():
    private().mkdir(parents=True, exist_ok=True)
    with (private() / 'photo-sync.lock').open('a+b') as stream:
        if stream.tell() == 0:
            stream.write(b'0')
            stream.flush()
        stream.seek(0)
        acquired = False
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired = True
        except OSError:
            pass
        try:
            yield acquired
        finally:
            if acquired:
                stream.seek(0)
                if os.name == 'nt':
                    msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def confirmed_candidates(include_external=False):
    """An ID set by a name-matching legacy parser alone is never evidence."""
    ids = defaultdict(set)
    witnesses = set()
    for row in KaspiOrderSync.query.yield_per(200):
        try:
            raw = json.loads(row.raw_json or '{}')
            if not isinstance(raw, dict) or raw.get('source') != 'kaspi_api' or raw.get('mapping_status') == 'conflict':
                continue
            merchant = (raw.get('merchant_product') or {}).get('attributes') or {}
            master = (raw.get('master_product') or {}).get('attributes') or {}
            sku = str(merchant.get('code') or merchant.get('sku') or '').strip()
            code = str(master.get('code') or '').strip()
            if sku and re.fullmatch(r'[0-9]{1,20}', code):
                ids[sku].add(code)
                witnesses.add((row.product_id, sku, code))
        except (ValueError, TypeError, AttributeError):
            continue
    latest = SellerCatalogImport.query.order_by(SellerCatalogImport.source_date.desc(), SellerCatalogImport.id.desc()).first()
    if not latest:
        return []
    from kaspibot.services.product_identity import verified_bindings
    verified = verified_bindings(latest.merchant_id)
    for sku, code in verified.items():
        ids[sku].add(code)
    result = []
    for offer in SellerCatalogOffer.query.filter_by(import_id=latest.id):
        product = db.session.get(Product, offer.product_id)
        if not product or product.archived_at or product.sku != offer.sku:
            continue
        if product.image_url and not (include_external and trusted_image(product.image_url)):
            continue
        code = str(product.kaspi_product_id or verified.get(product.sku) or '')
        if ids[product.sku] != {code} or ((product.id, product.sku, code) not in witnesses and verified.get(product.sku) != code):
            continue
        result.append(dict(product_id=product.id, sku=product.sku, kaspi_id=code,
                           evidence='exact_seller_sku_in_kaspi_product_api' if verified.get(product.sku) == code else 'exact_seller_sku_in_kaspi_order_api',
                           url=product.kaspi_url if valid_card(product.kaspi_url, code) else 'https://kaspi.kz/shop/p/-'+code+'/'))
        if product.image_url:
            result[-1]['previous_image_url'] = product.image_url
    return result


def valid_card(value, code):
    if not isinstance(value, str) or any(ord(c) <= 32 for c in value):
        return False
    try:
        u = urlsplit(value)
        return (u.scheme == 'https' and u.hostname == 'kaspi.kz' and u.path.startswith('/shop/p/') and u.port in (None, 443)
                and not u.username and not u.password and not u.fragment and extract_product_id(value) == code)
    except ValueError:
        return False


class PageMetadata(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.canonical, self.meta, self.blocks = [], {}, []
        self.json_script = False
        self.buffer = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == 'link' and 'canonical' in (a.get('rel') or '').split():
            self.canonical.append(a.get('href'))
        if tag == 'meta' and a.get('content'):
            self.meta.setdefault(a.get('property') or a.get('name'), []).append(a['content'])
        if tag == 'script' and a.get('type', '').lower() == 'application/ld+json':
            self.json_script, self.buffer = True, []

    def handle_data(self, data):
        if self.json_script:
            self.buffer.append(data)

    def handle_endtag(self, tag):
        if tag == 'script' and self.json_script:
            self.blocks.append(''.join(self.buffer))
            self.json_script = False


def extract_photo(html, final_url, code):
    if not valid_card(final_url, code):
        raise PhotoError('wrong_product', 86400)
    parsed = PageMetadata()
    parsed.feed(html)
    if not parsed.canonical or any(not valid_card(urljoin(final_url, u or ''), code) for u in parsed.canonical):
        raise PhotoError('unverified_page', 86400)
    if any(not valid_card(u, code) for u in parsed.meta.get('og:url', [])):
        raise PhotoError('wrong_product', 86400)
    products = []

    def walk(value):
        if isinstance(value, dict):
            types = value.get('@type', [])
            if 'Product' in ([types] if isinstance(types, str) else types if isinstance(types, list) else []):
                products.append(value)
            for child in value.values():
                if isinstance(child, (list, dict)):
                    walk(child)
        elif isinstance(value, list):
            for child in value:
                walk(child)

    for block in parsed.blocks:
        try:
            walk(json.loads(block))
        except (ValueError, TypeError):
            continue
    exact = [p for p in products if str(p.get('sku') or p.get('productID') or '') == code]
    if products and not exact:
        raise PhotoError('wrong_product', 86400)
    images = []
    for item in exact:
        if item.get('url') and not valid_card(item['url'], code):
            raise PhotoError('wrong_product', 86400)
        values = item.get('image') or []
        for value in values if isinstance(values, list) else [values]:
            if isinstance(value, dict):
                value = value.get('contentUrl') or value.get('url')
            if isinstance(value, str):
                images.append(value)
    if not images:
        images = parsed.meta.get('og:image', [])
    for value in images:
        photo = trusted_image(value)
        if photo:
            return photo
    raise PhotoError('no_verified_photo', 86400)


def read_public(session, url, *, code=None, image=False):
    """No cookies, auth, proxies, credential forwarding or TLS bypass; bounded redirects."""
    for _ in range(4):
        if not (trusted_image(url) if image else valid_card(url, code)):
            raise PhotoError('unsafe_redirect', 86400)
        try:
            with session.get(url, timeout=(5, 20), allow_redirects=False, stream=True,
                             headers={'Accept': 'image/*' if image else 'text/html', 'User-Agent': 'KaspiStockPhoto/1.0'}, verify=True) as response:
                if response.status_code == 429:
                    from kaspibot.services.sync_schedule import retry_after
                    until = retry_after(response.headers.get('Retry-After'))
                    delay = max(900, (until - datetime.now(timezone.utc).replace(tzinfo=None)).total_seconds()) if until else 3600
                    raise PhotoError('rate_limited', delay, True)
                if response.status_code in (401, 403):
                    raise PhotoError('access_blocked', 3600, True)
                if response.status_code in (301, 302, 303, 307, 308):
                    url = urljoin(url, response.headers.get('Location', ''))
                    continue
                if response.status_code != 200:
                    raise PhotoError('http_'+str(response.status_code), 86400 if response.status_code == 404 else 900)
                mime = response.headers.get('Content-Type', '').split(';')[0].lower()
                if image and mime not in ('image/jpeg', 'image/png', 'image/webp'):
                    raise PhotoError('invalid_image', 86400)
                if not image and mime not in ('text/html', 'application/xhtml+xml'):
                    raise PhotoError('unverified_page', 86400)
                limit = MAX_PHOTO if image else 4*1024*1024
                data = bytearray()
                start = time.monotonic()
                for chunk in response.iter_content(16384):
                    data.extend(chunk)
                    if len(data) > limit:
                        raise PhotoError('response_too_large', 86400)
                    if time.monotonic()-start > 60:
                        raise PhotoError('network_error', 900, True)
                return bytes(data), url
        except requests.RequestException:
            raise PhotoError('network_error', 900, True) from None
    raise PhotoError('too_many_redirects', 86400)


def resolve_cdn_addresses(host):
    """Alternative public DNS route; original Host/SNI and TLS validation are retained."""
    if host not in ('resources.cdn-kaspi.kz', 'cdn-kaspi.kz'):
        return []
    cache = current_app.extensions.setdefault('photo_cdn_dns', {}) if has_app_context() else {}
    if cache.get(host, {}).get('expires_at', 0) > time.time():
        return cache[host]['addresses']
    try:
        with requests.Session() as resolver:
            resolver.trust_env = False
            with resolver.get('https://dns.google/resolve', params={'name': host, 'type': 'A'},
                              timeout=(3, 8), allow_redirects=False, verify=True, stream=True) as response:
                if response.status_code != 200:
                    return []
                body = bytearray()
                for chunk in response.iter_content(4096):
                    body.extend(chunk)
                    if len(body) > 32768:
                        return []
                value = json.loads(body)
        if value.get('Status') != 0:
            return []
        addresses, ttls = [], []
        for answer in value.get('Answer', []):
            if answer.get('type') != 1:
                continue
            address = ipaddress.ip_address(answer['data'])
            if address.version == 4 and address.is_global:
                addresses.append(str(address))
                ttls.append(max(1, min(300, int(answer.get('TTL', 30)))))
        addresses = list(dict.fromkeys(addresses))[:2]
        if addresses:
            cache[host] = dict(addresses=addresses, expires_at=time.time()+min(ttls))
        return addresses
    except (requests.RequestException, ValueError, KeyError, TypeError):
        return []


def read_verified_image(client, url):
    try:
        return read_public(client, url, image=True)
    except PhotoError as error:
        if error.code != 'network_error':
            raise  # Never retry an explicit denial or rate limit on another node.
        original_error = error
    host = urlsplit(url).hostname
    prefix = 'https://'+host+'/'
    old_adapter = client.get_adapter(url)
    for address in resolve_cdn_addresses(host):
        adapter = PinnedAddressAdapter(address, host)
        client.mount(prefix, adapter)
        try:
            result = read_public(client, url, image=True)
        except PhotoError as error:
            client.mount(prefix, old_adapter)
            adapter.close()
            if error.code != 'network_error':
                raise
        else:
            if isinstance(old_adapter, PinnedAddressAdapter):
                old_adapter.close()
            return result
    raise original_error


@contextmanager
def public_client(existing=None):
    if existing is not None:
        yield existing
    else:
        with requests.Session() as session:
            session.trust_env = False
            yield session


def cached_page(candidate):
    if not has_app_context():
        return None
    path = private()/'photo-page-cache'/(candidate['kaspi_id']+'.json')
    try:
        if path.stat().st_size > 8192:
            return None
        value = json.loads(path.read_text(encoding='utf-8'))
        if (value['kaspi_id'] == candidate['kaspi_id'] and value['expires_at'] > time.time()
                and valid_card(value['source_url'], candidate['kaspi_id'])
                and trusted_image(value['image_url']) and re.fullmatch('[0-9a-f]{64}',value['page_sha256'])):
            return value
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def fetch_photo(candidate, session=None):
    with public_client(session) as client:
        page = cached_page(candidate)
        if page is None:
            try:
                html, final_url = read_public(client, candidate['url'], code=candidate['kaspi_id'])
                text = html.decode('utf-8', errors='replace')
                if re.search(r'<title[^>]*>[^<]*(?:captcha|access denied|доступ ограничен)', text, re.I):
                    raise PhotoError('access_blocked', 3600, True)
                image_url = extract_photo(text, final_url, candidate['kaspi_id'])
                metadata = PageMetadata()
                metadata.feed(text)
                page = dict(kaspi_id=candidate['kaspi_id'], source_url=urljoin(final_url, metadata.canonical[0]),
                            image_url=image_url, page_sha256=hashlib.sha256(html).hexdigest(), expires_at=time.time()+3600)
                if has_app_context():
                    atomic_write(private()/'photo-page-cache'/(candidate['kaspi_id']+'.json'),json.dumps(page).encode())
            except PhotoError as error:
                error.stage = 'public_page'
                raise
        try:
            data, actual_image = read_verified_image(client, page['image_url'])
            extension, _ = image_type(data)
        except PhotoError as error:
            error.stage = 'cdn_image'
            raise
        except ValueError:
            error = PhotoError('invalid_image', 86400)
            error.stage = 'cdn_image'
            raise error from None
        return dict(data=data, extension=extension, source_url=page['source_url'], image_url=actual_image,
                    page_sha256=page['page_sha256'])


def backup_once():
    database = Path(current_app.config['DATABASE'])
    path = database.parent / 'backups' / ('before-photo-autoload-'+datetime.now(timezone.utc).strftime('%Y%m%d')+'.sqlite3')
    if path.exists():
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    pending = path.with_suffix('.pending.sqlite3')
    try:
        with closing(sqlite3.connect(database.as_uri()+'?mode=ro', uri=True)) as source:
            with closing(sqlite3.connect(pending)) as destination:
                source.backup(destination)
                if destination.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                    raise PhotoError('backup_failed', 3600, True)
        os.replace(pending, path)
    finally:
        pending.unlink(missing_ok=True)


def apply_photo(candidate, fetched):
    if not valid_card(fetched.get('source_url'), candidate['kaspi_id']) or not trusted_image(fetched.get('image_url')):
        raise PhotoError('unverified_page', 86400)
    if not fetched['data'] or len(fetched['data']) > MAX_PHOTO:
        raise PhotoError('invalid_image', 86400)
    extension, _ = image_type(fetched['data'])
    digest = hashlib.sha256(fetched['data']).hexdigest()
    filename = digest+'.'+extension
    atomic_write(photo_folder()/filename, fetched['data'])
    db.session.rollback()
    backup_once()
    try:
        db.session.execute(db.text('BEGIN IMMEDIATE'))
        product = db.session.get(Product, candidate['product_id'], populate_existing=True)
        if not product or (product.image_url or None) != candidate.get('previous_image_url') or product.sku != candidate['sku'] or (product.kaspi_product_id and product.kaspi_product_id != candidate['kaspi_id']):
            db.session.rollback()
            return False
        verified = next((c for c in confirmed_candidates(include_external=bool(candidate.get('previous_image_url'))) if c['product_id'] == product.id and c['kaspi_id'] == candidate['kaspi_id']), None)
        if verified is None:
            db.session.rollback()
            return False
        provenance = {k: fetched[k] for k in ('source_url', 'image_url')}
        if fetched.get('page_sha256'):
            provenance['page_sha256'] = fetched['page_sha256']
        if candidate.get('previous_image_url'):
            provenance['previous_image_url'] = candidate['previous_image_url']
        provenance.update(sku=product.sku, kaspi_id=candidate['kaspi_id'], sha256=digest,
                          fetched_at=datetime.now(timezone.utc).isoformat(), evidence=verified['evidence'])
        atomic_write(private()/'photo-provenance'/(str(product.id)+'-'+digest+'.json'), json.dumps(provenance, ensure_ascii=False).encode())
        product.image_url = '/products/'+str(product.id)+'/photo/'+filename
        db.session.commit()  # Standard ORM audit hooks record only the image change.
        return True
    except Exception:
        db.session.rollback()
        raise


def run_once(limit=2, skus=None, include_external=False):
    with lease() as acquired:
        if not acquired:
            return dict(state='running', loaded=0)
        return _run_owned(limit, skus, include_external=include_external)


def _run_owned(limit=2, skus=None, pacing_seconds=60, session=None, include_external=False):
    """One pass for a caller already holding lease(); never bypasses deadlines."""
    pacing_seconds = max(10, min(60, int(pacing_seconds)))
    state = load_state()
    if skus:
        state['priority'] = list(dict.fromkeys(list(skus)+state.get('priority', [])))[:100]
        save_state(state)
    now = time.time()
    # Migrate old global network pauses; preserve per-item and server deadlines.
    if state.get('network_policy', 1) < 3:
        if state.get('state') == 'network_error':
            state['next_attempt'] = 0
        state.update(network_policy=3, network_streak=0)
        save_state(state)
    if state.get('transport_version', 1) < 2:
        if state.get('state') in ('waiting', 'success', 'partial', 'running', 'network_error'):
            state['next_attempt'] = 0
        state['transport_version'] = 2
        save_state(state)
    if state.get('next_attempt', 0) > now:
        return public_status(state)
    candidates = confirmed_candidates(include_external=include_external)
    state['eligible'] = len(candidates)
    items = state.setdefault('items', {})
    priority = state.get('priority', [])
    candidates.sort(key=lambda c: (priority.index(c['sku']) if c['sku'] in priority else len(priority), items.get(str(c['product_id']), {}).get('attempted_at', 0), c['product_id']))
    def due(candidate):
        entry = items.get(str(candidate['product_id']), {})
        changed_parser = entry.get('state') in ('no_verified_photo', 'unverified_page') and entry.get('format_version', 0) != FORMAT_VERSION
        changed_transport = entry.get('state') == 'network_error' and entry.get('transport_version', 1) < 2
        return entry.get('next_attempt', 0) <= now or changed_parser or changed_transport
    ready = [c for c in candidates if due(c)]
    if skus:
        ready = [c for c in ready if c['sku'] in skus]
    loaded, errors, attempted = 0, 0, 0
    state.update(state='waiting', last_error=None)
    with public_client(session) as client:
        for candidate in ready[:max(1, min(limit, 5))]:
            attempted += 1
            entry = dict(attempted_at=time.time(), kaspi_id=candidate['kaspi_id'], format_version=FORMAT_VERSION, transport_version=2)
            state.update(state='running', last_attempt=time.time())
            save_state(state)
            try:
                fetched = fetch_photo(candidate, session=client)
                success = apply_photo(candidate, fetched)
                loaded += int(success)
                state['network_streak'] = 0
                entry.update(state='loaded' if success else 'skipped', next_attempt=time.time()+86400)
            except PhotoError as error:
                errors += 1
                entry.update(state=error.code, next_attempt=time.time()+error.retry_seconds, stage=getattr(error,'stage',''))
                state.update(last_error=error.code)
                if error.code == 'network_error':
                    state['network_streak'] = state.get('network_streak', 0) + 1
                else:
                    state['network_streak'] = 0
                if error.stop and error.code != 'network_error':
                    state.update(state=error.code, next_attempt=entry['next_attempt'])
            except (OSError, sqlite3.Error, SQLAlchemyError):
                errors += 1
                entry.update(state='storage_error', next_attempt=time.time()+900)
                state.update(state='storage_error', last_error='storage_error', next_attempt=entry['next_attempt'])
            items[str(candidate['product_id'])] = entry
            save_state(state)
            if state.get('next_attempt', 0) > time.time():
                break
    if state.get('next_attempt', 0) <= time.time():
        next_item = min((entry.get('next_attempt', 0) for entry in items.values() if entry.get('state') not in ('loaded', 'skipped')), default=0)
        state['next_attempt'] = max(time.time()+pacing_seconds, min(next_item, time.time()+3600)) if candidates and not ready else time.time()+pacing_seconds
        state['state'] = 'partial' if errors else 'success' if loaded else 'waiting'
    state.update(loaded=loaded, attempted=attempted, errors=errors, updated_at=time.time())
    save_state(state)
    return public_status(state)



def public_status(state=None):
    state = state if state is not None else load_state()
    latest = SellerCatalogImport.query.order_by(SellerCatalogImport.source_date.desc(), SellerCatalogImport.id.desc()).first()
    total, with_photo, cached, external = 0, 0, 0, 0
    if latest:
        rows = db.session.query(Product).join(SellerCatalogOffer, (Product.id == SellerCatalogOffer.product_id) & (Product.sku == SellerCatalogOffer.sku)).filter(SellerCatalogOffer.import_id == latest.id).all()
        from kaspibot.services.product_photos import photo_status
        total, with_photo = len(rows), sum(bool(row.image_url) for row in rows)
        cached = sum(photo_status(row) == 'Фото в локальном кеше' for row in rows)
        external = sum(bool(row.image_url) and not row.image_url.startswith('/products/') for row in rows)
    messages = {'network_error': 'Часть фото не загрузилась из-за сети. Повтор по расписанию.',
                'access_blocked': 'Kaspi ограничил доступ к публичным карточкам. Проверка фото отложена.',
                'rate_limited': 'Kaspi ограничил частоту запросов фото. Проверка отложена.',
                'storage_error': 'Не удалось сохранить фото. Проверка отложена.'}
    from kaspibot.i18n import translate as t
    return dict(state=state.get('state', 'waiting'), total=total, with_photo=with_photo, cached_photos=cached, external_photos=external,
                eligible=state.get('eligible'), loaded=state.get('loaded', 0), attempted=state.get('attempted', 0),
                errors=state.get('errors', 0), last_error=state.get('last_error'),
                next_attempt_at=datetime.fromtimestamp(state['next_attempt'], timezone.utc).isoformat() if state.get('next_attempt') else None,
                message=t(messages.get(state.get('last_error'), 'Фото не подтверждено по публичной карточке. Проверка отложена.' if state.get('last_error') else 'Автозагрузка фото работает только по подтверждённым SKU и Kaspi ID.')))


def start(app, stop_event):
    if not app.config.get('KASPI_AUTO_PHOTOS', True):
        return None

    def loop():
        while not stop_event.is_set():
            with app.app_context():
                try:
                    run_once(include_external=True)
                except Exception:
                    db.session.rollback()
                    app.logger.warning('photo_autoload_failed')
                finally:
                    db.session.remove()
            stop_event.wait(30)
    thread = threading.Thread(target=loop, name='kaspi-photo-sync', daemon=True)
    thread.start()
    return thread
