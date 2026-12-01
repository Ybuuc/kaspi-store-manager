import json
import os
import sqlite3
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from unittest.mock import patch

from app import create_app, hash_password, price_cents, stock_value


class SecurityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.database = os.path.join(self.temp.name, 'test.sqlite3')
        self.app = create_app({'TESTING': True, 'SECRET_KEY': 'regression', 'DATABASE': self.database})
        result = self.app.test_cli_runner().invoke(args=['init-db'])
        self.assertEqual(result.exit_code, 0, result.output)
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("INSERT INTO users(username,password_hash,role) VALUES(?,?,'admin')",
                       ('Admin', hash_password('long-correct-password')))
            db.execute("INSERT INTO products(name,sku,price_cents,stock) VALUES('Tea','T',100,5)")
        self.client = self.app.test_client()

    def tearDown(self):
        self.temp.cleanup()

    def token(self):
        self.client.get('/login')
        with self.client.session_transaction() as s:
            return s.get('csrf_token', '')

    def login(self):
        return self.client.post('/login', data={'username': 'Admin', 'password': 'long-correct-password',
                                              'csrf_token': self.token()})

    def test_a1_missing_session_token_rejected(self):
        self.login()
        with self.client.session_transaction() as s:
            s.pop('csrf_token', None)
        r = self.client.post('/products/1/stock', data={'stock': '4', 'csrf_token': 'missing'})
        self.assertEqual(r.status_code, 400)

    def test_a1_login_and_logout_require_csrf(self):
        self.assertEqual(self.client.post('/login', data={'username': 'Admin',
                         'password': 'long-correct-password'}).status_code, 400)
        with self.client.session_transaction() as s:
            self.assertNotIn('user_id', s)
        self.assertEqual(self.login().status_code, 302)
        with self.client.session_transaction() as s:
            self.assertTrue(s.get('csrf_token'))
        self.assertEqual(self.client.post('/logout').status_code, 400)
        self.assertEqual(self.client.get('/products').status_code, 200)

    def test_a2_non_ascii_csrf_is_400(self):
        self.login()
        r = self.client.post('/products/1/stock', data={'stock': '4', 'csrf_token': 'қазақ'})
        self.assertEqual(r.status_code, 400)

    def test_a3_numeric_validation(self):
        for value in ('1e30', '1e999999999', '1_0', 'NaN', 'Infinity', '١٠', '+1', ' 1', '0', '1.001'):
            with self.subTest(price=value), self.assertRaises(ValueError):
                price_cents(value)
        for value in ('9' * 30, '١٠', '-1', '1_0', '1000001'):
            with self.subTest(stock=value), self.assertRaises(ValueError):
                stock_value(value)

    def test_a3_huge_values_return_400_without_writes(self):
        self.login()
        self.client.get('/products/new')
        with self.client.session_transaction() as s:
            token = s.get('csrf_token')
        for route, field, value in (('price', 'price', '1e30'), ('price', 'price', '1e999999999'),
                                    ('stock', 'stock', '9' * 30)):
            with self.subTest(value=value):
                r = self.client.post('/products/1/' + route, data={field: value, 'csrf_token': token})
                self.assertEqual(r.status_code, 400)
        with closing(sqlite3.connect(self.database)) as db:
            self.assertEqual(db.execute('SELECT price_cents, stock FROM products').fetchone(), (100, 5))

    def post(self, path, **data):
        with self.client.session_transaction() as s:
            token = s.get('csrf_token', '')
        return self.client.post(path, data=data | {'csrf_token': token})

    def scalar(self, sql, params=()):
        with closing(sqlite3.connect(self.database)) as db:
            return db.execute(sql, params).fetchone()[0]

    def test_a4_expired_lock_resets_without_relocking_account(self):
        now = int(time.time())
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute('UPDATE users SET failed_attempts=5,locked_until=?', (now - 1,))
        with patch('app.time.time', return_value=now):
            token = self.token()
            r = self.client.post('/login', data={'username':'Admin','password':'wrong','csrf_token':token})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self.scalar('SELECT locked_until FROM users'), 0)
        self.assertEqual(self.scalar('SELECT failed_attempts FROM users'), 0)

    def test_a4_ip_limit_and_expiry_do_not_lock_other_ips(self):
        now = int(time.time())
        with patch('app.time.time', return_value=now):
            # Freeze before issuing a cookie; a later freeze can make its signature future-dated.
            token = self.token()
            for _ in range(5):
                self.client.post('/login', data={'username':'Admin','password':'wrong','csrf_token':token})
            self.assertEqual(self.login().status_code, 400)
            other = self.client.post('/login', data={'username':'Admin','password':'long-correct-password','csrf_token':token},
                                     environ_overrides={'REMOTE_ADDR':'192.0.2.2'})
            self.assertEqual(other.status_code,302)
            self.post('/logout')
        with patch('app.time.time', return_value=now + 901):
            self.assertEqual(self.login().status_code,302)

    def test_a4_all_login_states_hash_once_and_show_generic_error(self):
        import app as application
        token = self.token()
        for username in ('Admin','absent','system'):
            with patch('app.verify_password', wraps=application.verify_password) as verify:
                r = self.client.post('/login',data={'username':username,'password':'wrong','csrf_token':token})
            self.assertEqual(verify.call_count,1)
            self.assertEqual(r.status_code,400)
            self.assertIn('Логин немесе құпиясөз қате.',r.get_data(as_text=True))
            self.assertNotIn('15 минут',r.get_data(as_text=True))

    def test_a5_username_index_and_case_insensitive_login(self):
        with closing(sqlite3.connect(self.database)) as db:
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("INSERT INTO users(username,password_hash) VALUES('admin','x')")
        self.assertEqual(self.client.post('/login',data={'username':'aDMIN','password':'long-correct-password','csrf_token':self.token()}).status_code,302)

    def test_a6_cli_policy_change_reset_and_session_revocation(self):
        runner=self.app.test_cli_runner()
        self.assertNotEqual(runner.invoke(args=['create-user','short','--password','tiny']).exit_code,0)
        self.login()
        self.assertEqual(self.client.get('/account/password').status_code,200)
        self.assertEqual(self.post('/account/password',current_password='wrong',password='new-long-password').status_code,400)
        self.assertEqual(self.post('/account/password',current_password='long-correct-password',password='new-long-password').status_code,302)
        self.assertEqual(self.client.get('/products').status_code,302)
        self.assertEqual(runner.invoke(args=['reset-password','ADMIN','--password','long-correct-password']).exit_code,0)
        self.assertEqual(self.login().status_code,302)

    def test_a6_admin_create_deactivate_and_reactivate(self):
        self.login()
        self.assertEqual(self.post('/admin/users/new',username='worker',password='employee-long-pass').status_code,302)
        user_id=self.scalar("SELECT id FROM users WHERE username='worker'")
        other=self.app.test_client()
        other.get('/login')
        with other.session_transaction() as s:
            token=s['csrf_token']
        self.assertEqual(other.post('/login',data={'username':'worker','password':'employee-long-pass','csrf_token':token}).status_code,302)
        self.assertEqual(self.post(f'/admin/users/{user_id}/active',active='0').status_code,302)
        self.assertEqual(other.get('/products').status_code,302)
        self.assertEqual(self.post('/admin/users/1/active',active='0').status_code,409)
        self.assertEqual(self.post(f'/admin/users/{user_id}/active',active='1').status_code,302)

    def test_a7_cookie_replay_after_logout_rejected(self):
        self.login()
        cookie=self.client.get_cookie('session').value
        self.post('/logout')
        attacker=self.app.test_client()
        attacker.set_cookie('session',cookie)
        self.assertEqual(attacker.get('/products').status_code,302)

    def test_a7_headers_limits_and_long_fields(self):
        self.login()
        r=self.client.get('/products',base_url='https://localhost')
        for name in ('Content-Security-Policy','X-Frame-Options','X-Content-Type-Options','Strict-Transport-Security'):
            self.assertIn(name,r.headers)
        self.assertEqual(r.headers['Cache-Control'],'no-store')
        self.assertEqual(self.client.post('/login',data={'x':'a'*70000}).status_code,413)
        self.assertEqual(self.post('/products/new',name='a'*201,sku='X',category='C',price='1',stock='0').status_code,400)

    def test_b8_json_roundtrip_noop_stock_and_nonproduct_events(self):
        self.login()
        self.assertEqual(self.post('/products/new',name='Tea|special',sku='P|1',category='C|x',price='1',stock='0').status_code,302)
        payload=json.loads(self.scalar("SELECT payload FROM audit_log WHERE action='create'"))
        self.assertEqual(payload['new']['name'],'Tea|special')
        before=self.scalar("SELECT count(*) FROM audit_log WHERE action='stock'")
        self.assertEqual(self.post('/products/1/stock',stock='5',version='0').status_code,302)
        self.assertEqual(self.scalar("SELECT count(*) FROM audit_log WHERE action='stock'"),before)
        self.assertGreater(self.scalar("SELECT count(*) FROM audit_log WHERE entity_type='user' AND action='login'"),0)

    def test_b9_errors_are_localized_and_5xx_have_correlation_id(self):
        @self.app.get('/_test_error')
        def fail():
            raise RuntimeError('private-error-details')
        self.login()
        with self.assertLogs(self.app.logger,level='ERROR') as logs:
            r=self.client.get('/_test_error')
        self.assertEqual(r.status_code,500)
        self.assertNotIn('private-error-details',r.get_data(as_text=True))
        self.assertIn('Сервер қатесі',r.get_data(as_text=True))
        self.assertIn(r.headers['X-Correlation-ID'],' '.join(logs.output))
        self.assertRegex(self.app.logger.handlers[0].formatter.format(logs.records[0]),r'\d{4}-\d{2}-\d{2}')
        self.assertIn('Бет табылмады',self.client.get('/unknown').get_data(as_text=True))

    def test_b10_uninitialized_database_is_controlled_503(self):
        app=create_app({'TESTING':True,'SECRET_KEY':'x','DATABASE':os.path.join(self.temp.name,'empty.sqlite3')})
        with self.assertLogs(app.logger,level='ERROR'):
            r=app.test_client().get('/login')
        self.assertEqual(r.status_code,503)
        self.assertIn('Қызмет уақытша',r.get_data(as_text=True))
        self.assertEqual(self.scalar('PRAGMA user_version'),2)

    def test_c11_order_completion_is_atomic_and_once_only(self):
        self.login()
        self.assertEqual(self.client.get('/orders/new').status_code,200)
        self.assertEqual(self.post('/orders/new',product_id='1',quantity='3').status_code,302)
        for status in ('Өңделуде','Орындалды'):
            self.assertEqual(self.post('/orders/1/status',status=status).status_code,302)
        self.assertEqual(self.scalar('SELECT stock FROM products WHERE id=1'),2)
        self.assertEqual(self.post('/orders/1/status',status='Орындалды').status_code,400)
        self.assertEqual(self.scalar('SELECT stock FROM products WHERE id=1'),2)
        self.assertEqual(self.scalar("SELECT count(*) FROM audit_log WHERE entity_type='order' AND action='order_status'"),2)

    def test_c11_short_stock_rolls_back_entire_order(self):
        self.login()
        self.post('/orders/new',product_id='1',quantity='6')
        self.post('/orders/1/status',status='Өңделуде')
        self.assertEqual(self.post('/orders/1/status',status='Орындалды').status_code,409)
        self.assertEqual(self.scalar('SELECT stock FROM products WHERE id=1'),5)
        self.assertEqual(self.scalar('SELECT status FROM orders WHERE id=1'),'Өңделуде')

    def test_c12_movement_and_optimistic_conflict(self):
        self.login()
        self.assertEqual(self.post('/products/1/movement',quantity='2',direction='out',reason='sale').status_code,302)
        self.assertEqual(self.post('/products/1/stock',stock='10',version='0').status_code,409)
        self.assertEqual(self.post('/products/1/movement',quantity='4',direction='out',reason='sale').status_code,409)
        self.assertEqual(self.post('/products/1/movement',quantity='1',direction='in',reason='').status_code,400)
        self.assertEqual(self.scalar('SELECT stock FROM products WHERE id=1'),3)
        self.assertEqual(self.post('/products/1/movement',quantity='1',direction='in',reason='return').status_code,302)
        self.assertEqual(self.scalar('SELECT stock FROM products WHERE id=1'),4)

    def test_c12_parallel_outgoing_movements_cannot_oversell(self):
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute('UPDATE products SET stock=1 WHERE id=1')
        self.login()
        cookie=self.client.get_cookie('session').value
        with self.client.session_transaction() as s:
            token=s['csrf_token']
        def outgoing(_):
            client=self.app.test_client()
            client.set_cookie('session',cookie)
            return client.post('/products/1/movement',data={'quantity':'1','direction':'out','reason':'sale','csrf_token':token}).status_code
        with ThreadPoolExecutor(max_workers=2) as workers:
            statuses=list(workers.map(outgoing,range(2)))
        self.assertEqual(sorted(statuses),[302,409])
        self.assertEqual(self.scalar('SELECT stock FROM products WHERE id=1'),0)

    def test_c13_pagination_sku_category_and_csv_formula_escape(self):
        with closing(sqlite3.connect(self.database)) as db,db:
            db.executemany("INSERT INTO products(name,sku,category,price_cents,stock) VALUES(?,?,?,100,0)",
                           [(f'Tea{i:03}',f'SKU{i:03}','Food') for i in range(60)])
            db.execute("INSERT INTO products(name,sku,category,price_cents,stock) VALUES('=1+1','FORMULA','Other',123,0)")
        self.login()
        first=self.client.get('/products').get_data(as_text=True)
        self.assertEqual(first.count('<td><a href="/products/'),50)
        second=self.client.get('/products?page=2').get_data(as_text=True)
        self.assertEqual(second.count('<td><a href="/products/'),12)
        self.assertIn('SKU059',self.client.get('/products?q=sku059&category=Food').get_data(as_text=True))
        self.assertNotIn('SKU059',self.client.get('/products?q=sku059&category=Other').get_data(as_text=True))
        csv_response=self.client.get('/products/export.csv?category=Other')
        self.assertIn("'=1+1",csv_response.get_data(as_text=True))
        self.assertIn('1.23',csv_response.get_data(as_text=True))
        self.assertEqual(self.client.get('/products?page='+'9'*30).status_code,400)
        self.assertEqual(self.client.get('/orders?status=unknown').status_code,400)
