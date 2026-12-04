import base64
import json
import unittest
from unittest.mock import patch

import test_photo_sync as fixtures
from kaspibot.models import db, Product, KaspiOrderSync
from kaspibot.services.product_identity import confirm_hint, verified_bindings, proof_path, IdentityError
from kaspibot.services.photo_sync import confirmed_candidates, apply_photo
from test_photo_sync import source


class ProductIdentityTests(unittest.TestCase):
    setUp = fixtures.PhotoSyncTests.setUp
    tearDown = fixtures.PhotoSyncTests.tearDown
    evidence = fixtures.PhotoSyncTests.evidence
    def responses(self, sku='LEGACY', code='1004'):
        return [dict(type='masterproducts', id=base64.b64encode(code.encode()).decode(), attributes=dict(code=code)),
                dict(type='merchantproducts', id='opaque-seller-resource', attributes=dict(code=sku))]

    def test_two_api_echoes_unlock_photo_without_relinking_orders(self):
        with self.app.app_context():
            p=db.session.get(Product,self.ids['LEGACY'])
            p.kaspi_product_id=None
            db.session.commit()
            orders=[(r.id,r.product_id,r.raw_json) for r in KaspiOrderSync.query.all()]
            stock=(p.stock_qty,p.purchase_price,p.reserved_qty,p.onway_qty)
            with patch('kaspibot.services.product_identity.resource',side_effect=self.responses()) as api:
                self.assertEqual(confirm_hint('LEGACY','1004'),'confirmed')
                self.assertEqual(api.call_count,2)
            candidate=next(c for c in confirmed_candidates() if c['sku']=='LEGACY')
            self.assertTrue(apply_photo(candidate,source(candidate)))
            self.assertEqual(stock,(p.stock_qty,p.purchase_price,p.reserved_qty,p.onway_qty))
            self.assertEqual(orders,[(r.id,r.product_id,r.raw_json) for r in KaspiOrderSync.query.all()])

    def test_similar_or_different_sku_never_confirms(self):
        with self.app.app_context(),patch('kaspibot.services.product_identity.resource',side_effect=self.responses(sku='legacy')):
            with self.assertRaisesRegex(IdentityError,'exact_sku_not_confirmed'):
                confirm_hint('LEGACY','1004')
            self.assertFalse(proof_path('LEGACY').exists())

    def test_wrong_public_id_stops_before_merchant_request(self):
        with self.app.app_context(),patch('kaspibot.services.product_identity.resource',return_value=self.responses(code='9999')[0]) as api:
            with self.assertRaisesRegex(IdentityError,'master_id_not_confirmed'):
                confirm_hint('LEGACY','1004')
            self.assertEqual(api.call_count,1)

    def test_existing_photo_and_conflicting_id_are_preserved(self):
        with self.app.app_context(),patch('kaspibot.services.product_identity.resource') as api:
            self.assertEqual(confirm_hint('S-1','1003'),'existing_photo')
            with self.assertRaisesRegex(IdentityError,'existing_id_conflict'):
                confirm_hint('LEGACY','9999')
            api.assert_not_called()

    def test_foreign_merchant_or_tampered_proof_is_not_evidence(self):
        with self.app.app_context(),patch('kaspibot.services.product_identity.resource',side_effect=self.responses()):
            confirm_hint('LEGACY','1004')
            self.assertEqual(verified_bindings('other'),{})
            path=proof_path('LEGACY')
            proof=json.loads(path.read_text())
            proof['merchant_product']['attributes']['code']='M-1'
            path.write_text(json.dumps(proof))
            self.assertEqual(verified_bindings('fixture'),{})
            self.assertNotIn('LEGACY',{c['sku'] for c in confirmed_candidates()})

    def test_saved_confirmation_resumes_without_repeating_api(self):
        with self.app.app_context(),patch('kaspibot.services.product_identity.resource',side_effect=self.responses()) as api:
            self.assertEqual(confirm_hint('LEGACY','1004'),'confirmed')
            self.assertEqual(confirm_hint('LEGACY','1004'),'already_confirmed')
            self.assertEqual(api.call_count,2)

    def test_ambiguous_order_api_binding_still_blocks_verified_hint(self):
        with self.app.app_context(),patch('kaspibot.services.product_identity.resource',side_effect=self.responses()):
            confirm_hint('LEGACY','1004')
            self.evidence('LEGACY','9999','conflict')
            db.session.commit()
            self.assertNotIn('LEGACY',{c['sku'] for c in confirmed_candidates()})

    def test_old_card_keeps_unique_id_while_exact_sku_receives_photo(self):
        with self.app.app_context():
            p=db.session.get(Product,self.ids['LEGACY'])
            p.kaspi_product_id=None
            db.session.commit()
            old=Product(name='Old warehouse identity',sku='OLD',kaspi_product_id='1004',stock_qty=17)
            db.session.add(old)
            db.session.commit()
            with patch('kaspibot.services.product_identity.resource',side_effect=self.responses()):
                self.assertEqual(confirm_hint('LEGACY','1004'),'confirmed')
            self.assertIsNone(p.kaspi_product_id)
            self.assertEqual((old.kaspi_product_id,old.stock_qty),('1004',17))
            candidate=next(c for c in confirmed_candidates() if c['sku']=='LEGACY')
            self.assertTrue(apply_photo(candidate,source(candidate)))

    def test_shared_client_reuse_keeps_server_pause(self):
        import time
        from unittest.mock import MagicMock
        from kaspibot.services.photo_sync import _run_owned, load_state, save_state
        with self.app.app_context(), patch('kaspibot.services.product_identity.resource', side_effect=self.responses()):
            confirm_hint('LEGACY', '1004')
            shared = MagicMock()
            with patch('kaspibot.services.photo_sync.fetch_photo', side_effect=source) as fetch:
                _run_owned(limit=1, skus=['LEGACY'], session=shared)
                self.assertIs(fetch.call_args.kwargs['session'], shared)
                state = load_state()
                deadline = time.time()+3600
                state.update(state='rate_limited', next_attempt=deadline)
                save_state(state)
                _run_owned(limit=1, skus=['M-1'], session=shared)
                self.assertEqual(fetch.call_count, 1)
                self.assertEqual(load_state()['next_attempt'], deadline)
            shared.close.assert_not_called()

    def test_proof_only_verifies_existing_photo_without_rewriting_legacy_id(self):
        from kaspibot.services.price_targets import catalog_targets
        with self.app.app_context():
            p = db.session.get(Product, self.ids['LEGACY'])
            p.kaspi_product_id = '9999'
            p.image_url = 'https://resources.cdn-kaspi.kz/shop/medias/existing.jpg'
            db.session.commit()
            with patch('kaspibot.services.product_identity.resource', side_effect=self.responses()):
                self.assertEqual(confirm_hint('LEGACY', '1004', proof_only=True), 'confirmed')
            self.assertEqual(p.kaspi_product_id, '9999')
            self.assertEqual(p.image_url, 'https://resources.cdn-kaspi.kz/shop/medias/existing.jpg')
            targets, _ = catalog_targets('fixture')
            self.assertEqual(next(x['kaspi_id'] for x in targets if x['sku']=='LEGACY'), '1004')
