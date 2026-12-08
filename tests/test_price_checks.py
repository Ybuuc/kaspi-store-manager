import asyncio
import json
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import test_photo_sync as fixture
from kaspibot.models import (
    db,
    Product,
    ParserJob,
    ParserObservation,
    KaspiSyncRun,
    KaspiOrderSync,
)
from kaspibot.services.price_check import (
    collect_targets,
    merchant_from_link,
    PriceSourceError,
)
from kaspibot.services.price_targets import catalog_targets
from kaspibot.services.parser_integration import apply_observation


class PriceTests(unittest.TestCase):
    setUp = fixture.PhotoSyncTests.setUp
    tearDown = fixture.PhotoSyncTests.tearDown
    evidence = fixture.PhotoSyncTests.evidence

    def config(self):
        return dict(
            merchant_id="30262080",
            seller="Chronex",
            city="511010000",
            headless=True,
            settings={},
            targets=[
                dict(
                    product_id=self.ids["M-1"],
                    sku="M-1",
                    kaspi_id="1001",
                    name="Name",
                    url="https://kaspi.kz/shop/p/-1001/",
                )
            ],
        )

    def collect(self, offers, config=None):
        runtime = MagicMock()
        browser = AsyncMock()
        context = AsyncMock()
        runtime.chromium.launch = AsyncMock(return_value=browser)
        browser.new_context.return_value = context
        factory = MagicMock()
        factory.__aenter__ = AsyncMock(return_value=runtime)
        factory.__aexit__ = AsyncMock(return_value=False)
        rows = []
        with (
            patch("playwright.async_api.async_playwright", return_value=factory),
            patch(
                "kaspibot.services.price_check.sellers",
                new=AsyncMock(return_value=offers),
            ),
            patch("kaspibot.services.price_check.asyncio.sleep", new=AsyncMock()),
        ):
            asyncio.run(
                collect_targets(config or self.config(), rows.append, lambda x: None)
            )
        return rows

    def test_merchant_id_wins_over_renamed_shop_and_excludes_own_offer(self):
        rows = self.collect(
            [
                dict(
                    seller_name="Aydime",
                    merchant_id="30262080",
                    merchant_sku="M-1",
                    price=5000,
                ),
                dict(
                    seller_name="Aydime",
                    merchant_id="12345",
                    merchant_sku="OTHER",
                    price=4500,
                ),
            ]
        )
        self.assertEqual(rows[0]["our_price"], 5000)
        self.assertEqual(rows[0]["pricing"]["competitor_price"], 4500)
        self.assertEqual(rows[0]["pricing"]["new_price"], 4498)
        rows = self.collect(
            [
                dict(
                    seller_name="Aydime",
                    merchant_id="30262080",
                    merchant_sku="M-1",
                    price=5000,
                )
            ]
        )
        self.assertEqual(rows[0]["pricing"]["reason"], "no_competitors")

    def test_same_name_does_not_authorize_another_merchant_or_wrong_variant(self):
        for row in [
            dict(
                seller_name="Chronex", merchant_id="55555", merchant_sku="M-1", price=1
            ),
            dict(
                seller_name="Aydime",
                merchant_id="30262080",
                merchant_sku="XL-1",
                price=5000,
            ),
        ]:
            item = self.collect([row])[0]
            self.assertIsNone(item["our_price"])
            self.assertIn(item["error_code"], ("our_offer_missing", "our_sku_mismatch"))
            self.assertEqual(len(item["competitors"]), 1)

    def test_link_identity_requires_official_host_and_preserves_leading_zero_sku(self):
        self.assertEqual(
            merchant_from_link(
                "https://kaspi.kz/shop/m/30262080/products?merchantSku=00123"
            ),
            ("30262080", "00123"),
        )
        for url in [
            "https://kaspi.kz.evil.invalid/shop/m/30262080/products",
            "https://outside.invalid/shop/m/30262080/products",
        ]:
            self.assertEqual(merchant_from_link(url), (None, None))

    def test_catalog_targets_include_existing_photos_but_never_infer_id_from_name(self):
        with self.app.app_context():
            rows, missing = catalog_targets("fixture")
            self.assertEqual({r["sku"] for r in rows}, {"M-1", "XL-1", "S-1"})
            self.assertEqual(missing, 1)
            with self.assertRaises(ValueError):
                catalog_targets("other-shop")

    def test_observations_do_not_change_prices_stock_or_create_name_matches(self):
        with self.app.app_context():
            job = ParserJob(
                status="running",
                active_slot="kaspi",
                config_json=json.dumps(dict(record_only=True)),
            )
            db.session.add(job)
            db.session.commit()
            p = db.session.get(Product, self.ids["M-1"])
            before = (
                p.current_price,
                p.stock_qty,
                p.purchase_price,
                p.kaspi_product_id,
                p.sku,
                p.image_url,
            )
            apply_observation(
                job.id,
                dict(
                    product_id=p.id,
                    sku=p.sku,
                    kaspi_id="1001",
                    name=p.name,
                    our_price=5000,
                    error=None,
                ),
            )
            apply_observation(
                job.id, dict(kaspi_id="55555", name=p.name, our_price=7000, error=None)
            )
            self.assertEqual(
                (
                    p.current_price,
                    p.stock_qty,
                    p.purchase_price,
                    p.kaspi_product_id,
                    p.sku,
                    p.image_url,
                ),
                before,
            )
            self.assertEqual(Product.query.count(), 4)
            self.assertEqual(ParserObservation.query.count(), 2)
            self.assertIsNone(
                ParserObservation.query.order_by(ParserObservation.id.desc())
                .first()
                .product_id
            )

    def test_statuses_render_in_selected_language_without_rewriting_api_codes(self):
        client = self.app.test_client()
        with self.app.app_context():
            uid = db.session.execute(
                db.text("SELECT id FROM users WHERE username='admin'")
            ).scalar()
            db.session.add(
                KaspiOrderSync(
                    external_key="status-test",
                    order_code="TEST-ORDER",
                    status_text="COMPLETED",
                    state="ARCHIVE",
                    qty=1,
                    sale_sum=1234,
                    raw_json=json.dumps(
                        {
                            "source": "kaspi_api",
                            "order": {"attributes": {"status": "COMPLETED"}},
                        }
                    ),
                )
            )
            db.session.add(KaspiSyncRun(status="running"))
            db.session.commit()
        with client.session_transaction() as s:
            s["user_id"] = uid
        for lang, label, run_label in [
            ("ru", "Завершён", "Выполняется"),
            ("kk", "Аяқталды", "Орындалуда"),
        ]:
            client.set_cookie("ksm_language", lang)
            response = client.get("/report")
            self.assertEqual(response.status_code, 200)
            html = response.get_data(as_text=True)
            self.assertIn(">" + label + "</td>", html)
            self.assertIn(run_label, html)
            self.assertNotIn(">COMPLETED</td>", html)
        with self.app.app_context():
            self.assertEqual(
                KaspiOrderSync.query.filter_by(external_key="status-test")
                .one()
                .status_text,
                "COMPLETED",
            )

    def test_access_limit_stops_instead_of_continuing_to_the_next_product(self):
        runtime = MagicMock()
        browser, context = AsyncMock(), AsyncMock()
        runtime.chromium.launch = AsyncMock(return_value=browser)
        browser.new_context.return_value = context
        factory = MagicMock()
        factory.__aenter__ = AsyncMock(return_value=runtime)
        factory.__aexit__ = AsyncMock(return_value=False)
        config = self.config()
        config["targets"] *= 2
        rows = []
        with (
            patch("playwright.async_api.async_playwright", return_value=factory),
            patch(
                "kaspibot.services.price_check.sellers",
                new=AsyncMock(side_effect=PriceSourceError("rate_limited")),
            ) as sellers,
        ):
            with self.assertRaises(PriceSourceError):
                asyncio.run(collect_targets(config, rows.append, lambda x: None))
            self.assertEqual(sellers.call_count, 1)
            self.assertEqual(len(rows), 1)


    def test_price_cooldown_is_durable_and_never_shortened(self):
        from kaspibot.services.price_check import save_pause, check_pause, pause_state
        with self.app.app_context():
            save_pause(PriceSourceError('rate_limited', '7200'))
            deadline = pause_state()['next_attempt']
            save_pause(PriceSourceError('rate_limited', '1'))
            self.assertEqual(pause_state()['next_attempt'], deadline)
            with self.assertRaises(PriceSourceError):
                check_pause()


    def test_required_official_scripts_are_allowed_while_unneeded_images_are_blocked(self):
        from kaspibot.services.price_check import resource_allowed
        self.assertTrue(resource_allowed('https://ks-static.cdn-kaspi.kz/storefront/app.js', 'script'))
        self.assertTrue(resource_allowed('https://kaspi.kz/yml/offer-view/offers/1001', 'fetch'))
        self.assertFalse(resource_allowed('http://kaspi.kz/app.js', 'script'))
        self.assertFalse(resource_allowed('https://ks-static.cdn-kaspi.kz.evil.invalid/app.js', 'script'))
        self.assertFalse(resource_allowed('https://resources.cdn-kaspi.kz/image.jpg', 'image'))
