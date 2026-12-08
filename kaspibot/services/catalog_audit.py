"""Explain catalogue scopes without pretending an old snapshot is the live cabinet."""
from collections import Counter
from datetime import datetime, timezone
import json

from kaspibot.models import Product, SellerCatalogImport, SellerCatalogOffer
from kaspibot.services.product_photos import folder, valid_filename


def summary():
    latest = SellerCatalogImport.query.order_by(SellerCatalogImport.source_date.desc(), SellerCatalogImport.id.desc()).first()
    products = Product.query.all()
    offers = SellerCatalogOffer.query.filter_by(import_id=latest.id).all() if latest else []
    source_skus = {o.sku for o in offers}
    local = Counter(p.sku for p in products if p.sku)
    photos = Counter()
    for p in products:
        url = p.image_url or ''
        if not url:
            photos['missing'] += 1
        elif url.startswith('/products/'):
            filename = url.rsplit('/', 1)[-1]
            photos['cached' if valid_filename(filename) and (folder()/filename).is_file() else 'missing_cache_file'] += 1
        else:
            photos['external_unverified'] += 1
    stocks = [s for o in offers for s in json.loads(o.stocks_json)]
    cities = Counter(city for o in offers for city in json.loads(o.prices_json))
    return dict(generated_at=datetime.now(timezone.utc).isoformat(),
        local_cards=len(products), active_local_cards=sum(p.archived_at is None for p in products),
        catalog_offers=len(offers), catalog_unique_skus=len(source_skus),
        local_without_sku=sum(not p.sku for p in products),
        local_outside_catalog=sum(p.sku not in source_skus for p in products),
        missing_local_skus=len(source_skus-set(local)), duplicate_local_skus=sum(n-1 for n in local.values()),
        confirmed_physical_cards=sum(p.inventory_source=='manual' for p in products), photos=dict(photos),
        catalog_source_date=latest.source_date if latest else None,
        catalog_imported_at=latest.imported_at.isoformat()+'Z' if latest else None,
        warehouse_rows=len(stocks), unknown_quantity_rows=sum(s.get('quantity') is None for s in stocks),
        prices_by_city=dict(cities), live_cabinet_parity='unverified',
        explanation='Локальные карточки включают историю и товары вне последнего XML. Их нельзя удалять ради равенства счётчиков. API заказов не является полным каталогом или физическим складом. Для сверки кабинета нужен свежий контрольный XML того же магазина и охвата.')
