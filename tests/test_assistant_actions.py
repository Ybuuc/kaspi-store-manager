import secrets
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

import test_photo_sync as fixture
from kaspibot.models import db, Product, IncomingItem, StockMovement, AssistantDraft


class ActionTests(unittest.TestCase):
    setUpFixture = fixture.PhotoSyncTests.setUp
    tearDown = fixture.PhotoSyncTests.tearDown
    evidence = fixture.PhotoSyncTests.evidence

    def setUp(self):
        self.setUpFixture()
        self.client = self.app.test_client()
        with self.app.app_context():
            self.uid = db.session.execute(
                db.text("SELECT id FROM users WHERE username='admin'")
            ).scalar()
            p = db.session.get(Product, self.ids["M-1"])
            p.stock_qty, p.purchase_price, p.inventory_source = 4, 100, "manual"
            p.reserved_qty, p.onway_qty, p.low_stock_threshold = 1, 1, 10
            db.session.add_all(
                [
                    IncomingItem(product_id=p.id, qty=2, purchase_price=100),
                    IncomingItem(product_id=p.id, qty=3, purchase_price=200),
                ]
            )
            db.session.commit()
        self.csrf = secrets.token_urlsafe(24)
        with self.client.session_transaction() as s:
            s["user_id"], s["csrf_token"] = self.uid, self.csrf
        self.headers = {"X-CSRF-Token": self.csrf}

    def prepare(self, kind, params):
        response = self.client.post(
            "/api/assistant/prepare",
            json=dict(kind=kind, params=params),
            headers=self.headers,
        )
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        return response.json["draft"]

    def confirm(self, draft, **kwargs):
        return self.client.post(
            "/api/assistant/drafts/" + draft["id"] + "/confirm",
            json={"confirm": True},
            headers=self.headers,
            **kwargs,
        )

    def test_purchase_uses_confirmed_physical_stock_and_creates_only_a_draft(self):
        with self.app.app_context():
            p = db.session.get(Product, self.ids["XL-1"])
            p.stock_qty, p.low_stock_threshold = 999, 1000
            db.session.commit()
        d = self.prepare("purchase", {})
        self.assertEqual(
            [(x["sku"], x["qty"]) for x in d["payload"]["items"]], [("M-1", 3)]
        )
        self.assertEqual(d["payload"]["unconfirmed"], 3)
        self.assertEqual(self.confirm(d).status_code, 200)
        with self.app.app_context():
            self.assertEqual(db.session.get(Product, self.ids["M-1"]).stock_qty, 4)
            self.assertEqual(IncomingItem.query.count(), 2)
            self.assertEqual(StockMovement.query.count(), 0)

    def test_threshold_requires_preview_confirmation_and_preserves_exact_sku(self):
        with self.app.app_context():
            db.session.add(Product(name="Leading zero", sku="000058", stock_qty=0))
            db.session.commit()
        d = self.prepare("threshold", dict(sku="000058", value=7))
        with self.app.app_context():
            self.assertIsNone(
                Product.query.filter_by(sku="000058").one().low_stock_threshold
            )
        self.assertEqual(d["payload"]["sku"], "000058")
        r = self.confirm(d)
        self.assertEqual(r.status_code, 200)
        with self.app.app_context():
            p = Product.query.filter_by(sku="000058").one()
            self.assertEqual(p.low_stock_threshold, 7)
            audit = db.session.execute(
                db.text(
                    "SELECT actor_id FROM audit_log WHERE action='assistant_action'"
                )
            ).all()
            self.assertEqual(audit, [(self.uid,)])

    def test_receipt_consumes_fifo_once_and_does_not_change_purchase_price(self):
        d = self.prepare("receipt", dict(sku="M-1", qty=3))
        self.assertEqual(d["payload"]["total_cost"], 400)
        self.assertEqual(self.confirm(d).status_code, 200)
        self.assertEqual(self.confirm(d).status_code, 200)
        with self.app.app_context():
            p = db.session.get(Product, self.ids["M-1"])
            self.assertEqual(
                (p.stock_qty, p.purchase_price, p.reserved_qty, p.onway_qty),
                (7, 100, 1, 1),
            )
            self.assertEqual(
                [
                    (x.qty, x.is_active)
                    for x in IncomingItem.query.order_by(IncomingItem.id)
                ],
                [(0, False), (2, True)],
            )
            self.assertEqual(StockMovement.query.count(), 1)

    def test_stale_receipt_and_stale_threshold_are_rejected(self):
        d = self.prepare("receipt", dict(sku="M-1", qty=3))
        with self.app.app_context():
            IncomingItem.query.first().qty = 1
            db.session.commit()
        self.assertEqual(self.confirm(d).status_code, 409)
        d = self.prepare("threshold", dict(sku="M-1", value=20))
        with self.app.app_context():
            db.session.get(Product, self.ids["M-1"]).low_stock_threshold = 11
            db.session.commit()
        self.assertEqual(self.confirm(d).status_code, 409)
        with self.app.app_context():
            self.assertEqual(StockMovement.query.count(), 0)

    def test_csrf_role_and_draft_owner_are_enforced(self):
        self.assertEqual(
            self.client.post(
                "/api/assistant/prepare", json=dict(kind="purchase", params={})
            ).status_code,
            400,
        )
        d = self.prepare("threshold", dict(sku="M-1", value=5))
        for username, role in [("other", "admin"), ("worker", "employee")]:
            r = self.app.test_cli_runner().invoke(
                args=[
                    "create-user",
                    "--role",
                    role,
                    "--password",
                    "fixture-pass",
                    username,
                ]
            )
            self.assertEqual(r.exit_code, 0, r.output)
            with self.app.app_context():
                uid = db.session.execute(
                    db.text("SELECT id FROM users WHERE username=:name"),
                    {"name": username},
                ).scalar()
            with self.client.session_transaction() as s:
                s["user_id"] = uid
            self.assertEqual(
                self.confirm(d).status_code, 404 if role == "admin" else 403
            )

    def test_cancelled_and_expired_actions_cannot_commit(self):
        d = self.prepare("threshold", dict(sku="M-1", value=20))
        self.client.post(
            "/api/assistant/drafts/" + d["id"] + "/cancel",
            json={},
            headers=self.headers,
        )
        self.assertEqual(self.confirm(d).status_code, 409)
        d = self.prepare("threshold", dict(sku="M-1", value=21))
        with self.app.app_context():
            db.session.get(AssistantDraft, d["id"]).expires_at = (
                datetime.utcnow() - timedelta(seconds=1)
            )
            db.session.commit()
        self.assertEqual(self.confirm(d).status_code, 409)

    def test_strict_inputs_and_explicit_boolean_confirmation(self):
        for kind, params in [
            ("sql", {}),
            ([], {}),
            ("threshold", dict(sku="M-1", value=True)),
            ("receipt", dict(sku="M-1", qty=-1)),
            ("threshold", dict(sku="m-1", value=5)),
            ("purchase", dict(sql="DROP TABLE products")),
        ]:
            r = self.client.post(
                "/api/assistant/prepare",
                json=dict(kind=kind, params=params),
                headers=self.headers,
            )
            self.assertIn(r.status_code, (400, 404))
        d = self.prepare("threshold", dict(sku="M-1", value=5))
        r = self.client.post(
            "/api/assistant/drafts/" + d["id"] + "/confirm",
            json={"confirm": 1},
            headers=self.headers,
        )
        self.assertEqual(r.status_code, 400)

    def test_chat_prepares_locally_but_does_not_execute_or_send_to_provider(self):
        with patch(
            "google.genai.Client",
            side_effect=AssertionError("Action must remain local"),
        ):
            r = self.client.post(
                "/api/chat", json={"message": "порог M-1 9"}, headers=self.headers
            )
            self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
            self.assertEqual(r.json["tool_draft"]["status"], "pending")
        with self.app.app_context():
            self.assertEqual(
                db.session.get(Product, self.ids["M-1"]).low_stock_threshold, 10
            )

    def test_photo_queue_preserves_cooldown_and_sync_confirmation_is_idempotent(self):
        d = self.prepare("photos", {})
        with (
            patch(
                "kaspibot.services.photo_sync.load_state",
                return_value={"next_attempt": 10**12},
            ),
            patch("subprocess.Popen") as process,
        ):
            self.assertEqual(self.confirm(d).status_code, 200)
            process.assert_not_called()
        d = self.prepare("sync", {})
        with patch("kaspibot.services.sync_job.launch", return_value=123) as launch:
            self.assertEqual(self.confirm(d).status_code, 200)
            self.assertEqual(self.confirm(d).status_code, 200)
            launch.assert_called_once()

    def test_csv_is_local_and_escapes_spreadsheet_formulas(self):
        from kaspibot.models import SellerCatalogOffer

        with self.app.app_context():
            SellerCatalogOffer.query.filter_by(
                sku="M-1"
            ).one().model = '=HYPERLINK("https://invalid")'
            db.session.commit()
        r = self.client.get("/api/assistant/report.csv")
        self.assertEqual(r.status_code, 200)
        self.assertIn("'=HYPERLINK", r.data.decode("utf-8-sig"))
        self.assertEqual(r.headers["Cache-Control"], "no-store")

    def test_racing_cancel_and_confirm_can_never_both_succeed(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier

        draft = self.prepare("receipt", dict(sku="M-1", qty=3))
        barrier = Barrier(2)

        def action(name):
            client = self.app.test_client()
            with client.session_transaction() as session:
                session["user_id"], session["csrf_token"] = self.uid, self.csrf
            barrier.wait(timeout=5)
            return client.post(
                "/api/assistant/drafts/" + draft["id"] + "/" + name,
                json={"confirm": True} if name == "confirm" else {},
                headers=self.headers,
            ).status_code

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(action, name) for name in ["confirm", "cancel"]]
            codes = [f.result(timeout=15) for f in futures]
        self.assertEqual(sorted(codes), [200, 409])
        with self.app.app_context():
            row = db.session.get(AssistantDraft, draft["id"])
            stock = db.session.get(Product, self.ids["M-1"]).stock_qty
            self.assertEqual(stock, 7 if row.state == "done" else 4)
            self.assertEqual(
                StockMovement.query.count(), 1 if row.state == "done" else 0
            )

    def test_photo_child_uses_the_current_database_not_the_installation_default(self):
        draft = self.prepare("photos", {})
        with (
            patch(
                "kaspibot.services.photo_sync.load_state",
                return_value={"next_attempt": 0},
            ),
            patch("subprocess.Popen") as process,
        ):
            response = self.confirm(draft)
            self.assertEqual(response.status_code, 200)
            process.assert_called_once()
            self.assertEqual(
                process.call_args.kwargs["env"]["KASPIBOT_DATABASE"],
                self.app.config["DATABASE"],
            )
            self.assertEqual(process.call_args.args[0][-2:], ["--limit", "5"])

    def test_confirming_a_physical_count_enables_purchase_planning(self):
        with self.app.app_context():
            p = db.session.get(Product, self.ids["XL-1"])
            p.low_stock_threshold = 7
            db.session.commit()
        response = self.client.post(
            "/management/products/" + str(self.ids["XL-1"]) + "/stock_qty",
            data={"stock_qty": "6", "csrf_token": self.csrf},
        )
        self.assertEqual(response.status_code, 302)
        draft = self.prepare("purchase", {})
        self.assertEqual(
            next(x["qty"] for x in draft["payload"]["items"] if x["sku"] == "XL-1"), 1
        )
        with self.app.app_context():
            p = db.session.get(Product, self.ids["XL-1"])
            self.assertEqual((p.inventory_source, p.stock_qty), ("manual", 6))

    def test_action_history_is_localized_and_belongs_to_the_current_user(self):
        draft = self.prepare("threshold", dict(sku="M-1", value=8))
        self.confirm(draft)
        self.client.set_cookie("ksm_language", "kk")
        events = self.client.get("/api/assistant/history").json["events"]
        self.assertEqual(len(events), 2)
        self.assertEqual(events[0]["kind"], "Шекті өзгерту")
        self.assertEqual(events[0]["event"], "Орындалды")
