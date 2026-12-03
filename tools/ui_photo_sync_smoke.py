"""Verify distinct fixture variant photos really decode in cards, table and detail."""
# ruff: noqa: E402
import argparse
import json
import sys
import threading
from pathlib import Path
from unittest.mock import patch
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
sys.path.insert(0,str(ROOT/'tests'))
from test_photo_sync import PhotoSyncTests,source
from kaspibot.models import db,Product
from kaspibot.services.photo_sync import run_once
from playwright.sync_api import sync_playwright
from werkzeug.serving import make_server

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--channel',default=None)
    parser.add_argument('--output',type=Path,default=Path('data/photo-ui-smoke.json'))
    args=parser.parse_args()
    fixture=PhotoSyncTests()
    fixture.setUp()
    server=None
    try:
        with fixture.app.app_context(),patch('kaspibot.services.photo_sync.fetch_photo',side_effect=source):
            result=run_once(skus=['M-1','XL-1'])
            assert result['loaded']==2
            photos={sku:db.session.get(Product,fixture.ids[sku]).image_url for sku in ['M-1','XL-1']}
            assert photos['M-1']!=photos['XL-1']
        server=make_server('127.0.0.1',0,fixture.app,threaded=True)
        threading.Thread(target=server.serve_forever,daemon=True).start()
        base='http://127.0.0.1:'+str(server.server_port)
        checks=[]
        with sync_playwright() as runtime:
            browser=runtime.chromium.launch(headless=True,channel=args.channel)
            page=browser.new_page(viewport={'width':1440,'height':1000})
            errors=[]
            page.on('pageerror',lambda error:errors.append(str(error)))
            page.goto(base+'/management/login')
            page.locator('[name=username]').fill('admin')
            page.locator('[name=password]').fill('photo-fixture')
            page.locator('button[type=submit]').last.click()
            page.wait_for_url(base+'/')
            for sku in ['M-1','XL-1']:
                for view,path in [('cards','/products?q='+sku+'&view=cards'),('table','/products?q='+sku+'&view=table'),('detail','/products/'+str(fixture.ids[sku]))]:
                    page.goto(base+path)
                    image=page.locator('img[src="'+photos[sku]+'"]')
                    assert image.count()==1
                    image.scroll_into_view_if_needed()
                    image.evaluate('(img)=>img.decode()')
                    dimensions=image.evaluate('(img)=>({width:img.naturalWidth,height:img.naturalHeight,complete:img.complete})')
                    assert dimensions==dict(width=16,height=16,complete=True),(sku,view,dimensions)
                    checks.append(dict(fixture_sku=sku,view=view,decoded=True,dimensions=dimensions))
            assert not errors,errors
            browser.close()
        report=dict(fixture_checks=True,real_shop_photos_verified=False,checks=checks,js_errors=errors)
        args.output.parent.mkdir(parents=True,exist_ok=True)
        args.output.write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
        print(json.dumps(report))
    finally:
        if server:
            server.shutdown()
        fixture.tearDown()

if __name__=='__main__':
    main()
