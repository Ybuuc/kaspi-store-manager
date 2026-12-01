"""Small, runnable MVP for employee access and the product catalogue."""

import csv
import hashlib
import hmac
import io
import json
import logging
import os
import re
import secrets
import sqlite3
import time
from contextlib import closing
from datetime import date, datetime, timezone
from functools import wraps
from pathlib import Path

import click
from flask import (
    Flask,
    Response,
    abort,
    g,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from werkzeug.exceptions import HTTPException

from migrations import SCHEMA_VERSION, migrate

ORDER_TRANSITIONS = {
    "Жаңа": ("Өңделуде", "Бас тартылды"),
    "Өңделуде": ("Орындалды", "Бас тартылды"),
    "Орындалды": (),
    "Бас тартылды": (),
}


def hash_password(password, salt=None):
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=16384, r=8, p=1)
    return f"{salt.hex()}${digest.hex()}"


def verify_password(password, stored):
    try:
        salt_hex, digest_hex = stored.split("$", 1)
        candidate = hash_password(password, bytes.fromhex(salt_hex))
        return hmac.compare_digest(candidate, stored)
    except (ValueError, TypeError):
        return False


MAX_PRICE_CENTS = 10_000_000_000  # 100 million tenge
MAX_STOCK = 1_000_000
LOGIN_ERROR = "Логин немесе құпиясөз қате."
DUMMY_HASH = hash_password(secrets.token_urlsafe(32))


def price_cents(value):
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,9}(?:\.[0-9]{1,2})?", value):
        whole, _, fraction = value.partition(".")
        cents = int(whole) * 100 + int((fraction + "00")[:2])
        if 1 <= cents <= MAX_PRICE_CENTS:
            return cents
    raise ValueError("Баға: 0.01–100000000.00, ең көбі екі ондық таңба.")


def stock_value(value):
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,7}", value):
        number = int(value)
        if number <= MAX_STOCK:
            return number
    raise ValueError("Қалдық: 0–1000000 аралығындағы бүтін сан.")


def text_value(value, maximum, label):
    value = value.strip()
    if not value or len(value) > maximum:
        raise ValueError(f"{label}: 1–{maximum} таңба.")
    return value


def validate_password(password):
    if not 15 <= len(password) <= 128:
        raise ValueError("Құпиясөз 15–128 таңбадан тұруы керек.")


def validate_username(value):
    value = value.strip()
    # SQLite lower() is ASCII-only. New logins use a defined ASCII alphabet.
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", value) or value.lower() == "system":
        raise ValueError("Логин: 1–64 ASCII әріп, сан немесе _ . -")
    return value


