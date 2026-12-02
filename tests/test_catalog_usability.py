import base64
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import create_app
from kaspibot.models import db, Product, SellerCatalogOffer
from kaspibot.services.seller_catalog import import_xml
from kaspibot.services.product_photos import image_type

PNG=base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII=')


class CatalogUsabilityTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.app=create_app(dict(TESTING=True,SECRET_KEY='fixture',DATABASE=str(Path(self.temp.name)/'app.db'),AI_PROVIDER='off'))
        runner=self.app.test_cli_runner()
        for command in (['init-db'],['create-user','--role','admin','--password','fixture','admin'],
                        ['create-user','--role','employee','--password','fixture','employee']):
            result=runner.invoke(args=command)
            self.assertEqual(result.exit_code,0,result.output)
        prices=''.join(f'<cityprice cityId="CITY-{i}">{4999 if i else 3999}</cityprice>' for i in range(200))
        offers=''.join(f'<offer sku="SKU-{i:03}"><model>Товар {i:03}</model><brand>Fixture</brand><availabilities><availability available="yes" storeId="PP1" stockCount="9" preOrder="2"/></availabilities><cityprices>{prices}</cityprices></offer>' for i in range(55))
        with self.app.app_context():
            import_xml(f'<kaspi_catalog date="2026-12-03 04:00"><merchantid>fixture</merchantid><offers>{offers}</offers></kaspi_catalog>'.encode())
            self.pid=Product.query.filter_by(sku='SKU-000').one().id
        self.client=self.app.test_client()
        self.client.post('/management/login',data={'username':'admin','password':'fixture'})
        self.client.get('/products')
        with self.client.session_transaction() as state:
            self.csrf=state['csrf_token']

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.engine.dispose()
        self.temp.cleanup()

    def photo(self,client=None,**changes):
        data=dict(csrf_token=self.csrf,sku='SKU-000',photo=(io.BytesIO(PNG),'photo.png'))
        data.update(changes)
        return (client or self.client).post(f'/products/{self.pid}/photo',data=data,content_type='multipart/form-data')

    def test_catalog_is_paged_searchable_and_city_details_keep_exact_values(self):
        page=self.client.get('/products/seller-catalog').get_data(as_text=True)
        self.assertEqual(page.count('<tr data-product-id='),50)
        self.assertIn('3999–4999 ₸',page)
        self.assertIn('CITY-199',page)
        self.assertIn('class="city-prices"',page)
        second=self.client.get('/products/seller-catalog?page=2').get_data(as_text=True)
        self.assertEqual(second.count('<tr data-product-id='),5)
        for query in ('q=SKU-000','q=Товар%20000','q=SKU-000&city=CITY-0'):
            page=self.client.get('/products/seller-catalog?'+query).get_data(as_text=True)
            self.assertEqual(page.count('<tr data-product-id='),1)
            self.assertIn('Товар 000',page)
        filtered=self.client.get('/products/seller-catalog?q=SKU-000&city=CITY-0').get_data(as_text=True)
        self.assertIn('3999 ₸',filtered)
        self.assertNotIn('4999 ₸',filtered)
        for path in ['/products?q=SKU-000','/products?q=SKU-000&view=table',f'/products/{self.pid}']:
            self.assertIn('class="city-prices"',self.client.get(path).get_data(as_text=True))
        with self.app.app_context():
            self.assertEqual(SellerCatalogOffer.query.count(),55)

    def test_photo_upload_audited_exact_sku_and_inventory_unchanged(self):
        with self.app.app_context():
            p=db.session.get(Product,self.pid)
            before=(p.stock_qty,p.reserved_qty,p.onway_qty,p.purchase_price,p.inventory_source)
        self.assertEqual(self.photo().status_code,302)
        with self.app.app_context():
            p=db.session.get(Product,self.pid)
            url=p.image_url
            self.assertTrue(url.startswith(f'/products/{self.pid}/photo/'))
            self.assertEqual((p.stock_qty,p.reserved_qty,p.onway_qty,p.purchase_price,p.inventory_source),before)
            audit=db.session.execute(db.text("select count(*) from audit_log where product_id=:id and action='image_url'"),{'id':self.pid}).scalar()
            self.assertEqual(audit,1)
        self.assertIn('Изменение фото',self.client.get('/management/admin/audit').get_data(as_text=True))
        response=self.client.get(url)
        self.assertEqual(response.status_code,200)
        self.assertEqual(response.data,PNG)
        self.assertEqual(response.mimetype,'image/png')
        self.assertIn('private',response.headers['Cache-Control'])
        self.assertEqual(response.headers['X-Content-Type-Options'],'nosniff')
        response.close()
        for path in ['/products?q=SKU-000',f'/products/{self.pid}','/products/seller-catalog?q=SKU-000']:
            self.assertIn(url,self.client.get(path).get_data(as_text=True))
        self.assertEqual(self.client.get(url.replace(f'/{self.pid}/',f'/{self.pid+1}/')).status_code,404)

    def test_photo_requires_admin_csrf_sku_valid_type_and_size(self):
        self.assertEqual(self.photo(csrf_token='wrong').status_code,400)
        for changes in ({'sku':'OTHER'}, {'photo':(io.BytesIO(b'<svg onload="alert(1)"/>'),'x.png')},
                        {'photo':(io.BytesIO(PNG+b'x'*(2*1024*1024)),'large.png')}):
            self.assertEqual(self.photo(**changes).status_code,302)
            with self.app.app_context():
                self.assertIsNone(db.session.get(Product,self.pid).image_url)
        employee=self.app.test_client()
        employee.post('/management/login',data={'username':'employee','password':'fixture'})
        self.assertEqual(self.photo(client=employee).status_code,403)
        anonymous=self.app.test_client()
        self.assertEqual(anonymous.get(f'/products/{self.pid}/photo/'+('a'*64)+'.png').status_code,302)
        self.photo()
        with self.app.app_context():
            url=db.session.get(Product,self.pid).image_url
        with employee.get(url) as response:
            self.assertEqual(response.status_code,200)
        self.assertEqual(image_type(PNG),('png','image/png'))

    def test_assistant_catalog_tools_are_local_read_only_and_search_literals(self):
        with self.app.app_context():
            db.session.add(Product(name='Local-only card without SKU',inventory_source='unknown'))
            db.session.commit()
            before=[(p.id,p.stock_qty,p.image_url) for p in Product.query.all()]
        def ask(message):
            return self.client.post('/api/chat',json={'message':message},headers={'X-CSRF-Token':self.csrf})
        with patch('google.genai.Client',side_effect=AssertionError('catalogue tools stay local')):
            result=ask('Найди товар SKU-000')
            self.assertEqual(result.status_code,200)
            self.assertIn('Товар 000',result.json['reply'])
            self.assertEqual(len(result.json['actions']),1)
            self.assertEqual(result.json['actions'][0]['url'],f'/products/{self.pid}')
            photo_reply=ask('Покажи товары без фото').json['reply']
            self.assertIn('55',photo_reply)
            self.assertNotIn('Local-only card',photo_reply)
            self.assertIn('Снимок Kaspi XML',photo_reply)
            self.assertEqual(ask('Найди товар %').json['actions'],[])
            self.assertIn('чистой прибыли',ask('Покажи прибыль').json['reply'])
        with self.app.app_context():
            self.assertEqual([(p.id,p.stock_qty,p.image_url) for p in Product.query.all()],before)

    def test_new_controls_have_kazakh_labels(self):
        self.client.set_cookie('ksm_language','kk')
        self.assertIn('Қалалар бойынша бағалар',self.client.get('/products/seller-catalog').get_data(as_text=True))
        self.assertIn('Фото қосу немесе ауыстыру',self.client.get(f'/products/{self.pid}').get_data(as_text=True))
        result=self.client.post('/api/chat',json={'message':'Фотосыз тауарларды көрсет'},headers={'X-CSRF-Token':self.csrf})
        self.assertIn('Табылған тауарлар:',result.json['reply'])
