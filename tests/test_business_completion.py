import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

import test_assistant_actions as base
from kaspibot.models import db, Product, StockMovement, KaspiOrderSync


class CompletionTests(unittest.TestCase):
    setUp = base.ActionTests.setUp
    setUpFixture = base.ActionTests.setUpFixture
    tearDown = base.ActionTests.tearDown
    evidence = base.ActionTests.evidence
    prepare = base.ActionTests.prepare
    confirm = base.ActionTests.confirm

    def test_expense_only_after_confirmation_once_and_preserves_reserved_onway(self):
        draft = self.prepare('expense', dict(sku='M-1', qty=2, reason='Damaged packaging'))
        with self.app.app_context():
            self.assertEqual(db.session.get(Product, self.ids['M-1']).stock_qty, 4)
        self.assertEqual(self.confirm(draft).status_code, 200)
        self.assertEqual(self.confirm(draft).status_code, 200)
        with self.app.app_context():
            p = db.session.get(Product, self.ids['M-1'])
            self.assertEqual((p.stock_qty, p.reserved_qty, p.onway_qty), (2, 1, 1))
            self.assertEqual([(x.kind,x.qty_change) for x in StockMovement.query.all()], [('WRITE_OFF', -2)])

    def test_expense_rejects_unconfirmed_excess_and_stale_reservations(self):
        for params in [dict(sku='M-1',qty=3,reason='x'),dict(sku='XL-1',qty=1,reason='x')]:
            r = self.client.post('/api/assistant/prepare', json=dict(kind='expense', params=params),headers=self.headers)
            self.assertEqual(r.status_code, 409)
        draft = self.prepare('expense',dict(sku='M-1',qty=2,reason='x'))
        with self.app.app_context():
            db.session.get(Product,self.ids['M-1']).reserved_qty=2
            db.session.commit()
        self.assertEqual(self.confirm(draft).status_code,409)

    def quote(self, **overrides):
        body = dict(sku='M-1',unit_cost='1000',delivery='100',packaging='50',other_cost='50',commission_pct='12',tax_pct='3',margin_pct='20')
        body.update(overrides)
        return self.client.post('/api/assistant/price-quote',json=body,headers=self.headers)

    def test_cost_quote_uses_decimal_margin_and_never_changes_price(self):
        with self.app.app_context():
            before=db.session.get(Product,self.ids['M-1']).current_price
        r=self.quote()
        self.assertEqual(r.status_code,200)
        self.assertEqual((r.json['quote']['fixed_cost'],r.json['quote']['break_even'],r.json['quote']['suggested_price']),('1200','1412','1847'))
        with self.app.app_context():
            self.assertEqual(db.session.get(Product,self.ids['M-1']).current_price,before)
            self.assertEqual(StockMovement.query.count(),0)

    def test_missing_nonfinite_and_impossible_costs_are_not_assumed_zero(self):
        for change in [dict(delivery=''),dict(unit_cost='NaN'),dict(tax_pct=True),dict(commission_pct=80),dict(unit_cost=-1)]:
            self.assertEqual(self.quote(**change).status_code,400)
        r=self.client.post('/api/assistant/price-quote',json=dict(sku='M-1'),headers=self.headers)
        self.assertEqual(r.status_code,400)
        self.assertEqual(self.client.post('/api/assistant/price-quote',json={}).status_code,400)

    def test_daily_cohort_uses_local_midnight_and_excludes_legacy(self):
        from kaspibot.services.business_insights import daily_summary
        with self.app.app_context():
            # Local 00:00 on 5 December = 19:00 UTC on 4 December.
            for i, stamp in enumerate([datetime(2026,12,4,18,59,59,tzinfo=timezone.utc),datetime(2026,12,4,19,tzinfo=timezone.utc),datetime(2026,12,5,19,tzinfo=timezone.utc)]):
                raw=dict(source='kaspi_api',order=dict(attributes=dict(creationDate=stamp.timestamp()*1000)))
                db.session.add(KaspiOrderSync(external_key='daily'+str(i),order_code='daily'+str(i),sale_sum=100+i,raw_json=json.dumps(raw)))
            db.session.commit()
            report=daily_summary('2026-12-05')
            self.assertEqual(report['orders_created']['count'],1)
            self.assertEqual(report['orders_created']['amount'],'101')
            self.assertIsNone(report['profit'])
        self.assertEqual(self.client.get('/api/assistant/daily?day=no-date').status_code,400)

    def test_audit_explains_retained_cards_without_claiming_cabinet_parity(self):
        with self.app.app_context():
            db.session.add(Product(name='Historic no SKU',inventory_source=None))
            db.session.commit()
        r=self.client.get('/api/assistant/catalog-audit')
        self.assertEqual(r.status_code,200)
        a=r.json['audit']
        self.assertEqual((a['local_cards'],a['catalog_offers'],a['local_outside_catalog'],a['local_without_sku']),(5,4,1,1))
        self.assertEqual(a['live_cabinet_parity'],'unverified')
        self.assertEqual(a['confirmed_physical_cards'],1)

    def test_private_tls_rejects_public_and_wildcard_bind_and_reuses_cert(self):
        from tools.secure_local import certificates, private_host
        import ssl
        for host in ['0.0.0.0','8.8.8.8','::','169.254.169.254']:
            with self.assertRaises(ValueError):
                private_host(host)
        self.assertEqual(private_host('192.168.1.25'),'192.168.1.25')
        with tempfile.TemporaryDirectory() as directory:
            paths=certificates(directory,'127.0.0.1')
            ssl.create_default_context(cafile=str(paths[0]))
            original=Path(paths[2]).read_bytes()
            self.assertEqual(certificates(directory,'127.0.0.1'),paths)
            self.assertEqual(Path(paths[2]).read_bytes(),original)
            with self.assertRaises(ValueError):
                certificates(directory,'192.168.1.25')


    def test_only_explicit_manual_count_confirms_new_product(self):
        result=self.client.post('/management/products/new',data=dict(name='Manual fixture',sku='MANUAL-NEW',category_name='Fixture',price='1000',stock_qty='2',csrf_token=self.csrf))
        self.assertEqual(result.status_code,302,result.get_data(as_text=True))
        with self.app.app_context():
            product=Product.query.filter_by(sku='MANUAL-NEW').one()
            self.assertEqual((product.stock_qty,product.inventory_source),(2,'manual'))
        rows=self.client.get('/api/products').json
        unknown=next(row for row in rows if row['id']==self.ids['XL-1'])
        self.assertIsNone(unknown['stock_qty'])
        self.assertIsNone(unknown['purchase_price'])


    def test_external_photo_cache_requires_exact_proof_and_preserves_new_manual_photo(self):
        from kaspibot.services.photo_sync import confirmed_candidates, apply_photo
        from test_photo_sync import source
        with self.app.app_context():
            candidates = {c['sku']:c for c in confirmed_candidates(include_external=True)}
            self.assertIn('S-1', candidates)
            self.assertNotIn('LEGACY', {c['sku'] for c in confirmed_candidates(include_external=True) if c.get('previous_image_url')})
            candidate = candidates['S-1']
            product = db.session.get(Product,self.ids['S-1'])
            product.image_url = '/products/'+str(product.id)+'/photo/manual.png'
            db.session.commit()
            self.assertFalse(apply_photo(candidate,source(candidate)))
            self.assertTrue(product.image_url.endswith('/manual.png'))

    def test_proven_external_photo_can_be_cached_without_touching_inventory(self):
        from kaspibot.services.photo_sync import confirmed_candidates, apply_photo
        from test_photo_sync import source
        with self.app.app_context():
            candidate = next(c for c in confirmed_candidates(include_external=True) if c['sku']=='S-1')
            product = db.session.get(Product,self.ids['S-1'])
            before = (product.stock_qty,product.purchase_price,product.kaspi_product_id)
            self.assertTrue(apply_photo(candidate,source(candidate)))
            self.assertTrue(product.image_url.startswith('/products/'+str(product.id)+'/photo/'))
            self.assertEqual((product.stock_qty,product.purchase_price,product.kaspi_product_id),before)

if __name__=='__main__':
    unittest.main()
