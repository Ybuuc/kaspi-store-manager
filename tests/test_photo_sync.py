import json
import struct
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch

import requests
from app import create_app
from kaspibot.models import db, Product, KaspiOrderSync
from kaspibot.services.seller_catalog import import_xml
from kaspibot.services.photo_sync import (confirmed_candidates, extract_photo, fetch_photo,
    apply_photo, run_once, public_status, load_state, PhotoError, read_public)
from kaspibot.services.order_payload import resolve_product

CDN='https://resources.cdn-kaspi.kz/shop/medias/test-variant.jpg'


def png(color):
    def chunk(kind,data):
        return struct.pack('>I',len(data))+kind+data+struct.pack('>I',zlib.crc32(kind+data)&0xffffffff)
    raw=(b'\x00'+bytes(color)*16)*16
    return b'\x89PNG\r\n\x1a\n'+chunk(b'IHDR',struct.pack('>IIBBBBB',16,16,8,2,0,0,0))+chunk(b'IDAT',zlib.compress(raw))+chunk(b'IEND',b'')


def source(candidate, session=None):
    return dict(data=png((20,70,180) if candidate['kaspi_id']=='1001' else (180,40,50)),extension='png',
                source_url='https://kaspi.kz/shop/p/-'+candidate['kaspi_id']+'/',image_url=CDN)


def page_html(code='1001',image=CDN,canonical='1001',product_code=None):
    return '<html><head><link rel="canonical" href="https://kaspi.kz/shop/p/-'+canonical+'/">'+\
           '<script type="application/ld+json">'+json.dumps({'@type':'Product','sku':product_code or code,'image':image})+'</script></head></html>'


class Response:
    def __init__(self,data,status=200,mime='text/html',headers=None):
        self.data,self.status_code=data,status
        self.headers={'Content-Type':mime,**(headers or {})}
    def __enter__(self):
        return self
    def __exit__(self,*args):
        return False
    def iter_content(self,size):
        yield self.data


class PhotoSyncTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.app=create_app(dict(TESTING=True,SECRET_KEY='photo-fixture',DATABASE=str(Path(self.temp.name)/'app.db'),KASPI_AUTO_SYNC=False))
        runner=self.app.test_cli_runner()
        for command in (['init-db'],['create-user','--role','admin','--password','photo-fixture','admin']):
            result=runner.invoke(args=command)
            self.assertEqual(result.exit_code,0,result.output)
        with self.app.app_context():
            offers=''.join('<offer sku="'+sku+'"><model>'+name+'</model><brand>Fixture</brand><availabilities><availability available="yes" storeId="PP1" stockCount="9" preOrder="2"/></availabilities><price>4999</price></offer>' for sku,name in [('M-1','Black M'),('XL-1','Black XL'),('S-1','Black S'),('LEGACY','Legacy same model')])
            import_xml(('<kaspi_catalog date="2026-12-03 04:00"><merchantid>fixture</merchantid><offers>'+offers+'</offers></kaspi_catalog>').encode())
            self.ids={p.sku:p.id for p in Product.query.all()}
            for sku,code in [('M-1','1001'),('XL-1','1002'),('S-1','1003'),('LEGACY','1004')]:
                p=Product.query.filter_by(sku=sku).one()
                p.kaspi_product_id=code
                if sku=='S-1':
                    p.image_url=CDN
                if sku!='LEGACY':
                    self.evidence(sku,code)
            db.session.commit()

    def evidence(self,sku,code,suffix=''):
        db.session.add(KaspiOrderSync(external_key=sku+code+suffix,order_code='ORDER-'+sku+suffix,
            product_id=self.ids[sku],raw_json=json.dumps({'source':'kaspi_api','mapping_status':'resolved_by_seller_xml',
            'merchant_product':{'attributes':{'code':sku}},'master_product':{'attributes':{'code':code}}})))

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.engine.dispose()
        self.temp.cleanup()

    def test_candidates_require_exact_api_witness_and_reject_ambiguous_ids(self):
        with self.app.app_context():
            self.assertEqual({c['sku'] for c in confirmed_candidates()},{'M-1','XL-1'})
            self.evidence('M-1','9999','conflicting-history')
            db.session.commit()
            self.assertEqual([c['sku'] for c in confirmed_candidates()],['XL-1'])

    def test_page_identity_and_trusted_image_are_required(self):
        url='https://kaspi.kz/shop/p/-1001/'
        self.assertEqual(extract_photo(page_html(),url,'1001'),CDN)
        current_cdn='https://resources.cdn-kaspi.kz/img/m/p/p27/p07/221805235.jpg?format=gallery-large'
        self.assertEqual(extract_photo(page_html(image=current_cdn),url,'1001'),current_cdn)
        with self.assertRaises(PhotoError):
            extract_photo(page_html(image=current_cdn.replace('resources.cdn-kaspi.kz','resources.cdn-kaspi.kz.invalid')),url,'1001')
        for html,target in [(page_html(canonical='1002'),url),(page_html(product_code='1002'),url),
                            (page_html(image='https://evil.invalid/photo.jpg'),url),
                            (page_html(),'https://kaspi.kz/shop/p/-1002/'),
                            ('<meta property="og:image" content="'+CDN+'">',url)]:
            with self.assertRaises(PhotoError):
                extract_photo(html,target,'1001')

    def test_fetch_does_not_follow_foreign_redirect_or_accept_html_as_image(self):
        from unittest.mock import MagicMock
        session=MagicMock()
        session.get.return_value=Response(b'',302,headers={'Location':'https://evil.invalid/'})
        with self.assertRaises(PhotoError):
            read_public(session,'https://kaspi.kz/shop/p/-1001/',code='1001')
        self.assertEqual(session.get.call_count,1)
        self.assertTrue(session.get.call_args.kwargs['verify'])
        session=MagicMock()
        session.get.side_effect=[Response(page_html().encode()),Response(b'<html>wrong</html>',mime='image/jpeg')]
        session.__enter__.return_value=session
        with patch('kaspibot.services.photo_sync.requests.Session',return_value=session),self.assertRaises(PhotoError):
            fetch_photo(dict(kaspi_id='1001',url='https://kaspi.kz/shop/p/-1001/'))

    def test_fetch_accepts_current_official_cdn_and_verified_variant_page(self):
        from unittest.mock import MagicMock
        image='https://resources.cdn-kaspi.kz/img/m/p/p27/p07/221805235.jpg?format=gallery-large'
        data=png((10,30,180))
        session=MagicMock()
        session.__enter__.return_value=session
        session.get.side_effect=[Response(page_html(image=image).encode()),Response(data,mime='image/png')]
        with patch('kaspibot.services.photo_sync.requests.Session',return_value=session):
            fetched=fetch_photo(dict(kaspi_id='1001',url='https://kaspi.kz/shop/p/-1001/'))
        self.assertEqual(fetched['data'],data)
        self.assertEqual(fetched['image_url'],image)
        self.assertEqual(fetched['source_url'],'https://kaspi.kz/shop/p/-1001/')
        self.assertEqual(session.get.call_count,2)
        self.assertFalse(session.trust_env)

    def test_verified_page_cache_retries_image_without_reloading_public_page(self):
        from unittest.mock import MagicMock
        session=MagicMock()
        data=png((70,40,90))
        candidate=dict(kaspi_id='1001',url='https://kaspi.kz/shop/p/-1001/')
        session.get.side_effect=[Response(page_html().encode()),requests.exceptions.ReadTimeout(),Response(data,mime='image/png')]
        with self.app.app_context(),patch('kaspibot.services.photo_sync.resolve_cdn_addresses',return_value=[]):
            with self.assertRaises(PhotoError) as failure:
                fetch_photo(candidate,session=session)
            self.assertEqual(failure.exception.stage,'cdn_image')
            fetched=fetch_photo(candidate,session=session)
            self.assertEqual(fetched['data'],data)
            self.assertEqual(session.get.call_count,3)

    def test_loading_two_variants_changes_only_missing_photos_and_records_provenance(self):
        with self.app.app_context():
            before=[(p.id,p.sku,p.name,p.current_price,p.stock_qty,p.reserved_qty,p.onway_qty,p.purchase_price,p.inventory_source) for p in Product.query.order_by(Product.id)]
            with patch('kaspibot.services.photo_sync.fetch_photo',side_effect=source) as read:
                result=run_once(skus=['M-1','XL-1'])
            self.assertEqual(result['loaded'],2)
            self.assertEqual(read.call_count,2)
            after=[(p.id,p.sku,p.name,p.current_price,p.stock_qty,p.reserved_qty,p.onway_qty,p.purchase_price,p.inventory_source) for p in Product.query.order_by(Product.id)]
            self.assertEqual(before,after)
            self.assertEqual(db.session.get(Product,self.ids['S-1']).image_url,CDN)
            self.assertEqual(len(list((Path(self.temp.name)/'.local-catalog/photo-provenance').glob('*.json'))),2)
            self.assertEqual(len(list((Path(self.temp.name)/'backups').glob('before-photo-autoload-*.sqlite3'))),1)
            self.assertEqual(db.session.execute(db.text("select count(*) from audit_log where action='image_url' and product_id in (:m,:xl)"),{'m':self.ids['M-1'],'xl':self.ids['XL-1']}).scalar(),2)
            self.assertEqual(confirmed_candidates(),[])

    def test_compare_before_write_preserves_concurrent_manual_photo_and_changed_binding(self):
        with self.app.app_context():
            candidates={c['sku']:c for c in confirmed_candidates()}
            p=db.session.get(Product,self.ids['M-1'])
            p.image_url=CDN
            db.session.commit()
            self.assertFalse(apply_photo(candidates['M-1'],source(candidates['M-1'])))
            p=db.session.get(Product,self.ids['XL-1'])
            p.kaspi_product_id='9999'
            db.session.commit()
            self.assertFalse(apply_photo(candidates['XL-1'],source(candidates['XL-1'])))
            self.assertEqual(db.session.get(Product,self.ids['M-1']).image_url,CDN)
            self.assertIsNone(db.session.get(Product,self.ids['XL-1']).image_url)

    def test_network_failure_saves_cooldown_and_does_not_retry_during_status_or_tick(self):
        with self.app.app_context():
            with patch('kaspibot.services.photo_sync.fetch_photo',side_effect=PhotoError('network_error',900,True)) as read:
                result=run_once(skus=['M-1','XL-1'])
                self.assertEqual(result['state'],'partial')
                self.assertEqual(result['loaded'],0)
                run_once()
                public_status()
                self.assertEqual(read.call_count,2)
            self.assertGreater(load_state()['next_attempt'],load_state()['last_attempt'])
            self.assertIsNone(db.session.get(Product,self.ids['M-1']).image_url)

    def test_single_network_failure_does_not_block_next_variant(self):
        def fetch(candidate, session=None):
            if candidate['sku']=='M-1':
                raise PhotoError('network_error',900,True)
            return source(candidate)
        with self.app.app_context(),patch('kaspibot.services.photo_sync.fetch_photo',side_effect=fetch):
            result=run_once(skus=['M-1','XL-1'])
            self.assertEqual(result['loaded'],1)
            self.assertEqual(result['attempted'],2)
            self.assertIsNone(db.session.get(Product,self.ids['M-1']).image_url)
            self.assertTrue(db.session.get(Product,self.ids['XL-1']).image_url)

    def test_network_failures_keep_item_deadlines_but_server_limits_stop_immediately(self):
        with self.app.app_context():
            db.session.get(Product,self.ids['S-1']).image_url=None
            db.session.commit()
            with patch('kaspibot.services.photo_sync.fetch_photo',side_effect=PhotoError('network_error',900,True)) as read:
                result=run_once(limit=5)
                self.assertEqual(result['state'],'partial')
                self.assertEqual(read.call_count,3)
                self.assertLess(load_state()['next_attempt']-load_state()['last_attempt'],100)
            state=load_state()
            state.update(next_attempt=0,items={},network_streak=0)
            from kaspibot.services.photo_sync import save_state
            save_state(state)
            with patch('kaspibot.services.photo_sync.fetch_photo',side_effect=PhotoError('rate_limited',7200,True)) as read:
                result=run_once(limit=5)
                self.assertEqual(result['state'],'rate_limited')
                self.assertEqual(read.call_count,1)

    def test_429_respects_retry_after_and_preserves_source_limits(self):
        from unittest.mock import MagicMock
        session=MagicMock()
        session.get.return_value=Response(b'',429,headers={'Retry-After':'7200'})
        with self.assertRaises(PhotoError) as error:
            read_public(session,'https://kaspi.kz/shop/p/-1001/',code='1001')
        self.assertTrue(error.exception.stop)
        self.assertGreaterEqual(error.exception.retry_seconds,7199)
        session.get.side_effect=requests.exceptions.ReadTimeout('not logged')
        with self.assertRaises(PhotoError) as error:
            read_public(session,'https://kaspi.kz/shop/p/-1001/',code='1001')
        self.assertEqual(str(error.exception),'network_error')

    def test_operator_pacing_never_shortens_server_cooldown(self):
        from kaspibot.services.photo_sync import _run_owned,lease
        import time
        with self.app.app_context(),lease() as acquired,patch('kaspibot.services.photo_sync.fetch_photo',side_effect=PhotoError('rate_limited',7200,True)):
            self.assertTrue(acquired)
            _run_owned(limit=5,pacing_seconds=10)
            self.assertGreaterEqual(load_state()['next_attempt']-time.time(),7199)

    def test_cdn_failover_retains_source_url_and_tls_and_never_bypasses_denial(self):
        from unittest.mock import MagicMock
        from kaspibot.services.photo_sync import read_verified_image
        client=MagicMock()
        with patch('kaspibot.services.photo_sync.read_public',side_effect=[PhotoError('network_error'),(b'photo',CDN)]) as read, \
                patch('kaspibot.services.photo_sync.resolve_cdn_addresses',return_value=['93.184.216.34']):
            self.assertEqual(read_verified_image(client,CDN),(b'photo',CDN))
            self.assertEqual(read.call_count,2)
            self.assertTrue(all(call.args[1]==CDN for call in read.call_args_list))
            adapter=client.mount.call_args.args[1]
            self.assertEqual(adapter.hostname,'resources.cdn-kaspi.kz')
        for code in ['rate_limited','access_blocked']:
            with patch('kaspibot.services.photo_sync.read_public',side_effect=PhotoError(code)), \
                    patch('kaspibot.services.photo_sync.resolve_cdn_addresses') as dns:
                with self.assertRaises(PhotoError):
                    read_verified_image(client,CDN)
                dns.assert_not_called()

    def test_dns_rejects_non_public_addresses_and_keeps_server_deadline_on_upgrade(self):
        from unittest.mock import MagicMock
        import time
        from kaspibot.services.photo_sync import resolve_cdn_addresses,save_state
        resolver=MagicMock()
        resolver.__enter__.return_value=resolver
        response={'Status':0,'Answer':[{'type':1,'data':'127.0.0.1','TTL':30},{'type':1,'data':'93.184.216.34','TTL':30}]}
        resolver.get.return_value=Response(json.dumps(response).encode())
        with patch('kaspibot.services.photo_sync.requests.Session',return_value=resolver):
            self.assertEqual(resolve_cdn_addresses('resources.cdn-kaspi.kz'),['93.184.216.34'])
        self.assertEqual(resolve_cdn_addresses('outside.invalid'),[])
        with self.app.app_context():
            state=load_state()
            state.update(state='rate_limited',next_attempt=time.time()+7200,transport_version=1)
            save_state(state)
            with patch('kaspibot.services.photo_sync.fetch_photo') as fetch:
                run_once()
                fetch.assert_not_called()
                self.assertGreater(load_state()['next_attempt']-time.time(),7199)

    def test_order_sync_never_overwrites_existing_photo(self):
        with self.app.app_context():
            product=db.session.get(Product,self.ids['S-1'])
            line=dict(merchant_sku='S-1',kaspi_code='1003',title='Black S',category=None,
                raw_json={'merchant_product':{'attributes':{'imageUrl':CDN.replace('test-variant','other')}}})
            resolve_product(line)
            db.session.commit()
            self.assertEqual(product.image_url,CDN)