def create_app(test_config=None):
    app = Flask(__name__, instance_relative_config=True)
    app.config.from_mapping(
        SECRET_KEY=os.environ.get("KSM_SECRET_KEY"),
        DATABASE=os.environ.get("KSM_DATABASE", str(Path(app.instance_path) / "kaspi-store-manager.sqlite3")),
        MAX_CONTENT_LENGTH=64 * 1024,
        MAX_FORM_MEMORY_SIZE=16 * 1024,
        MAX_FORM_PARTS=32,
        SESSION_TTL=8 * 60 * 60,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=os.environ.get("KSM_HTTPS", "1") != "0",
    )
    if test_config:
        app.config.update(test_config)
    if not app.config["SECRET_KEY"]:
        raise RuntimeError("Set KSM_SECRET_KEY to a long random value before starting the app")
    Path(app.config["DATABASE"]).parent.mkdir(parents=True, exist_ok=True)

    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(asctime)sZ %(levelname)s %(message)s"))
    handler.formatter.converter = time.gmtime
    if not app.logger.handlers:
        app.logger.addHandler(handler)
    else:
        for existing in app.logger.handlers:
            existing.setFormatter(handler.formatter)

    def db():
        if "db" not in g:
            g.db = sqlite3.connect(app.config["DATABASE"])
            g.db.row_factory = sqlite3.Row
            g.db.create_function("casefold", 1, lambda value: value.casefold(), deterministic=True)
            g.db.execute("PRAGMA foreign_keys = ON")
        return g.db

    @app.teardown_appcontext
    def close_db(_error):
        connection = g.pop("db", None)
        if connection is not None:
            connection.close()

    def init_db():
        try:
            migrate(db(), app.config["DATABASE"])
        except (ValueError, sqlite3.Error) as exc:
            raise click.ClickException(str(exc)) from exc

    @app.cli.command("init-db")
    def init_db_command():
        init_db()
        click.echo("Database initialized")

    @app.cli.command("backup-db")
    @click.argument("output_dir", type=click.Path(file_okay=False, path_type=Path))
    def backup_db_command(output_dir):
        if not output_dir.is_dir():
            raise click.ClickException("Backup directory must already exist")
        if not Path(app.config["DATABASE"]).is_file():
            raise click.ClickException("Initialize the database before backing it up")
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        target = output_dir / f"ksm-{stamp}-{secrets.token_hex(4)}.sqlite3"
        try:
            with closing(sqlite3.connect(target)) as backup:
                db().backup(backup)
                integrity = backup.execute("PRAGMA integrity_check").fetchone()[0]
                if integrity != "ok":
                    raise sqlite3.DatabaseError(integrity)
        except (OSError, sqlite3.Error) as exc:
            target.unlink(missing_ok=True)
            raise click.ClickException(f"Backup failed: {exc}") from exc
        click.echo(f"Backup created: {target}")

    @app.cli.command("create-user")
    @click.argument("username")
    @click.password_option()
    @click.option("--role", type=click.Choice(["employee", "admin"]), default="employee")
    def create_user_command(username, password, role):
        init_db()
        try:
            username = validate_username(username)
            validate_password(password)
        except ValueError as exc:
            raise click.ClickException(str(exc)) from exc
        try:
            created = db().execute("INSERT INTO users (username, password_hash, role) VALUES (?, ?, ?)",
                                   (username.strip(), hash_password(password), role))
            audit(None, "user_create", None, username, entity_type="user", entity_id=created.lastrowid, reason="CLI")
            db().commit()
        except sqlite3.IntegrityError as exc:
            raise click.ClickException("Username already exists") from exc
        click.echo("User created")

    @app.cli.command("add-product")
    @click.argument("name")
    @click.argument("sku")
    @click.argument("price")
    @click.argument("stock", type=int)
    def add_product_command(name, sku, price, stock):
        init_db()
        try:
            cents = price_cents(price)
            stock = stock_value(str(stock))
            name = text_value(name, 200, "Атауы")
            sku = text_value(sku, 64, "SKU")
        except ValueError as exc:
            raise click.ClickException(str(exc)) from exc
        if not name.strip() or not sku.strip() or stock < 0:
            raise click.ClickException("Provide name, SKU and nonnegative stock")
        try:
            db().execute("INSERT OR IGNORE INTO users (username, password_hash, role, active) VALUES (?, ?, ?, 0)",
                         ("system", hash_password(secrets.token_urlsafe(32)), "employee"))
            system_id = db().execute("SELECT id FROM users WHERE username = 'system'").fetchone()[0]
            cursor = db().execute("INSERT INTO products (name, sku, price_cents, stock) VALUES (?, ?, ?, ?)",
                                  (name.strip(), sku.strip(), cents, stock))
            audit(cursor.lastrowid, "create", None,
                  {"name": name, "sku": sku, "category": "Жалпы", "price_cents": cents, "stock": stock}, actor_id=system_id)
            db().commit()
        except sqlite3.IntegrityError as exc:
            db().rollback()
            raise click.ClickException("SKU already exists or product data is invalid") from exc
        click.echo("Product added")

    @app.cli.command("add-demo-order")
    @click.argument("ordered_on")
    @click.argument("amount")
    @click.argument("status")
    def add_demo_order_command(ordered_on, amount, status):
        init_db()
        try:
            if date.fromisoformat(ordered_on).isoformat() != ordered_on:
                raise ValueError("Date must use YYYY-MM-DD")
            cents = price_cents(amount)
        except ValueError as exc:
            raise click.ClickException(str(exc)) from exc
        status = status.strip()
        if status not in ORDER_TRANSITIONS:
            raise click.ClickException("Use an approved order status: " + ", ".join(ORDER_TRANSITIONS))
        created = db().execute(
            "INSERT INTO orders (ordered_on, amount_cents, status, source) VALUES (?, ?, ?, 'demo')",
            (ordered_on, cents, status),
        )
        audit(None, "order_create", None, {"amount_cents": cents, "status": status},
              entity_type="order", entity_id=created.lastrowid, reason="CLI demo without items")
        db().commit()
        click.echo("Demo order added")

    @app.before_request
    def load_user():
        g.correlation_id = secrets.token_hex(16)
        g.user = None
        if request.content_length and request.content_length > app.config['MAX_CONTENT_LENGTH']:
            abort(413)
        if request.endpoint == "static":
            return
        if db().execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
            abort(503, description="Дерекқор дайын емес. Әкімші init-db командасын орындауы керек.")
        if "user_id" in session:
            sid = session.get("sid", "")
            g.user = db().execute(
                "SELECT u.id,u.username,u.role FROM users u JOIN sessions s ON s.user_id=u.id "
                "WHERE u.id=? AND u.active=1 AND s.token_hash=? AND s.expires_at>?",
                (session["user_id"], hashlib.sha256(sid.encode()).hexdigest(), int(time.time())),
            ).fetchone()
            if g.user is None:
                session.clear()

    @app.after_request
    def security_headers(response):
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; object-src 'none'; base-uri 'none'; "
            "frame-ancestors 'none'; form-action 'self'"
        )
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["X-Correlation-ID"] = getattr(g, "correlation_id", "unknown")
        if request.endpoint != "static":
            response.headers["Cache-Control"] = "no-store"
        if app.config["SESSION_COOKIE_SECURE"] or request.is_secure:
            response.headers["Strict-Transport-Security"] = "max-age=31536000"
        if response.status_code >= 500:
            app.logger.error("http_5xx status=%s correlation_id=%s path=%s", response.status_code,
                             getattr(g, "correlation_id", "unknown"), request.path)
        return response

    @app.errorhandler(HTTPException)
    def http_error(error):
        if "db" in g:
            db().rollback()
        messages = {400: "Сұрау дұрыс емес.", 403: "Кіруге рұқсат жоқ.", 404: "Бет табылмады.",
                    409: "Деректер өзгерген. Бетті жаңартыңыз.", 413: "Сұрау тым үлкен.",
                    500: "Сервер қатесі.", 503: "Қызмет уақытша қолжетімсіз."}
        return render_template("error.html", code=error.code,
                               message=messages.get(error.code, "Сұрауды орындау мүмкін емес.")), error.code

    @app.errorhandler(Exception)
    def unexpected_error(error):
        if "db" in g:
            db().rollback()
        app.logger.error("unhandled_exception correlation_id=%s", getattr(g, "correlation_id", "unknown"),
                         exc_info=True)
        return render_template("error.html", code=500, message="Сервер қатесі."), 500

    @app.get("/")
    def index():
        return redirect(url_for("products" if g.user else "login"))

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if g.user:
            return redirect(url_for("products"))
        error = None
        if request.method == "POST":
            check_csrf()
            username = request.form.get("username", "").strip()
            password = request.form.get("password", "")
            now = int(time.time())
            # Shared SQLite counters work across WSGI workers. Never trust X-Forwarded-For directly.
            ip = request.remote_addr or "unknown"
            keys = [hmac.new(app.secret_key.encode(), json.dumps(parts).encode(), "sha256").hexdigest()
                    for parts in (("ip", ip), ("pair", ip, username.lower()))]
            db().execute("BEGIN IMMEDIATE")
            db().execute("DELETE FROM login_limits WHERE expires_at<=?", (now,))
            counters = []
            for key in keys:
                db().execute("INSERT INTO login_limits(key,attempts,expires_at) VALUES(?,0,?) "
                             "ON CONFLICT(key) DO NOTHING", (key, now + 900))
                counters.append(db().execute("SELECT attempts FROM login_limits WHERE key=?", (key,)).fetchone()[0])
                db().execute("UPDATE login_limits SET attempts=attempts+1 WHERE key=?", (key,))
            db().commit()
            user = db().execute("SELECT * FROM users WHERE lower(username)=lower(?)", (username,)).fetchone()
            # Exactly one scrypt for present, absent, inactive and throttled accounts.
            valid = verify_password(password if len(password) <= 128 else "", user["password_hash"] if user else DUMMY_HASH)
            limited = counters[0] >= 30 or counters[1] >= 5
            locked = user is not None and user["locked_until"] > now
            if user is not None and not locked and user["locked_until"]:
                db().execute("UPDATE users SET failed_attempts=0,locked_until=0 WHERE id=?", (user["id"],))
            if valid and user["active"] and username.lower() != "system" and not limited and not locked:
                db().execute("UPDATE users SET failed_attempts=0,locked_until=0 WHERE id=?", (user["id"],))
                db().execute("DELETE FROM login_limits WHERE key=?", (keys[1],))
                db().execute("DELETE FROM sessions WHERE expires_at<=?", (now,))
                sid = secrets.token_urlsafe(32)
                db().execute("INSERT INTO sessions VALUES(?,?,?)", (hashlib.sha256(sid.encode()).hexdigest(),
                             user["id"], now + app.config["SESSION_TTL"]))
                audit(None, "login", None, "success", entity_type="user", entity_id=user["id"], actor_id=user["id"])
                db().commit()
                session.clear()
                session.update(user_id=user["id"], sid=sid, csrf_token=secrets.token_urlsafe(32))
                return redirect(url_for("products"))
            # Account-wide locks no longer grow from unauthenticated requests.
            audit(None, "login_failed", None, "failure", entity_type="user", entity_id=user["id"] if user else None)
            db().commit()
            error = LOGIN_ERROR
        return render_template("login.html", error=error), (400 if error else 200)

    @app.post("/logout")
    def logout():
        check_csrf()
        if g.user:
            db().execute("DELETE FROM sessions WHERE token_hash=?", (hashlib.sha256(session["sid"].encode()).hexdigest(),))
            audit(None, "logout", None, "success", entity_type="user", entity_id=g.user["id"])
            db().commit()
        session.clear()
        return redirect(url_for("login"))

    def require_login():
        if g.user is None:
            return redirect(url_for("login"))
        return None

    def login_required(fn):
        @wraps(fn)
        def wrapped(*args, **kwargs):
            denied = require_login()
            return denied if denied else fn(*args, **kwargs)
        return wrapped

    def admin_required(fn):
        @wraps(fn)
        @login_required
        def wrapped(*args, **kwargs):
            if g.user["role"] != "admin":
                abort(403, description="Бұл бетке тек әкімші кіре алады.")
            return fn(*args, **kwargs)
        return wrapped

    def csrf_token():
        if "csrf_token" not in session:
            session["csrf_token"] = secrets.token_urlsafe(32)
        return session["csrf_token"]

    app.jinja_env.globals["csrf_token"] = csrf_token

    def check_csrf():
        expected = session.get("csrf_token")
        supplied = request.form.get("csrf_token", "")
        if (not isinstance(expected, str) or not expected or len(supplied) > 128
                or not hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8"))):
            abort(400, description="Сұрауды растау мүмкін болмады.")

    def product_by_id(product_id):
        product = db().execute(
            "SELECT id, name, sku, category, price_cents, stock, archived_at, low_stock_threshold, version "
            "FROM products WHERE id = ?",
            (product_id,),
        ).fetchone()
        if product is None:
            abort(404, description="Тауар табылмады.")
        return product

    def product_fields(form):
        name = text_value(form.get("name", ""), 200, "Атауы")
        sku = text_value(form.get("sku", ""), 64, "SKU")
        category = text_value(form.get("category", ""), 100, "Санат")
        if not name or not sku or not category:
            raise ValueError("Атауы, SKU және санат міндетті.")
        return name, sku, category, price_cents(form.get("price", ""))

    def audit(product_id, action, old_value, new_value, *, entity_type="product", entity_id=None, actor_id=None, reason=None):
        actor_id = actor_id or (g.user["id"] if getattr(g, "user", None) else None)
        payload = json.dumps({"format": "v2", "old": old_value, "new": new_value, "reason": reason,
                              "correlation_id": getattr(g, "correlation_id", None)}, ensure_ascii=False)
        def serialized(value):
            if value is None:
                return None
            return json.dumps(value, ensure_ascii=False) if isinstance(value, dict) else str(value)
        db().execute(
            "INSERT INTO audit_log(product_id,actor_id,action,old_value,new_value,entity_type,entity_id,payload) VALUES(?,?,?,?,?,?,?,?)",
            (product_id, actor_id, action, serialized(old_value), serialized(new_value) or "", entity_type,
             entity_id if entity_id is not None else product_id, payload),
        )

    def page_number():
        value = request.args.get("page", "1")
        if not re.fullmatch(r"[0-9]{1,7}", value) or int(value) < 1:
            abort(400)
        return int(value)

    def catalog_query(archived=False):
        query = request.args.get("q", "").strip()
        category = request.args.get("category", "").strip()
        if len(query) > 200 or len(category) > 100:
            abort(400)
        condition = "archived_at IS NOT NULL" if archived else "archived_at IS NULL"
        sql = ("SELECT * FROM products WHERE " + condition +
               " AND (instr(casefold(name),casefold(?))>0 OR instr(casefold(sku),casefold(?))>0) "
               "AND (?='' OR category=?) ORDER BY name,id")
        return sql, (query, query, category, category)

    def catalog_page(archived=False):
        page = page_number()
        sql, params = catalog_query(archived)
        rows = db().execute(sql + " LIMIT 51 OFFSET ?", params + ((page-1)*50,)).fetchall()
        return render_template("archive.html" if archived else "products.html", products=rows[:50],
                               query=request.args.get("q", ""), category=request.args.get("category", ""),
                               page=page, has_next=len(rows)>50)

    @app.get("/products")
    @login_required
    def products():
        return catalog_page()

    @app.get("/products/export.csv")
    @login_required
    def export_products():
        sql, params = catalog_query(request.args.get("archived") == "1")
        output = io.StringIO(newline="")
        writer = csv.writer(output)
        writer.writerow(("name", "sku", "category", "price_KZT", "stock"))
        def safe_cell(value):
            value = str(value)
            return "'" + value if value.lstrip().startswith(("=", "+", "-", "@")) or value.startswith(("\t", "\r", "\n")) else value
        for row in db().execute(sql, params):
            cents = row["price_cents"]
            writer.writerow([safe_cell(row[k]) for k in ("name", "sku", "category")] +
                            [f"{cents // 100}.{cents % 100:02d}", row["stock"]])
        return Response("\ufeff" + output.getvalue(), mimetype="text/csv",
                        headers={"Content-Disposition": "attachment; filename=products.csv"})

    @app.get("/orders")
    @login_required
    def orders():
        status = request.args.get("status", "").strip()
        if status and status not in ORDER_TRANSITIONS:
            abort(400)
        page = page_number()
        rows = db().execute("SELECT * FROM orders WHERE (?='' OR status=?) "
                            "ORDER BY ordered_on DESC,id DESC LIMIT 51 OFFSET ?",
                            (status,status,(page-1)*50)).fetchall()
        return render_template("orders.html", orders=rows[:50], status=status, transitions=ORDER_TRANSITIONS,
                               page=page, has_next=len(rows)>50)

    @app.route("/orders/new", methods=["GET", "POST"])
    @login_required
    def order_new():
        error = None
        if request.method == "POST":
            check_csrf()
            try:
                product_id = stock_value(request.form.get("product_id", ""))
                quantity = stock_value(request.form.get("quantity", ""))
                if quantity == 0:
                    raise ValueError("Саны 0-ден үлкен болуы керек.")
                db().execute("BEGIN IMMEDIATE")
                product = product_by_id(product_id)
                amount = product["price_cents"] * quantity
                if product["archived_at"] or amount > MAX_PRICE_CENTS:
                    raise ValueError("Тауар немесе сома дұрыс емес.")
                order = db().execute("INSERT INTO orders(ordered_on,amount_cents,status,source) VALUES(?,?,'Жаңа','demo')",
                                     (date.today().isoformat(), amount))
                db().execute("INSERT INTO order_items VALUES(?,?,?,?)", (order.lastrowid,product_id,quantity,product["price_cents"]))
                audit(None,"order_create",None,{"product_id":product_id,"quantity":quantity,"unit_price_cents":product["price_cents"]},
                      entity_type="order",entity_id=order.lastrowid)
                db().commit()
                return redirect(url_for("orders"))
            except ValueError as exc:
                db().rollback()
                error = str(exc)
        return render_template("order_form.html",error=error), (400 if error else 200)

    @app.post("/orders/<int:order_id>/status")
    @login_required
    def change_order_status(order_id):
        check_csrf()
        db().execute("BEGIN IMMEDIATE")
        order = db().execute("SELECT id, status FROM orders WHERE id = ?", (order_id,)).fetchone()
        if order is None:
            abort(404, description="Тапсырыс табылмады.")
        new_status = request.form.get("status", "")
        if new_status not in ORDER_TRANSITIONS.get(order["status"], ()):
            abort(400, description="Бұл статусқа ауысуға болмайды.")
        if new_status == "Орындалды":
            items = db().execute("SELECT * FROM order_items WHERE order_id=? ORDER BY product_id", (order_id,)).fetchall()
            for item in items:
                product = product_by_id(item["product_id"])
                changed = db().execute("UPDATE products SET stock=stock-?,version=version+1 "
                                       "WHERE id=? AND stock>=? AND archived_at IS NULL",
                                       (item["quantity"],item["product_id"],item["quantity"]))
                if changed.rowcount != 1:
                    abort(409)
                audit(item["product_id"], "stock", str(product["stock"]), str(product["stock"]-item["quantity"]),
                      reason=f"order:{order_id}")
        db().execute("UPDATE orders SET status = ? WHERE id = ?", (new_status, order_id))
        audit(None,"order_status",order["status"],new_status,entity_type="order",entity_id=order_id)
        db().commit()
        return redirect(url_for("orders"))

    @app.get("/products/archive")
    @login_required
    def product_archive():
        return catalog_page(archived=True)

    @app.get("/products/<int:product_id>")
    @login_required
    def product_detail(product_id):
        return render_template("product.html", product=product_by_id(product_id))

    @app.get("/products/<int:product_id>/price-history")
    @admin_required
    def price_history(product_id):
        product = product_by_id(product_id)
        rows = db().execute("""
            SELECT audit_log.id, audit_log.action, audit_log.old_value, audit_log.new_value,
                   audit_log.occurred_at, users.username
            FROM audit_log JOIN users ON users.id = audit_log.actor_id
            WHERE audit_log.product_id = ? AND audit_log.action IN ('price', 'edit')
            ORDER BY audit_log.occurred_at, audit_log.id
        """, (product_id,)).fetchall()
        changes = []
        for row in rows:
            if row["action"] == "price":
                old, new = row["old_value"], row["new_value"]
            else:
                continue  # Raw legacy edits are preserved in the audit report.
            if not old or not new or not old.isdecimal() or not new.isdecimal():
                continue
            changes.append({"old": int(old), "new": int(new), "occurred_at": row["occurred_at"],
                            "username": row["username"]})
        return render_template("price_history.html", product=product, changes=changes)

    @app.post("/products/<int:product_id>/archive")
    @login_required
    def product_archive_add(product_id):
        check_csrf()
        product = product_by_id(product_id)
        if product["archived_at"] is not None:
            abort(409, description="Тауар архивте тұр.")
        db().execute(
            "UPDATE products SET archived_at = strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE id = ?",
            (product_id,),
        )
        archived_at = db().execute("SELECT archived_at FROM products WHERE id = ?", (product_id,)).fetchone()[0]
        audit(product_id, "archive", None, archived_at)
        db().commit()
        return redirect(url_for("product_archive"))

    @app.post("/products/<int:product_id>/restore")
    @login_required
    def product_archive_restore(product_id):
        check_csrf()
        product = product_by_id(product_id)
        if product["archived_at"] is None:
            abort(409, description="Тауар архивте жоқ.")
        db().execute("UPDATE products SET archived_at = NULL WHERE id = ?", (product_id,))
        audit(product_id, "restore", product["archived_at"], "active")
        db().commit()
        return redirect(url_for("product_detail", product_id=product_id))

    @app.route("/products/new", methods=["GET", "POST"])
    @login_required
    def product_new():
        error = None
        if request.method == "POST":
            check_csrf()
            try:
                name, sku, category, cents = product_fields(request.form)
                stock = stock_value(request.form.get("stock", ""))
                cursor = db().execute(
                    "INSERT INTO products (name, sku, category, price_cents, stock) VALUES (?, ?, ?, ?, ?)",
                    (name, sku, category, cents, stock),
                )
                audit(cursor.lastrowid, "create", None, {"name": name, "sku": sku, "category": category, "price_cents": cents, "stock": stock})
                db().commit()
                return redirect(url_for("product_detail", product_id=cursor.lastrowid))
            except ValueError as exc:
                error = str(exc)
            except sqlite3.IntegrityError:
                db().rollback()
                error = "SKU қайталанбауы тиіс."
        return render_template("product_form.html", product=None, error=error), (400 if error else 200)

    @app.route("/products/<int:product_id>/edit", methods=["GET", "POST"])
    @login_required
    def product_edit(product_id):
        product = product_by_id(product_id)
        if product["archived_at"] is not None:
            abort(409, description="Алдымен тауарды архивтен қайтарыңыз.")
        error = None
        if request.method == "POST":
            check_csrf()
            try:
                name, sku, category, cents = product_fields(request.form)
                old = {key: product[key] for key in ("name", "sku", "category")}
                new = {"name": name, "sku": sku, "category": category}
                db().execute(
                    "UPDATE products SET name = ?, sku = ?, category = ?, price_cents = ? WHERE id = ?",
                    (name, sku, category, cents, product_id),
                )
                if old != new:
                    audit(product_id, "edit", old, new)
                if product["price_cents"] != cents:
                    audit(product_id, "price", str(product["price_cents"]), str(cents))
                db().commit()
                return redirect(url_for("product_detail", product_id=product_id))
            except ValueError as exc:
                error = str(exc)
            except sqlite3.IntegrityError:
                db().rollback()
                error = "SKU қайталанбауы тиіс."
        return render_template("product_form.html", product=product, error=error), (400 if error else 200)

    @app.route("/products/<int:product_id>/price", methods=["GET", "POST"])
    @login_required
    def product_price(product_id):
        product = product_by_id(product_id)
        if product["archived_at"] is not None:
            abort(409, description="Алдымен тауарды архивтен қайтарыңыз.")
        error = None
        if request.method == "POST":
            check_csrf()
            try:
                cents = price_cents(request.form.get("price", ""))
                if cents != product["price_cents"]:
                    db().execute("UPDATE products SET price_cents = ? WHERE id = ?", (cents, product_id))
                    audit(product_id, "price", str(product["price_cents"]), str(cents))
                    db().commit()
                return redirect(url_for("product_detail", product_id=product_id))
            except ValueError as exc:
                error = str(exc)
        return render_template("price_form.html", product=product, error=error), (400 if error else 200)

    @app.route("/products/<int:product_id>/threshold", methods=["GET", "POST"])
    @login_required
    def product_threshold(product_id):
        product = product_by_id(product_id)
        if product["archived_at"] is not None:
            abort(409, description="Алдымен тауарды архивтен қайтарыңыз.")
        error = None
        if request.method == "POST":
            check_csrf()
            try:
                value = request.form.get("threshold", "").strip()
                threshold = stock_value(value) if value else None
                if threshold != product["low_stock_threshold"]:
                    db().execute(
                        "UPDATE products SET low_stock_threshold = ? WHERE id = ?",
                        (threshold, product_id),
                    )
                    old = product["low_stock_threshold"]
                    audit(product_id, "threshold", str(old) if old is not None else None,
                          str(threshold) if threshold is not None else "unset")
                    db().commit()
                return redirect(url_for("product_detail", product_id=product_id))
            except ValueError as exc:
                error = str(exc)
        return render_template("threshold_form.html", product=product, error=error), (400 if error else 200)

    @app.route("/products/<int:product_id>/stock", methods=["GET", "POST"])
    @login_required
    def product_stock(product_id):
        product = product_by_id(product_id)
        if product["archived_at"] is not None:
            abort(409, description="Алдымен тауарды архивтен қайтарыңыз.")
        error = None
        if request.method == "POST":
            check_csrf()
            try:
                stock = stock_value(request.form.get("stock", ""))
                version = request.form.get("version", "")
                if not re.fullmatch(r"[0-9]{1,12}", version):
                    raise ValueError("Бетті жаңартыңыз.")
                if stock != product["stock"]:
                    changed = db().execute("UPDATE products SET stock=?,version=version+1 WHERE id=? AND version=? AND archived_at IS NULL",
                                           (stock, product_id, int(version)))
                    if changed.rowcount != 1:
                        abort(409)
                    audit(product_id, "stock", str(product["stock"]), str(stock))
                    db().commit()
                elif int(version) != product["version"]:
                    abort(409)
                return redirect(url_for("product_detail", product_id=product_id))
            except ValueError as exc:
                error = str(exc)
        return render_template("stock_form.html", product=product, error=error), (400 if error else 200)

    @app.post("/products/<int:product_id>/movement")
    @login_required
    def stock_movement(product_id):
        check_csrf()
        try:
            quantity = stock_value(request.form.get("quantity", ""))
            reason = text_value(request.form.get("reason", ""), 200, "Себеп")
            direction = request.form.get("direction")
            if quantity == 0 or direction not in ("in", "out"):
                raise ValueError("Қозғалыс дұрыс емес.")
        except ValueError:
            abort(400)
        delta = quantity if direction == "in" else -quantity
        db().execute("BEGIN IMMEDIATE")
        product = product_by_id(product_id)
        changed = db().execute("UPDATE products SET stock=stock+?,version=version+1 WHERE id=? "
                               "AND stock+? BETWEEN 0 AND ? AND archived_at IS NULL",
                               (delta,product_id,delta,MAX_STOCK))
        if changed.rowcount != 1:
            abort(409)
        audit(product_id,"stock",str(product["stock"]),str(product["stock"]+delta),reason=reason)
        db().commit()
        return redirect(url_for("product_detail",product_id=product_id))

    @app.route("/account/password", methods=["GET", "POST"])
    @login_required
    def change_password():
        error = None
        if request.method == "POST":
            check_csrf()
            password = request.form.get("password", "")
            current = request.form.get("current_password", "")
            stored = db().execute("SELECT password_hash FROM users WHERE id=?", (g.user["id"],)).fetchone()[0]
            try:
                if not verify_password(current if len(current)<=128 else "",stored):
                    raise ValueError("Құпиясөз қате.")
                validate_password(password)
                db().execute("UPDATE users SET password_hash=? WHERE id=?", (hash_password(password),g.user["id"]))
                db().execute("DELETE FROM sessions WHERE user_id=?", (g.user["id"],))
                audit(None,"password",None,"changed",entity_type="user",entity_id=g.user["id"])
                db().commit()
                session.clear()
                return redirect(url_for("login"))
            except ValueError as exc:
                error = str(exc)
        return render_template("password.html",error=error), (400 if error else 200)

    @app.cli.command("reset-password")
    @click.argument("username")
    @click.password_option()
    def reset_password_command(username, password):
        init_db()
        try:
            validate_password(password)
        except ValueError as exc:
            raise click.ClickException(str(exc)) from exc
        user = db().execute("SELECT id FROM users WHERE lower(username)=lower(?) AND lower(username)!='system'", (username,)).fetchone()
        if user is None:
            raise click.ClickException("User not found")
        db().execute("UPDATE users SET password_hash=?,failed_attempts=0,locked_until=0 WHERE id=?", (hash_password(password),user["id"]))
        db().execute("DELETE FROM sessions WHERE user_id=?", (user["id"],))
        audit(None,"password",None,"CLI reset",entity_type="user",entity_id=user["id"])
        db().commit()
        click.echo("Password reset; all sessions revoked")

    @app.post("/admin/users/new")
    @admin_required
    def user_new():
        check_csrf()
        try:
            username = validate_username(request.form.get("username", ""))
            password = request.form.get("password", "")
            validate_password(password)
            # Newly created users start as employees; promotion is a separate audited action.
            user = db().execute("INSERT INTO users(username,password_hash) VALUES(?,?)", (username,hash_password(password)))
            audit(None,"user_create",None,username,entity_type="user",entity_id=user.lastrowid)
            db().commit()
        except ValueError:
            abort(400)
        except sqlite3.IntegrityError:
            abort(409)
        return redirect(url_for("admin_dashboard"))

    @app.post("/admin/users/<int:user_id>/active")
    @admin_required
    def user_active(user_id):
        check_csrf()
        db().execute("BEGIN IMMEDIATE")
        value = request.form.get("active")
        if value not in ("0", "1"):
            abort(400)
        if user_id == g.user["id"]:
            abort(409)
        user = db().execute("SELECT * FROM users WHERE id=? AND lower(username)!='system'", (user_id,)).fetchone()
        if user is None:
            abort(404)
        if (value == "0" and user["role"] == "admin" and user["active"]
                and db().execute("SELECT count(*) FROM users WHERE role='admin' AND active=1").fetchone()[0] <= 1):
            abort(409)
        if user["active"] != int(value):
            db().execute("UPDATE users SET active=? WHERE id=?", (int(value),user_id))
            db().execute("DELETE FROM sessions WHERE user_id=?", (user_id,))
            audit(None,"active",user["active"],int(value),entity_type="user",entity_id=user_id)
            db().commit()
        return redirect(url_for("admin_dashboard"))

    @app.get("/admin")
    @admin_required
    def admin_dashboard():
        users = db().execute(
            "SELECT id, username, role, active FROM users WHERE lower(username) != 'system' ORDER BY username"
        ).fetchall()
        return render_template("admin.html", users=users)

    @app.post("/admin/users/<int:user_id>/role")
    @admin_required
    def change_user_role(user_id):
        check_csrf()
        db().execute("BEGIN IMMEDIATE")
        role = request.form.get("role", "")
        if role not in ("admin", "employee"):
            abort(400, description="Рөл дұрыс таңдалмаған.")
        user = db().execute(
            "SELECT id, username, role FROM users WHERE id = ? AND username != 'system'",
            (user_id,),
        ).fetchone()
        if user is None:
            abort(404, description="Пайдаланушы табылмады.")
        if user["id"] == g.user["id"] and role != "admin":
            abort(409, description="Өз әкімші рөліңізді өзгерте алмайсыз.")
        if (role == "employee" and user["role"] == "admin"
                and db().execute("SELECT count(*) FROM users WHERE role='admin' AND active=1").fetchone()[0] <= 1):
            abort(409)
        if role != user["role"]:
            db().execute("UPDATE users SET role = ? WHERE id = ?", (role, user_id))
            audit(None, "role", user["role"], role, entity_type="user", entity_id=user_id)
            db().commit()
        return redirect(url_for("admin_dashboard"))

    @app.get("/reports/inventory")
    @admin_required
    def inventory_report():
        summary = db().execute("""
            SELECT COUNT(*) AS total_products,
                   COUNT(CASE WHEN low_stock_threshold IS NOT NULL
                                   AND stock < low_stock_threshold THEN 1 END) AS low_stock_count
            FROM products WHERE archived_at IS NULL
        """).fetchone()
        low = db().execute("SELECT name,sku,stock,low_stock_threshold FROM products WHERE archived_at IS NULL "
                           "AND stock<low_stock_threshold ORDER BY stock,name,id").fetchall()
        return render_template("inventory_report.html", summary=summary, low=low)

    @app.get("/reports/sales")
    @admin_required
    def sales_report():
        start = request.args.get("from", "")
        end = request.args.get("to", "")
        if bool(start) != bool(end):
            abort(400, description="Екі күнді де таңдаңыз.")
        if start:
            try:
                if date.fromisoformat(start).isoformat() != start or date.fromisoformat(end).isoformat() != end:
                    raise ValueError
            except ValueError:
                abort(400, description="Күндер YYYY-MM-DD форматында болуы керек.")
            if start > end:
                abort(400, description="Бастапқы күн соңғы күннен кейін болмауы керек.")
            summary = db().execute("""
                SELECT COUNT(*) AS order_count,
                       COALESCE(SUM(CASE WHEN status = 'Орындалды' THEN amount_cents ELSE 0 END), 0)
                           AS total_cents
                FROM orders WHERE ordered_on BETWEEN ? AND ?
            """, (start, end)).fetchone()
        else:
            summary = {"order_count": 0, "total_cents": 0}
        return render_template("sales_report.html", summary=summary, start=start, end=end)

    @app.template_filter("audit_value")
    def audit_value(value, action):
        if action == "price" and value and str(value).isdigit():
            cents = int(value)
            return f"{cents//100}.{cents%100:02d} ₸"
        if value and str(value).startswith('{'):
            try:
                snapshot = json.loads(value)
            except (TypeError, ValueError):
                snapshot = None
            if isinstance(snapshot, dict):
                labels = {'name': 'Атауы', 'sku': 'SKU', 'category': 'Санат', 'stock': 'Қалдық', 'price_cents': 'Бағасы'}
                parts = []
                for key, item in snapshot.items():
                    if key == 'price_cents' and isinstance(item, int):
                        item = f'{item//100}.{item%100:02d} ₸'
                    parts.append(f'{labels.get(key,key)}: {item}')
                return '; '.join(parts)
        return value if value is not None else "—"

    @app.get("/admin/audit")
    @admin_required
    def audit_report():
        page = page_number()
        total = db().execute("SELECT COUNT(*) FROM audit_log").fetchone()[0]
        rows = db().execute("""
            SELECT audit_log.action, audit_log.old_value, audit_log.new_value,
                   audit_log.occurred_at, audit_log.entity_type, audit_log.entity_id, products.name, products.sku, users.username
            FROM audit_log LEFT JOIN products ON products.id = audit_log.product_id
                           LEFT JOIN users ON users.id = audit_log.actor_id
            ORDER BY audit_log.occurred_at DESC, audit_log.id DESC
            LIMIT 50 OFFSET ?
        """, ((page - 1) * 50,)).fetchall()
        return render_template("audit_report.html", entries=rows, page=page, has_next=page * 50 < total,
                               actions={"create":"Тауар қосу", "edit":"Тауарды өзгерту", "price":"Баға", "stock":"Қалдық",
                                        "role":"Рөл", "order_status":"Тапсырыс статусы", "login":"Кіру", "login_failed":"Кіру қатесі",
                                        "logout":"Шығу", "archive":"Архив", "restore":"Қайтару", "threshold":"Шек",
                                        "password":"Құпиясөз", "user_create":"Пайдаланушы қосу", "active":"Белсенділік", "order_create":"Тапсырыс қосу"})

    return app


if __name__ == "__main__":
    create_app().run()
