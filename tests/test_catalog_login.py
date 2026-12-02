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
    def run_landing(self, other_merchant=False, no_merchant=False):
        with tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
            root = Path(directory)
            app = SimpleNamespace(config={'KASPI_CATALOG_MERCHANT_ID': '123456'}, app_context=nullcontext)
            runtime = MagicMock()
            browser = runtime.chromium.launch.return_value
            context = browser.new_context.return_value
            page = context.new_page.return_value
            page.url = 'https://kaspi.kz/mc/#/orders?status=NEW'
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
            with self.assertRaisesRegex(ExportError, expected):
                login.main()
            if other_merchant or no_merchant:
                save.assert_not_called()
                export.assert_not_called()
            else:
                save.assert_called_once_with(context, root / '.local-catalog/kaspi-session.json')
                export.assert_called_once()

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
