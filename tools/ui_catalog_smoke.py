"""Browser regression for bounded catalogue, local photos and safe assistant Markdown."""
# ruff: noqa: E402
import sys
import threading
import json
import argparse
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
sys.path.insert(0,str(ROOT/'tests'))
from test_catalog_usability import CatalogUsabilityTests,PNG
from playwright.sync_api import sync_playwright, expect
from werkzeug.serving import make_server

parser=argparse.ArgumentParser(description=__doc__)
parser.add_argument('--output-dir',type=Path,default=Path('data/ui-check'))
parser.add_argument('--channel',default=None)
args=parser.parse_args()
out=args.output_dir
out.mkdir(parents=True,exist_ok=True)
fixture=CatalogUsabilityTests()
fixture.setUp()
server=make_server('127.0.0.1',0,fixture.app,threaded=True)
threading.Thread(target=server.serve_forever,daemon=True).start()
base=f'http://127.0.0.1:{server.server_port}'
checks={}
try:
    with sync_playwright() as pw:
        browser=pw.chromium.launch(channel=args.channel,headless=True)
        context=browser.new_context(viewport={'width':1440,'height':1000})
        page=context.new_page()
        errors=[]
        page.on('pageerror',lambda error:errors.append(str(error)))
        page.goto(base+'/management/login')
        page.locator('[name=username]').fill('admin')
        page.locator('[name=password]').fill('fixture')
        page.locator('button[type=submit]').last.click()
        page.wait_for_url(base+'/')
        page.goto(base+'/products/seller-catalog')
        checks['desktop_rows']=page.locator('.xml-table tbody tr').count()
        assert checks['desktop_rows']==50
        checks['closed_row_height']=page.locator('.xml-table tbody tr').first.bounding_box()['height']
        assert checks['closed_row_height']<200
        assert page.locator('.xml-table tbody tr').first.get_by_text('Товар 000',exact=True).is_visible()
        page.screenshot(path=str(out/'catalog-desktop.png'),full_page=False)
        first=page.locator('.city-prices').first
        first.locator('summary').click()
        checks['city_detail_height']=first.locator('.city-price-list').bounding_box()['height']
        assert checks['city_detail_height']<=182
        assert first.locator('.city-price-list').inner_text().count('CITY-')==200
        first.locator('summary').click()
        page.locator('#xmlSearch').fill('SKU-054')
        page.locator('.catalog-search button[type=submit]').click()
        expect(page.locator('.xml-table tbody tr')).to_have_count(1)
        assert 'Товар 054' in page.locator('.xml-table tbody').inner_text()
        page.set_viewport_size({'width':390,'height':844})
        page.goto(base+'/products/seller-catalog')
        assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
        checks['mobile_no_page_overflow']=True
        page.screenshot(path=str(out/'catalog-mobile.png'),full_page=False)
        page.goto(base+'/products?q=SKU-000')
        checks['mobile_card_height']=page.locator('.algatop-card').first.bounding_box()['height']
        assert checks['mobile_card_height']<800
        page.goto(base+f'/products/{fixture.pid}')
        page.locator('.photo-tools summary').click()
        page.locator('[name=photo]').set_input_files({'name':'test.png','mimeType':'image/png','buffer':PNG})
        page.get_by_role('button',name='Сохранить фото',exact=True).click()
        image=page.locator('.algatop-left>img').first
        image.wait_for()
        page.wait_for_function("document.querySelector('.algatop-left>img').complete && document.querySelector('.algatop-left>img').naturalWidth>0")
        checks['uploaded_photo_loaded']=True
        page.goto(base+'/chat')
        reply='## План на сегодня\n\n**Проверьте данные магазина** перед закупкой.\n\n1. Сверьте остатки по учёту.\n2. Проверьте фото товаров.\n\n| Показатель | Значение |\n| --- | --- |\n| Проверено | 55 |\n\n`SKU-000`\n\n<img src=x onerror="window.XSS=1">'
        page.route('**/api/chat',lambda route:route.fulfill(json={'reply':reply,'mode':'ai_gemini','facts':[],'sources':[],'actions':[]}))
        page.locator('#chatInput').fill('Что проверить сегодня?')
        page.locator('#sendBtn').click()
        page.locator('.assistant-message.assistant h3').wait_for()
        assert page.locator('.assistant-message.assistant strong').count()>=2
        assert page.locator('.assistant-message.assistant li').count()==2
        assert page.locator('.assistant-message.assistant table').count()==1
        assert page.locator('.assistant-message.assistant img').count()==0
        assert page.evaluate('window.XSS') is None
        assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
        checks['markdown_and_xss_safe']=True
        page.screenshot(path=str(out/'assistant-mobile.png'),full_page=True)
        page.set_viewport_size({'width':1440,'height':1000})
        page.screenshot(path=str(out/'assistant-desktop.png'),full_page=True)
        page.reload()
        assert page.locator('.assistant-message.assistant table').count()==1
        checks['formatted_history_restored']=True
        assert not errors,errors
        checks['js_errors']=errors
        browser.close()
finally:
    server.shutdown()
    fixture.tearDown()
out.joinpath('verification.json').write_text(json.dumps(checks,ensure_ascii=False,indent=2),encoding='utf-8')
print(json.dumps(checks,ensure_ascii=False),flush=True)
