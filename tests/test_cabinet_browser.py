import json
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

from kaspibot.services import cabinet_browser as shared
from kaspibot.services.cabinet_export import ExportError, _fetch_export_once, _fetch_shared_export_once
from kaspibot.services.cabinet_session import save_session


class SharedBrowserTests(unittest.TestCase):
    def test_endpoint_accepts_only_local_port_and_browser_identifier(self):
        with tempfile.TemporaryDirectory() as directory:
            profile = Path(directory)
            path = profile / 'DevToolsActivePort'
            for content in ('443\n/devtools/browser/12345678-1234-abcd',
                            '9222\nhttps://outside.invalid/private',
                            '9222\n/devtools/browser/12345678-1234-abcd?token=fixture',
                            '9222\n/devtools/browser/12345678-1234-abcd\nextra'):
                path.write_text(content)
                self.assertIsNone(shared.debug_endpoint(profile))
            path.write_text('9222\n/devtools/browser/12345678-1234-abcd')
            self.assertEqual(shared.debug_endpoint(profile), 'ws://127.0.0.1:9222/devtools/browser/12345678-1234-abcd')

    def test_only_explicit_ready_marker_enables_new_export_mode(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'session.json'
            self.assertFalse(shared.profile_enabled(path))
            shared.enable_profile(path)
            self.assertTrue(shared.profile_enabled(path))
            (path.parent / 'chrome-profile-ready.json').write_text('{"version":2}')
            self.assertFalse(shared.profile_enabled(path))

    def test_session_cookie_restore_never_overwrites_live_or_persistent_cookies(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'session.json'
            base = dict(domain='fixture.invalid', path='/', secure=True, httpOnly=True, sameSite='Lax')
            stale = dict(base, name='live', value='stale', expires=-1)
            missing = dict(base, name='session', value='restore', expires=-1)
            persistent = dict(base, name='expired', value='skip', expires=1)
            path.write_text(json.dumps({'cookies': [stale, missing, persistent]}))
            shared.enable_profile(path)
            context = Mock()
            context.cookies.return_value = [dict(stale, value='newer')]
            shared.restore_session_cookies(context, path)
            context.add_cookies.assert_called_once_with([missing])

    def test_uninitialized_profile_does_not_import_legacy_browser_state(self):
        context = Mock()
        with tempfile.TemporaryDirectory() as directory:
            shared.restore_session_cookies(context, Path(directory) / 'session.json')
        context.cookies.assert_not_called()
        context.add_cookies.assert_not_called()

    def test_closed_profile_starts_only_dedicated_loopback_chrome_and_stops_owned_headless_process(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'session.json'
            browser = MagicMock()
            context = Mock()
            browser.contexts = [context]
            process = Mock()
            process.poll.return_value = None
            with patch.object(shared, 'sync_playwright'), patch.object(shared, 'connect', side_effect=[None, browser]), \
                    patch.object(shared, 'chrome_executable', return_value='fixture-chrome'), \
                    patch.object(shared.subprocess, 'Popen', return_value=process) as launch:
                with shared.persistent_cabinet(path) as actual:
                    self.assertIs(actual, context)
            command = launch.call_args.args[0]
            self.assertIn('--user-data-dir=' + str((path.parent / 'chrome-profile').resolve()), command)
            self.assertIn('--remote-debugging-address=127.0.0.1', command)
            self.assertIn('--remote-debugging-port=0', command)
            self.assertNotIn('--ignore-certificate-errors', command)
            self.assertNotIn('--remote-allow-origins=*', command)
            browser.new_browser_cdp_session.return_value.send.assert_called_once_with('Browser.close')
            process.wait.assert_called_once_with(timeout=10)
            context.close.assert_not_called()

    def test_existing_manual_browser_is_never_closed_or_relaunched(self):
        with tempfile.TemporaryDirectory() as directory:
            browser = MagicMock()
            context = Mock()
            browser.contexts = [context]
            with patch.object(shared, 'sync_playwright'), patch.object(shared, 'connect', return_value=browser), \
                    patch.object(shared.subprocess, 'Popen') as launch:
                with shared.persistent_cabinet(Path(directory) / 'session.json') as actual:
                    self.assertIs(actual, context)
            launch.assert_not_called()
            browser.close.assert_not_called()
            browser.new_browser_cdp_session.assert_not_called()
            context.close.assert_not_called()


class SharedExportTests(unittest.TestCase):
    def run_export(self, failure=None, closed_during_cleanup=False):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'session.json'
            original = {'cookies': [], 'origins': [], 'marker': 'old'}
            path.write_text(json.dumps(original))
            context = MagicMock()
            context.storage_state.return_value = {'cookies': [], 'origins': [], 'marker': 'refreshed'}
            page = context.new_page.return_value
            page.is_closed.return_value = False
            if closed_during_cleanup:
                from playwright.sync_api import Error as BrowserError
                page.unroute_all.side_effect = BrowserError('Target page, context or browser has been closed')

            def export(_context, _page, _merchant, _timeout, on_authenticated=None, **_kwargs):
                if failure != 'wrong_merchant':
                    on_authenticated()
                if failure:
                    raise ExportError('fixture-only', failure)
                return b'fixture-xml'

            with patch.object(shared, 'persistent_cabinet', return_value=nullcontext(context)), \
                    patch('kaspibot.services.cabinet_export.export_from_page', side_effect=export):
                if failure:
                    with self.assertRaises(ExportError) as error:
                        _fetch_shared_export_once(path, '123456')
                    self.assertEqual(error.exception.code, failure)
                else:
                    self.assertEqual(_fetch_shared_export_once(path, '123456'), b'fixture-xml')
            context.close.assert_not_called()
            context.route.assert_not_called()
            context.unroute_all.assert_not_called()
            page.route.assert_called_once()
            context.new_cdp_session.return_value.send.assert_called_once_with('Network.setBypassServiceWorker', {'bypass': True})
            page.unroute_all.assert_called_once_with(behavior='wait')
            if not closed_during_cleanup:
                page.close.assert_called_once()
            saved = json.loads(path.read_text())
            self.assertEqual(saved['marker'], 'old' if failure == 'wrong_merchant' else 'refreshed')
            handler = page.route.call_args.args[1]
            route = Mock()
            route.request.method = 'POST'
            route.request.url = 'https://mc.shop.kaspi.kz/offers/api/v1/offer/update'
            handler(route)
            route.abort.assert_called_once()

    def test_background_export_closes_only_its_own_tab(self):
        self.run_export()

    def test_429_preserves_refreshed_login_and_manual_tabs(self):
        self.run_export('rate_limited')

    def test_window_close_during_cleanup_does_not_hide_server_429(self):
        self.run_export('rate_limited', closed_during_cleanup=True)

    def test_other_merchant_cannot_replace_session_checkpoint(self):
        self.run_export('wrong_merchant')

    def test_ready_profile_dispatches_without_falling_back_to_an_older_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'session.json'
            shared.enable_profile(path)
            with patch('kaspibot.services.cabinet_export._fetch_shared_export_once', side_effect=ExportError('fixture-auth', 'needs_login')) as export:
                with self.assertRaises(ExportError) as caught:
                    _fetch_export_once(path, '123456')
            self.assertEqual(caught.exception.code, 'needs_login')
            export.assert_called_once_with(path, '123456', 180)


class SharedBrowserChromeTests(unittest.TestCase):
    @unittest.skipUnless(os.environ.get('KASPI_CATALOG_BROWSER_TEST') == '1', 'Opt-in dedicated Chrome/CDP smoke')
    def test_two_clients_share_login_while_manual_tab_stays_open_and_restart_preserves_state(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'session.json'
            with shared.persistent_cabinet(path, channel='chrome') as first:
                manual = first.new_page()
                manual.route('**/*', lambda r: r.fulfill(status=200, content_type='text/html', body='<title>fixture</title>'))
                manual.goto('https://fixture.invalid/')
                manual.evaluate("localStorage.setItem('fixture', 'kept')")
                manual.evaluate("""() => new Promise((resolve, reject) => {
                    const r=indexedDB.open('fixture-db',1);
                    r.onupgradeneeded=()=>r.result.createObjectStore('auth');
                    r.onerror=()=>reject(r.error);
                    r.onsuccess=()=>{const db=r.result;const tx=db.transaction('auth','readwrite');
                      tx.objectStore('auth').put('kept','marker');tx.oncomplete=()=>{db.close();resolve();};};
                })""")
                first.add_cookies([dict(name='fixture-session', value='original', domain='fixture.invalid', path='/', secure=True, httpOnly=True, sameSite='Lax')])
                save_session(first, path)
                shared.enable_profile(path)

                def second_client():
                    with shared.persistent_cabinet(path, channel='chrome') as second:
                        tab = second.new_page()
                        try:
                            self.assertEqual(next(c['value'] for c in second.cookies() if c['name'] == 'fixture-session'), 'original')
                            second.add_cookies([dict(name='fixture-session', value='rotated', domain='fixture.invalid', path='/', secure=True, httpOnly=True, sameSite='Lax')])
                            tab.set_content('<a download="fixture.xml" href="data:application/xml,fixture-xml">Download</a>')
                            with tab.expect_download() as downloaded:
                                tab.locator('a').click()
                            downloaded.value.save_as(path.parent / 'fixture.xml')
                            self.assertEqual((path.parent / 'fixture.xml').read_bytes(), b'fixture-xml')
                            save_session(second, path)
                        finally:
                            tab.close()

                with ThreadPoolExecutor(max_workers=1) as pool:
                    pool.submit(second_client).result(timeout=30)
                self.assertFalse(manual.is_closed())
                self.assertEqual(manual.evaluate("localStorage.getItem('fixture')"), 'kept')
                self.assertEqual(next(c['value'] for c in first.cookies() if c['name'] == 'fixture-session'), 'rotated')
            with shared.persistent_cabinet(path, channel='chrome') as reopened:
                tab = reopened.new_page()
                tab.route('**/*', lambda r: r.fulfill(status=200, content_type='text/html', body='<title>fixture</title>'))
                tab.goto('https://fixture.invalid/')
                self.assertEqual(tab.evaluate("localStorage.getItem('fixture')"), 'kept')
                self.assertEqual(tab.evaluate("""() => new Promise(resolve => {
                    const r=indexedDB.open('fixture-db',1);r.onsuccess=()=>{
                    const db=r.result;const q=db.transaction('auth').objectStore('auth').get('marker');
                    q.onsuccess=()=>{db.close();resolve(q.result);};};})"""), 'kept')
                self.assertEqual(next(c['value'] for c in reopened.cookies() if c['name'] == 'fixture-session'), 'rotated')


class ManualCabinetTests(unittest.TestCase):
    def test_checkpoint_does_not_enable_profile_for_another_merchant(self):
        from tools import kaspi_browser as tool
        context, page = Mock(), Mock()
        page.get_by_text.return_value.all.return_value = []
        with patch.object(tool, 'save_session') as save, patch.object(tool, 'enable_profile') as enable:
            self.assertFalse(tool.checkpoint(context, page, '123456', Path('fixture-session.json')))
        save.assert_not_called()
        enable.assert_not_called()

    def test_checkpoint_refreshes_session_before_enabling_profile(self):
        from tools import kaspi_browser as tool
        context, page, header = Mock(), Mock(), Mock()
        header.is_visible.return_value = True
        page.get_by_text.return_value.all.return_value = [header]
        events = []
        with patch.object(tool, 'save_session', side_effect=lambda *_: events.append('save')), \
                patch.object(tool, 'enable_profile', side_effect=lambda *_: events.append('enable')):
            self.assertTrue(tool.checkpoint(context, page, '123456', Path('fixture-session.json')))
        self.assertEqual(events, ['save', 'enable'])

    def test_manual_window_does_not_claim_export_lease_or_request_xml(self):
        from contextlib import ExitStack
        from tools import kaspi_browser as tool
        with tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
            root = Path(directory)
            context = MagicMock()
            context.pages = []
            page = context.new_page.return_value
            page.is_closed.side_effect = [False, True]
            header = Mock()
            header.is_visible.return_value = True
            page.get_by_text.return_value.all.return_value = [header]
            stack.enter_context(patch.object(tool, 'ROOT', root))
            stack.enter_context(patch.object(tool, 'provision'))
            stack.enter_context(patch.object(tool, 'configured_merchant', return_value='123456'))
            stack.enter_context(patch.object(tool, 'persistent_cabinet', return_value=nullcontext(context)))
            wait = stack.enter_context(patch.object(tool, 'wait_for_merchant'))
            save = stack.enter_context(patch.object(tool, 'save_session'))
            enable = stack.enter_context(patch.object(tool, 'enable_profile'))
            stack.enter_context(patch.object(tool, 'progress'))
            stack.enter_context(patch.object(tool.time, 'monotonic', side_effect=[0, 0, 31, 31]))
            claim = stack.enter_context(patch('kaspibot.services.sync_schedule.claim'))
            export = stack.enter_context(patch('kaspibot.services.cabinet_export.export_from_page'))
            tool.main()
            wait.assert_called_once()
            self.assertEqual(save.call_count, 2)
            self.assertEqual(enable.call_count, 2)
            claim.assert_not_called()
            export.assert_not_called()
            context.close.assert_not_called()
