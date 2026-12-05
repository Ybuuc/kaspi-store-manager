"""Local, authenticated product photos bound to an exact seller SKU."""
import hashlib
import re
from pathlib import Path
from flask import current_app

MAX_PHOTO = 2 * 1024 * 1024


def image_type(data):
    if data.startswith(b'\x89PNG\r\n\x1a\n') and len(data) >= 33 and data[12:16] == b'IHDR':
        return 'png', 'image/png'
    if data.startswith(b'\xff\xd8\xff') and data.endswith(b'\xff\xd9'):
        return 'jpg', 'image/jpeg'
    if len(data) >= 20 and data[:4] == b'RIFF' and data[8:12] == b'WEBP':
        return 'webp', 'image/webp'
    raise ValueError('Выберите PNG, JPEG или WebP до 2 МБ.')


def folder():
    return Path(current_app.config['DATABASE']).parent / 'data' / 'product-photos'


def save_photo(product, sku, upload):
    if not product.sku or sku != product.sku:
        raise ValueError('SKU изменился. Откройте карточку заново.')
    data = upload.read(MAX_PHOTO + 1)
    if not data or len(data) > MAX_PHOTO:
        raise ValueError('Выберите PNG, JPEG или WebP до 2 МБ.')
    extension, _ = image_type(data)
    filename = hashlib.sha256(data).hexdigest()+'.'+extension
    target = folder() / filename
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.exists():
        from kaspibot.services.catalog_source import atomic_write
        atomic_write(target, data)
    from kaspibot.services.photo_sync import backup_once
    backup_once()
    product.image_url = '/products/'+str(product.id)+'/photo/'+filename


def valid_filename(value):
    return re.fullmatch(r'[0-9a-f]{64}\.(png|jpg|webp)', value) is not None


def photo_status(product):
    url = product.image_url or ''
    if not url:
        return 'Нет фото'
    if url.startswith('/products/'):
        filename = url.rsplit('/', 1)[-1]
        if url.startswith('/products/'+str(product.id)+'/photo/') and valid_filename(filename) and (folder()/filename).is_file():
            return 'Фото в локальном кеше'
        return 'Файл фото отсутствует'
    return 'Внешнее фото: связь с SKU требует проверки'
