import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import create_app
from kaspibot.app import import_exact_photos
from kaspibot.models import Product, db
from kaspibot.services.cabinet_export import ExportError, fetch_export
from kaspibot.services.order_payload import resolve_product
from kaspibot.services.seller_catalog import import_xml
from test_seller_catalog import xml


PHOTO = 'https://cdn-kaspi.kz/shop/medias/sys_master/images/fixture.jpg'


class CatalogParityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.app = create_app(dict(TESTING=True, SECRET_KEY='fixture-parity',
                                   DATABASE=str(Path(self.temp.name) / 'app.db')))
        runner = self.app.test_cli_runner()
        self.assertEqual(runner.invoke(args=['init-db']).exit_code, 0)
        self.assertEqual(runner.invoke(args=['create-user', '--role', 'admin', '--password',
                                             'fixture-password', 'admin']).exit_code, 0)
        self.client = self.app.test_client()
        self.client.post('/management/login', data={'username': 'admin', 'password': 'fixture-password'})

    def tearDown(self):
        # Dispose pooled SQLite handles before TemporaryDirectory cleanup on Windows.
        with self.app.app_context():
            db.session.remove()
            db.engine.dispose()

    def test_snapshot_shows_exact_skus_and_does_not_delete_local_records(self):
        with self.app.app_context():
            import_xml(xml(sku='OLD-XML', date='2026-11-27 17:00'))
            import_xml(xml(sku='CURRENT-XML', date='2026-11-28 17:00', qty='1'))
            row = Product.query.filter_by(sku='CURRENT-XML').one()
            row.archived_at = '2026-11-28 18:00'
            db.session.add(Product(name='Local only', sku='LOCAL-ONLY', stock_qty=8))
            db.session.commit()
        page = self.client.get('/products').get_data(as_text=True)
        self.assertEqual(page.count('<article class="algatop-card"'), 1)
        self.assertIn('CURRENT-XML', page)
        self.assertIn('2026-11-28 17:00', page)
        self.assertNotIn('OLD-XML', page)
        self.assertNotIn('LOCAL-ONLY', page)
        local = self.client.get('/products?scope=local').get_data(as_text=True)
        self.assertIn('OLD-XML', local)
        self.assertIn('LOCAL-ONLY', local)
        with self.app.app_context():
            self.assertEqual(Product.query.count(), 3)
            self.assertEqual(Product.query.filter_by(sku='LOCAL-ONLY').one().stock_qty, 8)

    def test_exact_photos_only_update_existing_skus_and_render_in_cards_and_detail(self):
        with self.app.app_context():
            import_xml(xml(sku='PHOTO-ONE'))
            row = Product.query.filter_by(sku='PHOTO-ONE').one()
            row.stock_qty = 7
            db.session.commit()
            row_id = row.id
            item = dict(sku='PHOTO-ONE', netcost=99999, MasterProduct={'img': PHOTO})
            unknown = dict(sku='PHOTO-TWO', MasterProduct={'img': PHOTO})
            spoof = dict(sku='PHOTO-ONE', MasterProduct={'img': PHOTO.replace('cdn-kaspi.kz', 'cdn-kaspi.kz.invalid')})
            self.assertEqual(import_exact_photos({'data': {'products': [unknown, spoof]}}), 0)
            self.assertEqual(import_exact_photos({'data': {'products': [item, unknown]}}), 1)
            self.assertEqual(Product.query.count(), 1)
            self.assertEqual(Product.query.one().stock_qty, 7)
        for url in ('/products', '/products?view=table', f'/products/{row_id}'):
            page = self.client.get(url).get_data(as_text=True)
            self.assertIn(f'src="{PHOTO}"', page, url)

    def test_order_photo_does_not_use_name_as_photo_identity(self):
        with self.app.app_context():
            row = Product(name='Same color not guaranteed', sku='OTHER-SKU', stock_qty=4)
            db.session.add(row)
            db.session.commit()
            raw = {'merchant_product': {'attributes': {'imageUrl': PHOTO}}}
            data = dict(merchant_sku='', title=row.name, raw_json=raw)
            self.assertIsNone(resolve_product(data).image_url)
            data['merchant_sku'] = row.sku
            self.assertEqual(resolve_product(data).image_url, PHOTO)
            self.assertEqual(row.stock_qty, 4)

    def test_read_only_compare_detects_equal_counts_with_different_skus_and_values(self):
        with self.app.app_context():
            import_xml(xml(sku='SOURCE-XML', date='2026-11-27 17:00'))
        ref = Path(self.temp.name) / 'reference.xml'
        ref.write_bytes(xml(sku='OTHER-XML', date='2026-11-28 17:00'))
        runner = self.app.test_cli_runner()
        result = runner.invoke(args=['kaspi-compare-xml', str(ref)])
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertIn('"missing_skus": 1', result.output)
        self.assertIn('"extra_skus": 1', result.output)
        self.assertNotIn('OTHER-XML', result.output)
        ref.write_bytes(xml(sku='SOURCE-XML', date='2026-11-28 17:00', qty='0'))
        result = runner.invoke(args=['kaspi-compare-xml', '--details', str(ref)])
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertIn('"changed_skus": 1', result.output)
        self.assertIn('"stocks"', result.output)
        ref.write_bytes(xml(sku='SOURCE-XML', date='2026-11-28 17:00'))
        self.assertEqual(runner.invoke(args=['kaspi-compare-xml', str(ref)]).exit_code, 0)
        with self.app.app_context():
            from kaspibot.models import SellerCatalogImport
            self.assertEqual(SellerCatalogImport.query.count(), 1)

    def test_unconfirmed_export_is_not_retriggered(self):
        with patch('kaspibot.services.cabinet_export._fetch_export_once',
                   side_effect=ExportError('safe fixture', 'trigger_unconfirmed')) as fetch:
            with self.assertRaises(ExportError):
                fetch_export('fixture-session', '123456')
            fetch.assert_called_once()
