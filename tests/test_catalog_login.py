import tempfile
import unittest
from contextlib import ExitStack, nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

from app import create_app
from kaspibot.models import db
from kaspibot.services import sync_schedule as schedule
from kaspibot.services.cabinet_export import ExportError
from tools import kaspi_catalog_login as login


class InteractiveLoginTests(unittest.TestCase):
    def run_landing(self, other_merchant=False, no_merchant=False, browser_error=None, launch_error=None, cleanup_error=None):
        with tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
            root = Path(directory)
            app = SimpleNamespace(config={'KASPI_CATALOG_MERCHANT_ID': '123456'}, app_context=nullcontext)
            runtime = MagicMock()
            runtime.chromium.launch.side_effect = launch_error
            browser = runtime.chromium.launch.return_value
            context = browser.new_context.return_value
            page = context.new_page.return_value
            page.url = 'https://kaspi.kz/mc/#/orders?status=NEW'
            page.goto.side_effect = browser_error
            context.unroute_all.side_effect = cleanup_error
            page.get_by_role.return_value.is_visible.return_value = False
            header = Mock()
            header.is_visible.return_value = True

            def text_locator(text, **_kwargs):
                locator = Mock()
                own = isinstance(text, str) and text == 'ID - 123456'
                locator.all.return_value = [] if no_merchant else ([header] if own != other_merchant else [])
                return locator

            page.get_by_text.side_effect = text_locator
            clock = [0]
            page.wait_for_timeout.side_effect = lambda _ms: clock.__setitem__(0, 601)
            stack.enter_context(patch.object(login, 'ROOT', root))
            stack.enter_context(patch.object(login, 'provision'))
            stack.enter_context(patch.object(login, 'create_app', return_value=app))
            stack.enter_context(patch.object(login, 'export_lease', return_value=nullcontext()))
            stack.enter_context(patch.object(login, 'progress'))
            stack.enter_context(patch('kaspibot.services.sync_schedule.put'))
            manager = stack.enter_context(patch.object(login, 'sync_playwright'))
            manager.return_value.__enter__.return_value = runtime
            diagnostics = stack.enter_context(patch('kaspibot.services.cabinet_diagnostics.CabinetDiagnostics'))
            diagnostics.return_value.failure.return_value = None
            stack.enter_context(patch.object(login.time, 'monotonic', side_effect=lambda: clock[0]))
            save = stack.enter_context(patch.object(login, 'save_session'))
            export = stack.enter_context(patch.object(login, 'export_from_page', side_effect=ExportError('export-fixture', 'timeout')))
            expected = 'время ожидания' if no_merchant else 'другой магазин' if other_merchant else 'export-fixture'
            if browser_error is not None or launch_error is not None:
                expected = 'время загрузки'
            with self.assertRaisesRegex(ExportError, expected):
                login.main()
            diagnostics.return_value.save.assert_called_once_with(root / ".local-catalog/login-diagnostics.json")
            if launch_error is None:
                self.assertEqual(diagnostics.return_value.asset_cache, {'hits': 0, 'saved': 0})
                if cleanup_error is None:
                    context.remove_listener.assert_called_with('requestfinished', context.on.call_args.args[1])
            if other_merchant or no_merchant or browser_error is not None or launch_error is not None:
                save.assert_not_called()
                export.assert_not_called()
            else:
                save.assert_called_once_with(context, root / '.local-catalog/kaspi-session.json')
                export.assert_called_once()

    def test_browser_launch_failure_still_saves_safe_diagnostics(self):
        from playwright.sync_api import TimeoutError as BrowserTimeout
        self.run_landing(launch_error=BrowserTimeout('fixture-private-launch-details'))

    def test_cleanup_failure_does_not_replace_primary_timeout(self):
        from playwright.sync_api import Error as BrowserError, TimeoutError as BrowserTimeout
        self.run_landing(browser_error=BrowserTimeout('fixture-timeout'),
                         cleanup_error=BrowserError('fixture-cleanup'))

    def test_navigation_timeout_is_reported_without_private_browser_details(self):
        from playwright.sync_api import TimeoutError as BrowserTimeout
        self.run_landing(browser_error=BrowserTimeout('fixture-secret https://private.invalid/?token=fixture-secret'))

    def test_orders_landing_saves_verified_session_before_export_failure(self):
        self.run_landing()

    def test_wrong_merchant_does_not_replace_saved_session(self):
        self.run_landing(other_merchant=True)

    def test_missing_merchant_times_out_without_saving_session(self):
        self.run_landing(no_merchant=True)


