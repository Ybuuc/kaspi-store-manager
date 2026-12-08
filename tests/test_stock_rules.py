import sqlite3
import time
import unittest
from contextlib import closing
from io import BytesIO

from openpyxl import Workbook

from kaspibot.models import db, IncomingItem, Product
from tests import test_archive_first as base


class StockRuleTests(unittest.TestCase):
    setUp = base.ArchiveFirstTests.setUp
    tearDown = base.ArchiveFirstTests.tearDown
    snapshot = base.ArchiveFirstTests.snapshot
    login = base.ArchiveFirstTests.login

    def set_stock(self, stock, onway):
        with self.app.app_context():
            p = db.session.get(Product, 19)
            p.stock_qty, p.onway_qty, p.reserved_qty = stock, onway, 0
            db.session.commit()

    def quantities(self):
        with self.app.app_context():
            p = db.session.get(Product, 19)
            return p.stock_qty, p.onway_qty

    def upload(self, token, content):
        return self.client.post('/import', data=dict(
            csrf_token=token, sale_date='2026-12-01', file=(BytesIO(content), 'sales.xlsx')))

    def workbook(self, rows):
        wb = Workbook()
        wb.active.append(['name'])
        for _ in range(rows):
            wb.active.append(['tea export'])
        out = BytesIO()
        wb.save(out)
        return out.getvalue()

    def test_sale_of_onway_unit_leaves_the_stock(self):
        token = self.login()
        self.set_stock(10, 1)
        self.assertEqual(self.upload(token, self.workbook(3)).status_code, 200)
        self.assertEqual(self.quantities(), (7, 0))

    def test_sale_larger_than_stock_is_blocked(self):
        token = self.login()
        self.set_stock(2, 2)
        self.upload(token, self.workbook(3))
        self.assertEqual(self.quantities(), (2, 2))

    def test_unreadable_file_is_not_a_server_error(self):
        token = self.login()
        self.assertEqual(self.upload(token, b'not an xlsx').status_code, 302)

    def test_onway_cannot_exceed_available(self):
        headers = {'X-CSRF-Token': self.login()}
        self.set_stock(1, 1)
        result = self.client.post('/api/onway/add', json=dict(product_id=19, sale_price=3000), headers=headers)
        self.assertEqual(result.status_code, 409)
        self.assertEqual(self.quantities(), (1, 1))

    def test_archived_product_rejects_incoming(self):
        headers = {'X-CSRF-Token': self.login()}
        with self.app.app_context():
            db.session.get(Product, 19).archived_at = '2026-12-01'
            db.session.commit()
        result = self.client.post('/api/incoming/add', headers=headers,
                                  json=dict(product_id=19, qty=1, purchase_price=100))
        self.assertEqual(result.status_code, 409)
        with self.app.app_context():
            self.assertEqual(IncomingItem.query.filter_by(product_id=19).count(), 0)

    def test_expired_lock_gives_new_attempts(self):
        with closing(sqlite3.connect(self.database)) as conn, conn:
            conn.execute("UPDATE users SET failed_attempts=5, locked_until=? WHERE username='admin'",
                         (int(time.time()) - 1,))
        self.client.post('/management/login', data=dict(username='admin', password='wrong'))
        with closing(sqlite3.connect(self.database)) as conn:
            row = conn.execute("SELECT failed_attempts, locked_until FROM users WHERE username='admin'").fetchone()
        self.assertEqual(row, (1, 0))


if __name__ == '__main__':
    unittest.main()
