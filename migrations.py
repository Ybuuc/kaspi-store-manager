"""Small, transactional SQLite migrations. Run with init-db before serving requests."""
import json
import secrets
import sqlite3
from contextlib import closing
from pathlib import Path

SCHEMA_VERSION = 2


def migrate(connection, database):
    version = connection.execute('PRAGMA user_version').fetchone()[0]
    if version > SCHEMA_VERSION:
        raise ValueError('Database schema is newer than this application')
    if version == SCHEMA_VERSION:
        return
    existing = connection.execute("SELECT 1 FROM sqlite_master WHERE name='users'").fetchone()
    if existing:
        target = Path(str(database) + '.before-v2-' + secrets.token_hex(4) + '.sqlite3')
        with closing(sqlite3.connect(target)) as backup:
            connection.backup(backup)
        target.chmod(0o600)
    # Rebuild users with the original IDs. FK enforcement is restored after the transaction.
    connection.execute('PRAGMA foreign_keys=OFF')
    try:
        connection.execute('BEGIN IMMEDIATE')
        if version < 1:
            initial = [
                """CREATE TABLE IF NOT EXISTS users (
                    id INTEGER PRIMARY KEY, username TEXT NOT NULL UNIQUE, password_hash TEXT NOT NULL,
                    failed_attempts INTEGER NOT NULL DEFAULT 0, locked_until INTEGER NOT NULL DEFAULT 0,
                    role TEXT NOT NULL DEFAULT 'employee' CHECK(role IN ('employee','admin')))""",
                """CREATE TABLE IF NOT EXISTS products (
                    id INTEGER PRIMARY KEY, name TEXT NOT NULL CHECK(length(trim(name))>0),
                    sku TEXT NOT NULL UNIQUE, category TEXT NOT NULL DEFAULT 'Жалпы',
                    price_cents INTEGER NOT NULL CHECK(price_cents>0), stock INTEGER NOT NULL CHECK(stock>=0),
                    archived_at TEXT, low_stock_threshold INTEGER CHECK(low_stock_threshold>=0))""",
                """CREATE TABLE IF NOT EXISTS audit_log (
                    id INTEGER PRIMARY KEY, product_id INTEGER NOT NULL REFERENCES products(id),
                    actor_id INTEGER NOT NULL REFERENCES users(id), action TEXT NOT NULL,
                    old_value TEXT, new_value TEXT NOT NULL,
                    occurred_at TEXT NOT NULL DEFAULT(strftime('%Y-%m-%dT%H:%M:%fZ','now')))""",
                """CREATE TABLE IF NOT EXISTS orders (
                    id INTEGER PRIMARY KEY, ordered_on TEXT NOT NULL,
                    amount_cents INTEGER NOT NULL CHECK(amount_cents>0),
                    status TEXT NOT NULL CHECK(length(trim(status))>0),
                    source TEXT NOT NULL DEFAULT 'demo' CHECK(source IN ('demo','kaspi')))""",
            ]
            for sql in initial:
                connection.execute(sql)
            for table, name, definition in (
                ('products', 'category', "TEXT NOT NULL DEFAULT 'Жалпы'"),
                ('products', 'archived_at', 'TEXT'),
                ('products', 'low_stock_threshold', 'INTEGER CHECK(low_stock_threshold>=0)'),
                ('users', 'role', "TEXT NOT NULL DEFAULT 'employee'"),
            ):
                columns = {r[1] for r in connection.execute('PRAGMA table_info(' + table + ')')}
                if name not in columns:
                    connection.execute('ALTER TABLE ' + table + ' ADD COLUMN ' + name + ' ' + definition)
            connection.execute('PRAGMA user_version=1')
        if version < 2:
            duplicates = connection.execute(
                'SELECT lower(username), group_concat(id) FROM users GROUP BY lower(username) HAVING count(*)>1'
            ).fetchall()
            if duplicates:
                raise ValueError('Conflicting usernames; rename explicitly before migration: ' + str([tuple(r) for r in duplicates]))
            connection.execute("""CREATE TABLE users_v2 (
                id INTEGER PRIMARY KEY, username TEXT NOT NULL UNIQUE, password_hash TEXT NOT NULL,
                failed_attempts INTEGER NOT NULL DEFAULT 0, locked_until INTEGER NOT NULL DEFAULT 0,
                role TEXT NOT NULL DEFAULT 'employee' CHECK(role IN ('employee','admin')),
                active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0,1)))""")
            connection.execute('INSERT INTO users_v2(id,username,password_hash,failed_attempts,locked_until,role) '
                               'SELECT id,username,password_hash,failed_attempts,locked_until,role FROM users')
            connection.execute('DROP TABLE users')
            connection.execute('ALTER TABLE users_v2 RENAME TO users')
            connection.execute('CREATE UNIQUE INDEX users_username_ci ON users(lower(username))')
            connection.execute("UPDATE users SET active=0 WHERE lower(username)='system'")
            connection.execute("""CREATE TABLE audit_log_v2 (
                id INTEGER PRIMARY KEY, product_id INTEGER REFERENCES products(id),
                actor_id INTEGER REFERENCES users(id), action TEXT NOT NULL,
                old_value TEXT, new_value TEXT NOT NULL,
                occurred_at TEXT NOT NULL DEFAULT(strftime('%Y-%m-%dT%H:%M:%fZ','now')),
                entity_type TEXT NOT NULL DEFAULT 'product', entity_id INTEGER,
                payload TEXT NOT NULL DEFAULT '{}' CHECK(json_valid(payload)))""")
            for row in connection.execute('SELECT * FROM audit_log').fetchall():
                # Do not guess boundaries in ambiguous legacy strings. Preserve the original evidence.
                payload = json.dumps({'format': 'legacy', 'old_raw': row['old_value'], 'new_raw': row['new_value']}, ensure_ascii=False)
                connection.execute('INSERT INTO audit_log_v2(id,product_id,actor_id,action,old_value,new_value,occurred_at,entity_type,entity_id,payload) '
                                   "VALUES(?,?,?,?,?,?,?,'product',?,?)",
                                   tuple(row[k] for k in ('id','product_id','actor_id','action','old_value','new_value','occurred_at')) + (row['product_id'],payload))
            connection.execute('DROP TABLE audit_log')
            connection.execute('ALTER TABLE audit_log_v2 RENAME TO audit_log')
            for sql in (
                'CREATE UNIQUE INDEX IF NOT EXISTS products_sku_ci ON products(lower(sku))',
                "CREATE TRIGGER audit_log_no_update BEFORE UPDATE ON audit_log BEGIN SELECT RAISE(ABORT,'audit log is immutable'); END",
                "CREATE TRIGGER audit_log_no_delete BEFORE DELETE ON audit_log BEGIN SELECT RAISE(ABORT,'audit log is immutable'); END",
                'CREATE INDEX audit_log_product_time ON audit_log(product_id,occurred_at,id)',
                'CREATE TABLE sessions(token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id), expires_at INTEGER NOT NULL)',
                'CREATE INDEX sessions_expiry ON sessions(expires_at)',
                'CREATE TABLE login_limits(key TEXT PRIMARY KEY, attempts INTEGER NOT NULL, expires_at INTEGER NOT NULL)',
                "CREATE TABLE order_items(order_id INTEGER NOT NULL REFERENCES orders(id), product_id INTEGER NOT NULL REFERENCES products(id), quantity INTEGER NOT NULL CHECK(quantity BETWEEN 1 AND 1000000), unit_price_cents INTEGER NOT NULL CHECK(unit_price_cents BETWEEN 1 AND 10000000000), PRIMARY KEY(order_id,product_id))",
                'ALTER TABLE products ADD COLUMN version INTEGER NOT NULL DEFAULT 0',
                'PRAGMA user_version=2',
            ):
                connection.execute(sql)
        if connection.execute('PRAGMA foreign_key_check').fetchall():
            raise ValueError('Foreign key check failed; migration rolled back')
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.execute('PRAGMA foreign_keys=ON')