class LoginOutcomeTests(unittest.TestCase):
    def check_outcome(self, code, expected):
        with tempfile.TemporaryDirectory() as directory:
            app = create_app({'TESTING': True, 'SECRET_KEY': 'login-outcome-fixture',
                              'DATABASE': str(Path(directory) / 'app.db')})
            result = app.test_cli_runner().invoke(args=['init-db'])
            self.assertEqual(result.exit_code, 0, result.output)
            try:
                with self.assertRaises(ExportError):
                    with login.export_lease(app):
                        raise ExportError('fixture-only', code)
                with app.app_context():
                    row = schedule.get('xml')
                    self.assertEqual(row['state'], expected)
                    self.assertEqual(row['errors'], 1)
                    self.assertIsNone(row['lease_until'])
            finally:
                with app.app_context():
                    db.session.remove()
                    db.engine.dispose()

    def test_timeout_does_not_leave_false_needs_login_status(self):
        self.check_outcome('timeout', 'temporary_error')

    def test_explicit_authentication_error_keeps_needs_login_status(self):
        self.check_outcome('needs_login', 'needs_login')


class NavigationFailureTests(unittest.TestCase):
    def test_authentication_redirect_during_header_lookup_is_retried(self):
        from playwright.sync_api import Error as BrowserError
        page=Mock()
        unavailable=Mock()
        unavailable.all.side_effect=BrowserError('Execution context was destroyed, most likely because of a navigation')
        header=Mock()
        header.is_visible.return_value=True
        ready=Mock()
        ready.all.return_value=[header]
        page.get_by_text.side_effect=[unavailable,ready]
        diagnostics=Mock()
        diagnostics.failure.return_value=None
        with patch.object(login.time,'monotonic',return_value=0):
            login.wait_for_merchant(page,'123456',diagnostics)

    def test_unrelated_browser_failure_is_not_silently_retried(self):
        from playwright.sync_api import Error as BrowserError
        page=Mock()
        error=BrowserError('Target page, context or browser has been closed')
        page.get_by_text.return_value.all.side_effect=error
        diagnostics=Mock()
        diagnostics.failure.return_value=None
        with patch.object(login.time,'monotonic',return_value=0),self.assertRaises(BrowserError) as caught:
            login.wait_for_merchant(page,'123456',diagnostics)
        self.assertIs(caught.exception,error)

    def test_timeout_classification_does_not_reveal_urls_or_session_values(self):
        from playwright.sync_api import TimeoutError as BrowserTimeout
        error=login.browser_failure(BrowserTimeout('fixture-secret https://private.invalid/?token=fixture-secret'))
        self.assertEqual(error.code,'timeout')
        self.assertNotIn('fixture-secret',str(error))
        self.assertNotIn('private.invalid',str(error))

    def test_closed_window_has_a_distinct_actionable_message(self):
        from playwright.sync_api import Error as BrowserError
        error=login.browser_failure(BrowserError('Target page, context or browser has been closed'))
        self.assertEqual(error.code,'interrupted')
        self.assertIn('браузера',str(error))

    def test_network_code_is_safe_but_private_url_is_not_disclosed(self):
        from playwright.sync_api import Error as BrowserError
        error=login.browser_failure(BrowserError('net::ERR_CONNECTION_RESET at https://private.invalid/?token=fixture-secret'))
        self.assertEqual(error.code,'network_error')
        self.assertIn('ERR_CONNECTION_RESET',str(error))
        self.assertNotIn('fixture-secret',str(error))
        self.assertNotIn('private.invalid',str(error))


