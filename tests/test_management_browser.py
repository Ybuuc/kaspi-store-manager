import os
import unittest
from urllib.parse import urlsplit

import test_management_experience as fixtures


@unittest.skipUnless(os.environ.get('KASPI_UI_BROWSER_TEST') == '1', 'Opt-in installed Chrome UI regression')
class ManagementBrowserTests(unittest.TestCase):
    def test_sidebar_scroll_chat_and_mobile_layout(self):
        from playwright.sync_api import sync_playwright
        case = fixtures.ManagementExperienceTests()
        case.setUp()
        try:
            with sync_playwright() as runtime:
                browser = runtime.chromium.launch(channel='chrome', headless=True)
                context = browser.new_context(viewport={'width': 1366, 'height': 900})

                def serve(route):
                    request = route.request
                    parsed = urlsplit(request.url)
                    path = parsed.path + ('?' + parsed.query if parsed.query else '')
                    headers = {k:v for k,v in request.headers.items() if k.lower() in ('content-type', 'x-csrf-token')}
                    response = case.client.open(path, method=request.method, data=request.post_data, headers=headers)
                    try:
                        route.fulfill(status=response.status_code, headers={'Content-Type': response.content_type}, body=response.data)
                    finally:
                        response.close()

                context.route('**/*', serve)
                context.add_init_script("localStorage.setItem('ksm.navOpen','true')")
                page = context.new_page()
                errors = []
                page.on('pageerror', lambda error: errors.append(type(error).__name__))
                page.goto('http://fixture.test/management/admin/audit')
                page.locator('.audit-entry').first.wait_for()
                page.locator('.sidebar-links').evaluate('(el)=>{el.scrollTop=el.scrollHeight}')
                page.wait_for_timeout(100)
                page.locator('.sidebar-links a[href="/chat"]').click()
                page.locator('#chatInput').wait_for()
                page.wait_for_timeout(100)
                position = page.locator('.sidebar-links').evaluate('(el)=>el.scrollTop')
                saved = page.evaluate("Number(sessionStorage.getItem('ksm.navScroll'))")
                self.assertGreater(position, 0)
                self.assertLess(abs(position-saved), 2)
                page.locator('[data-assistant-prompt]').first.click()
                page.locator('.assistant-message.assistant').wait_for()
                page.locator('#assistantFacts a').first.wait_for()
                page.locator('#clearChat').click()
                page.locator('[data-assistant-prompt]').nth(1).click()
                page.locator('.assistant-message.assistant').wait_for()
                self.assertEqual(page.locator('.assistant-message.assistant').count(), 1)
                page.set_viewport_size({'width': 390, 'height': 844})
                for path in ('/management/admin/audit', '/chat'):
                    page.goto('http://fixture.test'+path)
                    self.assertTrue(page.evaluate('document.documentElement.scrollWidth<=innerWidth'))
                self.assertEqual(errors, [])
                browser.close()
        finally:
            case.tearDown()
