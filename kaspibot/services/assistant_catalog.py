"""Explicit, read-only catalogue tools; product data stays on this server."""
import re
from kaspibot.models import Product, SellerCatalogImport, SellerCatalogOffer
from kaspibot.i18n import translate as t


def lookup(message):
    query = message.casefold().strip()
    photos = any(term in query for term in ('без фото', 'нет фото', 'без фотограф', 'фотосыз'))
    match = re.match(r'^(?:(?:найди|найти|ізде|тап)\s+(?:товар(?:ы)?\s+|sku\s*[:=]?\s*)?|покажи\s+товар(?:ы)?\s+)(.+)$', message.strip(), re.I)
    if not photos and not match:
        return None
    products = Product.query.filter(Product.archived_at.is_(None))
    if photos:
        latest = SellerCatalogImport.query.order_by(SellerCatalogImport.source_date.desc(), SellerCatalogImport.id.desc()).first()
        if latest:
            products = products.join(SellerCatalogOffer,
                (Product.id == SellerCatalogOffer.product_id) & (Product.sku == SellerCatalogOffer.sku)
            ).filter(SellerCatalogOffer.import_id == latest.id)
        products = products.filter((Product.image_url.is_(None)) | (Product.image_url == ''))
    else:
        term = match[1].strip()[:120]
        escaped = term.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
        products = products.filter((Product.sku == term) | Product.name.ilike('%'+escaped+'%', escape='\\'))
    count = products.count()
    rows = products.order_by(Product.id).limit(8).all()
    lines = [t('Найдено товаров:')+' '+str(count)]
    for product in rows:
        lines.append('• '+product.name+' · SKU '+str(product.sku or '—'))
    if not rows:
        lines.append(t('Товары не найдены'))
    if photos:
        if latest:
            lines.append(t('Снимок Kaspi XML') + ' · ' + latest.source_date)
        lines.append(t('XML не содержит фото. Добавьте проверенное изображение в карточке товара или импортируйте фото по точному SKU.'))
    return dict(reply='\n'.join(lines), actions=[dict(title=p.name, url='/products/'+str(p.id)) for p in rows],
                mode='local_management')