class NavigationDeadlineTests(unittest.TestCase):
    def test_repeated_redirects_do_not_extend_login_deadline(self):
        from playwright.sync_api import Error as BrowserError
        page = Mock()
        page.get_by_text.return_value.all.side_effect = BrowserError('Execution context was destroyed')
        diagnostics = Mock()
        diagnostics.failure.return_value = None
        with patch.object(login.time, 'monotonic', side_effect=[0, 0, 601]):
            with self.assertRaises(ExportError) as caught:
                login.wait_for_merchant(page, '123456', diagnostics)
        self.assertEqual(caught.exception.code, 'timeout')
        page.wait_for_timeout.assert_called_once_with(1000)


class InteractiveCacheTests(unittest.TestCase):
    def prepare(self, hit=False):
        context = Mock()
        diagnostics = Mock()
        with patch('kaspibot.services.cabinet_assets.CabinetAssets') as factory:
            cache = factory.return_value
            cache.respond.return_value = hit
            result = login.prepare_login_context(context, diagnostics, Path('fixture-private'))
        self.assertIs(result, cache)
        factory.assert_called_once_with(Path('fixture-private/asset-cache'))
        context.on.assert_called_once_with('requestfinished', cache.capture)
        context.route.assert_called_once()
        return context.route.call_args.args[1], cache, diagnostics

    @staticmethod
    def route(url, method='GET', body=None):
        route = Mock()
        route.request.url = url
        route.request.method = method
        route.request.post_data = body
        return route

    def test_public_cached_module_is_served_without_second_download(self):
        handler, cache, diagnostics = self.prepare(hit=True)
        route = self.route('https://kaspi.kz/mc/assets/fixture-AbCd1234.js')
        handler(route)
        cache.respond.assert_called_once_with(route)
        route.continue_.assert_not_called()
        route.abort.assert_not_called()
        diagnostics.blocked.assert_not_called()

    def test_cache_miss_continues_request_without_bypassing_tls(self):
        handler, cache, diagnostics = self.prepare()
        route = self.route('https://kaspi.kz/mc/assets/fixture-AbCd1234.js')
        handler(route)
        cache.respond.assert_called_once_with(route)
        route.continue_.assert_called_once_with()
        route.abort.assert_not_called()
        diagnostics.blocked.assert_not_called()

    def test_offer_write_is_blocked_before_cache_lookup(self):
        handler, cache, diagnostics = self.prepare(hit=True)
        route = self.route('https://mc.shop.kaspi.kz/offers/api/v1/offer/update', 'POST')
        handler(route)
        route.abort.assert_called_once_with()
        route.continue_.assert_not_called()
        cache.respond.assert_not_called()
        diagnostics.blocked.assert_called_once_with(route.request)

    def test_authentication_post_on_observed_https_host_remains_available(self):
        handler, _cache, diagnostics = self.prepare()
        route = self.route('https://idmc.shop.kaspi.kz/fixture-auth', 'POST')
        handler(route)
        route.continue_.assert_called_once_with()
        diagnostics.blocked.assert_not_called()

    def test_external_and_insecure_authentication_posts_remain_blocked(self):
        for url in ('http://idmc.shop.kaspi.kz/fixture-auth',
                    'https://idmc.shop.kaspi.kz:8443/fixture-auth',
                    'https://outside.invalid/fixture-auth'):
            with self.subTest(url=url):
                handler, cache, diagnostics = self.prepare(hit=True)
                route = self.route(url, 'POST')
                handler(route)
                route.abort.assert_called_once_with()
                route.continue_.assert_not_called()
                cache.respond.assert_not_called()
                diagnostics.blocked.assert_called_once_with(route.request)
