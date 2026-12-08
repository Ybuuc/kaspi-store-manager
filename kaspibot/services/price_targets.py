"""Price checks use the current exact-SKU catalogue, never storefront pagination."""
import json
import re
from collections import defaultdict
from kaspibot.models import db, Product, KaspiOrderSync, SellerCatalogImport, SellerCatalogOffer
from kaspibot.services.product_identity import verified_bindings


def catalog_targets(merchant_id):
    snapshot = SellerCatalogImport.query.order_by(SellerCatalogImport.source_date.desc(), SellerCatalogImport.id.desc()).first()
    if not snapshot or snapshot.merchant_id != merchant_id:
        raise ValueError('Нужен XML выбранного магазина с подтверждёнными SKU и Kaspi ID.')
    codes, witnesses = defaultdict(set), set()
    for row in KaspiOrderSync.query.yield_per(200):
        try:
            raw = json.loads(row.raw_json or '{}')
            if raw.get('source') != 'kaspi_api' or raw.get('mapping_status') == 'conflict':
                continue
            sku = str(((raw.get('merchant_product') or {}).get('attributes') or {}).get('code') or '').strip()
            code = str(((raw.get('master_product') or {}).get('attributes') or {}).get('code') or '').strip()
            if sku and re.fullmatch('[0-9]{1,20}', code):
                codes[sku].add(code)
                witnesses.add((row.product_id, sku, code))
        except (ValueError, TypeError, AttributeError):
            continue
    proofs = verified_bindings(snapshot.merchant_id)
    for sku, code in proofs.items():
        codes[sku].add(code)
    targets, skipped = [], 0
    for offer in SellerCatalogOffer.query.filter_by(import_id=snapshot.id).order_by(SellerCatalogOffer.sku):
        product = db.session.get(Product, offer.product_id)
        code = str(proofs.get(offer.sku) or (product.kaspi_product_id if product else None) or '')
        if (not product or product.archived_at or product.sku != offer.sku or codes[offer.sku] != {code}
                or ((product.id, offer.sku, code) not in witnesses and proofs.get(offer.sku) != code)):
            skipped += 1
            continue
        targets.append(dict(product_id=product.id, sku=offer.sku, kaspi_id=code, name=offer.model,
                            url='https://kaspi.kz/shop/p/-'+code+'/'))
    return targets, skipped
