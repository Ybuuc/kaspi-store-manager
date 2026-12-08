"""Confirm untrusted ID hints with two official, read-only product API responses."""
import base64
import hashlib
import json
import re
from datetime import datetime, timezone

from kaspibot.models import db, Product, SellerCatalogImport, SellerCatalogOffer
from kaspibot.services.catalog_source import atomic_write
from kaspibot.services.kaspi_transport import resource


class IdentityError(ValueError):
    pass


def proof_path(sku):
    from kaspibot.services.photo_sync import private
    return private()/'product-id-proofs'/(hashlib.sha256(sku.encode()).hexdigest()+'.json')


def proof_identity(proof):
    """Recheck both response identities; a bare ID/source label is never proof."""
    if not isinstance(proof, dict) or proof.get('version') != 1 or proof.get('source') != 'kaspi_api_product_identity':
        raise IdentityError('invalid_proof')
    master, merchant = proof['master_product'], proof['merchant_product']
    code = master['attributes']['code']
    sku = merchant['attributes']['code']
    if (master.get('type') != 'masterproducts' or merchant.get('type') != 'merchantproducts'
            or not isinstance(master.get('id'), str) or not master['id']
            or not isinstance(merchant.get('id'), str) or not merchant['id']
            or not isinstance(sku, str) or not sku or sku != proof['sku']
            or not isinstance(code, str) or not re.fullmatch(r'[0-9]{1,20}', code)
            or code != proof['kaspi_id'] or master['id'] != proof['master_resource_id']):
        raise IdentityError('invalid_proof')
    return sku, code


def verified_bindings(merchant_id):
    from kaspibot.services.photo_sync import private
    result = {}
    for path in (private()/'product-id-proofs').glob('*.json'):
        try:
            if path.stat().st_size > 16384:
                continue
            proof = json.loads(path.read_text(encoding='utf-8'))
            sku, code = proof_identity(proof)
            if proof.get('merchant_id') == merchant_id and path == proof_path(sku):
                result[sku] = code
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue
    return result


def current_product(sku):
    latest = SellerCatalogImport.query.order_by(SellerCatalogImport.source_date.desc(), SellerCatalogImport.id.desc()).first()
    if not latest:
        raise IdentityError('no_catalog')
    offers = SellerCatalogOffer.query.filter_by(import_id=latest.id, sku=sku).all()
    products = Product.query.filter_by(sku=sku).all()
    if len(offers) != 1 or len(products) != 1 or products[0].id != offers[0].product_id or products[0].archived_at:
        raise IdentityError('not_unique_current_sku')
    return latest, products[0]


def confirm_hint(sku, code, *, proof_only=False):
    """Hints may come from a cache; only API echoes can authorize this binding."""
    if not isinstance(sku, str) or not sku or not isinstance(code, str) or not re.fullmatch(r'[0-9]{1,20}', code):
        raise IdentityError('invalid_hint')
    latest, product = current_product(sku)
    if product.image_url and not proof_only:
        return 'existing_photo'
    if product.kaspi_product_id and str(product.kaspi_product_id) != code and not proof_only:
        raise IdentityError('existing_id_conflict')
    if verified_bindings(latest.merchant_id).get(sku) == code:
        return 'already_confirmed'
    # This is only a locator hint. Both identifiers below must be echoed by Kaspi.
    locator = base64.b64encode(code.encode('ascii')).decode('ascii')
    master = resource('masterproducts/'+locator)
    if (not master or master.get('type') != 'masterproducts'
            or str(master['attributes'].get('code') or '') != code or master.get('id') != locator):
        raise IdentityError('master_id_not_confirmed')
    merchant = resource('masterproducts/'+locator+'/merchantProduct')
    if (not merchant or merchant.get('type') != 'merchantproducts'
            or merchant['attributes'].get('code') != sku):
        raise IdentityError('exact_sku_not_confirmed')
    # Store only identifiers, no order/customer data or credentials.
    proof = dict(version=1, source='kaspi_api_product_identity', sku=sku, kaspi_id=code,
                 master_resource_id=locator, merchant_id=latest.merchant_id,
                 checked_at=datetime.now(timezone.utc).isoformat(),
                 master_product=dict(type=master['type'], id=master['id'], attributes=dict(code=code)),
                 merchant_product=dict(type=merchant['type'], id=merchant['id'], attributes=dict(code=sku)))
    proof_identity(proof)
    from kaspibot.services.photo_sync import backup_once
    backup_once()
    db.session.rollback()
    db.session.execute(db.text('BEGIN IMMEDIATE'))
    try:
        fresh_catalog, product = current_product(sku)
        if fresh_catalog.merchant_id != proof['merchant_id']:
            raise IdentityError('merchant_changed')
        if product.image_url and not proof_only:
            db.session.rollback()
            return 'existing_photo'
        if product.kaspi_product_id and str(product.kaspi_product_id) != code and not proof_only:
            raise IdentityError('existing_id_conflict')
        atomic_write(proof_path(sku), json.dumps(proof, ensure_ascii=False).encode())
        # Old warehouse cards may own this unique ID already. Keep their identity
        # and stock history intact; the exact-SKU proof still authorizes a photo.
        owner = Product.query.filter(Product.kaspi_product_id == code, Product.id != product.id).first()
        if owner is None and not proof_only:
            product.kaspi_product_id = code
        db.session.commit()
        return 'confirmed'
    except Exception:
        db.session.rollback()
        raise
