import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from app import create_app


class MigrationTests(unittest.TestCase):
    def legacy(self, directory, duplicate=False):
        path=Path(directory)/'legacy.sqlite3'
        with closing(sqlite3.connect(path)) as db,db:
            db.execute("CREATE TABLE users(id INTEGER PRIMARY KEY,username TEXT NOT NULL UNIQUE,password_hash TEXT NOT NULL,failed_attempts INTEGER NOT NULL DEFAULT 0,locked_until INTEGER NOT NULL DEFAULT 0)")
            db.execute("INSERT INTO users(id,username,password_hash) VALUES(7,'Admin','hash')")
            if duplicate:
                db.execute("INSERT INTO users(id,username,password_hash) VALUES(8,'admin','hash')")
            db.execute("CREATE TABLE products(id INTEGER PRIMARY KEY,name TEXT NOT NULL,sku TEXT NOT NULL UNIQUE,price_cents INTEGER NOT NULL,stock INTEGER NOT NULL)")
            db.execute("INSERT INTO products VALUES(12,'Tea|special','T',100,5)")
            db.execute("CREATE TABLE audit_log(id INTEGER PRIMARY KEY,product_id INTEGER NOT NULL REFERENCES products(id),actor_id INTEGER NOT NULL REFERENCES users(id),action TEXT NOT NULL,old_value TEXT,new_value TEXT NOT NULL,occurred_at TEXT NOT NULL)")
            db.execute("INSERT INTO audit_log VALUES(19,12,7,'edit','Tea|special|T|Food|100','Tea|special|T|Food|200','2026-01-01')")
        return path

    def test_b8_b10_legacy_copy_preserves_evidence_ids_foreign_keys_and_constraints(self):
        with tempfile.TemporaryDirectory() as directory:
            path=self.legacy(directory)
            app=create_app({'TESTING':True,'SECRET_KEY':'x','DATABASE':str(path)})
            runner=app.test_cli_runner()
            self.assertEqual(runner.invoke(args=['init-db']).exit_code,0)
            self.assertEqual(runner.invoke(args=['init-db']).exit_code,0)
            self.assertEqual(len(list(Path(directory).glob('*.before-v2-*.sqlite3'))),1)
            with closing(sqlite3.connect(path)) as db:
                db.execute('PRAGMA foreign_keys=ON')
                row=db.execute('SELECT id,product_id,actor_id,old_value,payload FROM audit_log').fetchone()
                self.assertEqual(row[:4],(19,12,7,'Tea|special|T|Food|100'))
                self.assertEqual(json.loads(row[4])['old_raw'],row[3])
                self.assertEqual(db.execute('PRAGMA foreign_key_check').fetchall(),[])
                with self.assertRaises(sqlite3.IntegrityError):
                    db.execute("UPDATE users SET role='root' WHERE id=7")
                with self.assertRaises(sqlite3.IntegrityError):
                    db.execute('DELETE FROM audit_log')
                self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0],2)

    def test_a5_duplicate_names_abort_and_rollback_without_merging(self):
        with tempfile.TemporaryDirectory() as directory:
            path=self.legacy(directory,duplicate=True)
            app=create_app({'TESTING':True,'SECRET_KEY':'x','DATABASE':str(path)})
            result=app.test_cli_runner().invoke(args=['init-db'])
            self.assertNotEqual(result.exit_code,0)
            self.assertIn('Conflicting usernames',result.output)
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0],0)
                self.assertEqual(db.execute('SELECT count(*) FROM users').fetchone()[0],2)
                self.assertNotIn('category',[r[1] for r in db.execute('PRAGMA table_info(products)')])

    def test_b10_future_schema_is_not_downgraded(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'future.sqlite3'
            with closing(sqlite3.connect(path)) as db:
                db.execute('PRAGMA user_version=99')
            app=create_app({'TESTING':True,'SECRET_KEY':'x','DATABASE':str(path)})
            result=app.test_cli_runner().invoke(args=['init-db'])
            self.assertNotEqual(result.exit_code,0)
            self.assertIn('newer',result.output)
