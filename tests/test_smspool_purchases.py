"""SMSPool wallet purchase tests. Provider calls are mocked; no real orders."""

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import ANY, patch

import smspool
from app import customer_price_kobo, create_app, smspool_customer_price_kobo


class SMSPoolPurchaseFlowTests(unittest.TestCase):
    PRICE_KOBO = 3900  # $0.02 * ₦1,500/USD * 1.30 markup

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.environment = patch.dict(os.environ, {
            "SMSPOOL_API_KEY": "test-key",
            "SMSPOOL_USD_TO_NGN_RATE": "1500",
            "SMSPOOL_MARKUP_PERCENT": "30",
        })
        self.environment.start()
        self.addCleanup(self.environment.stop)

        self.db_path = str(Path(self.tmp.name) / "smspool.db")
        self.app = create_app({
            "TESTING": True,
            "SECRET_KEY": "smspool-test-secret",
            "DATABASE": self.db_path,
        })
        self.client = self.app.test_client()
        self.client.get("/register")
        with self.client.session_transaction() as session:
            csrf = session["csrf"]
        response = self.client.post("/register", data={
            "email": "smspool-test@example.com",
            "password": "TestPassword123!",
            "csrf_token": csrf,
        })
        self.assertEqual(response.status_code, 302)

        self.client.get("/login")
        with self.client.session_transaction() as session:
            csrf = session["csrf"]
        response = self.client.post("/login", data={
            "email": "smspool-test@example.com",
            "password": "TestPassword123!",
            "csrf_token": csrf,
        })
        self.assertEqual(response.status_code, 302)
        self.client.get("/wallet")
        with self.client.session_transaction() as session:
            self.csrf = session["csrf"]

        with sqlite3.connect(self.db_path) as connection:
            self.user_id = connection.execute(
                "SELECT id FROM users WHERE email=?",
                ("smspool-test@example.com",),
            ).fetchone()[0]

    def fund_wallet(self, amount=10000):
        with sqlite3.connect(self.db_path) as connection:
            connection.execute(
                """INSERT INTO ledger
                   (user_id,amount_cents,kind,note,created_at)
                   VALUES(?,?,?,?,?)""",
                (self.user_id, amount, "test_funding", "test-only", "2026-01-01"),
            )

    def submit(self):
        return self.client.post("/smspool/catalogue/buy", data={
            "csrf_token": self.csrf,
            "country": "1",
            "service_id": "12",
            "pool_id": "3",
            "expected_charge_kobo": str(self.PRICE_KOBO),
            "purchase_token": "smspool-purchase-token",
        })

    def pricing_patch(self):
        return patch("smspool.get_pricing", return_value=[{
            "country": 1,
            "country_name": "United States",
            "service": 12,
            "service_name": "WhatsApp",
            "pool": 3,
            "price": "0.02",
        }])

    def add_order(self, status="Pending"):
        self.fund_wallet()
        with sqlite3.connect(self.db_path) as connection:
            connection.execute(
                """INSERT INTO ledger
                   (user_id,amount_cents,kind,note,created_at)
                   VALUES(?,?,?,?,?)""",
                (self.user_id, -self.PRICE_KOBO, "number_purchase", "SMSPool test", "2026-01-02"),
            )
            cursor = connection.execute(
                """INSERT INTO smspool_orders
                   (user_id,provider_order_id,phone,country,service_id,service_name,
                    pool_id,status,sms_json,customer_charge_kobo,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,'[]',?,?,?)""",
                (
                    self.user_id, "sms-test-123", "+15551234567", "United States",
                    "12", "WhatsApp", "3", status, self.PRICE_KOBO,
                    "2026-01-02", "2026-01-02",
                ),
            )
            connection.execute(
                """INSERT INTO smspool_purchase_attempts
                   (user_id,token,country,service_id,pool_id,charge_kobo,status,
                    provider_order_id,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,'succeeded',?,?,?)""",
                (
                    self.user_id, "attempt-for-order", "1", "12", "3", self.PRICE_KOBO,
                    "sms-test-123", "2026-01-02", "2026-01-02",
                ),
            )
            return cursor.lastrowid

    def balance_now(self):
        with sqlite3.connect(self.db_path) as connection:
            return connection.execute(
                "SELECT SUM(amount_cents) FROM ledger WHERE user_id=?",
                (self.user_id,),
            ).fetchone()[0]

    def test_success_records_real_provider_order_and_wallet_debit(self):
        self.fund_wallet()
        with self.pricing_patch(), patch(
            "smspool.buy_sms",
            return_value={
                "success": 1,
                "orders": [{
                    "order_id": "sms-test-123",
                    "phonenumber": "5551234567",
                    "cc": "1",
                    "status": "Pending",
                }],
            },
        ) as buy:
            response = self.submit()

        self.assertEqual(response.status_code, 302)
        buy.assert_called_once_with(
            "1", "12", "3", ANY, "smspool-purchase-token"
        )
        with sqlite3.connect(self.db_path) as connection:
            balance = connection.execute(
                "SELECT SUM(amount_cents) FROM ledger WHERE user_id=?",
                (self.user_id,),
            ).fetchone()[0]
            order = connection.execute(
                """SELECT provider_order_id,phone,country,customer_charge_kobo
                   FROM smspool_orders WHERE user_id=?""",
                (self.user_id,),
            ).fetchone()
        self.assertEqual(balance, 10000 - self.PRICE_KOBO)
        self.assertEqual(
            order,
            ("sms-test-123", "+15551234567", "United States", self.PRICE_KOBO),
        )

    def test_thirty_percent_markup_is_displayed_and_charged_exactly(self):
        self.fund_wallet(100000)
        pricing = [{
            "country": 1,
            "country_name": "Nigeria",
            "service": 12,
            "service_name": "WhatsApp",
            "pool": 3,
            "price": "0.182",
        }]
        with patch("smspool.get_countries", return_value=[
            {"ID": 1, "name": "Nigeria"},
        ]), patch("smspool.get_pricing", return_value=pricing), patch(
            "smspool.buy_sms",
            return_value={
                "success": 1,
                "orders": [{
                    "order_id": "sms-markup-123",
                    "phonenumber": "5551234567",
                    "cc": "234",
                    "status": "Pending",
                }],
            },
        ) as buy:
            catalogue = self.client.get("/smspool/catalogue?country=1")
            purchase = self.client.post("/smspool/catalogue/buy", data={
                "csrf_token": self.csrf,
                "country": "1",
                "service_id": "12",
                "pool_id": "3",
                "expected_charge_kobo": "35490",
                "purchase_token": "smspool-markup-token",
            })

        page = catalogue.get_data(as_text=True)
        self.assertIn("₦354.90", page)
        self.assertIn('name="expected_charge_kobo" value="35490"', page)
        self.assertEqual(purchase.status_code, 302)
        buy.assert_called_once_with(
            "1", "12", "3", ANY, "smspool-markup-token"
        )
        with sqlite3.connect(self.db_path) as connection:
            balance = connection.execute(
                "SELECT SUM(amount_cents) FROM ledger WHERE user_id=?",
                (self.user_id,),
            ).fetchone()[0]
            charge = connection.execute(
                "SELECT customer_charge_kobo FROM smspool_orders WHERE provider_order_id=?",
                ("sms-markup-123",),
            ).fetchone()[0]
        self.assertEqual(charge, 35490)
        self.assertEqual(balance, 100000 - 35490)

    def test_smspool_markup_does_not_change_five_sim_pricing(self):
        with patch.dict(os.environ, {
            "USD_TO_NGN_RATE": "1500",
            "FIVE_SIM_MARKUP_PERCENT": "0",
            "SMSPOOL_MARKUP_PERCENT": "30",
        }):
            self.assertEqual(customer_price_kobo("0.182"), 27300)
            self.assertEqual(smspool_customer_price_kobo("0.182"), 35490)

    def test_insufficient_wallet_never_calls_provider_purchase(self):
        with self.pricing_patch(), patch("smspool.buy_sms") as buy:
            response = self.submit()

        self.assertEqual(response.status_code, 302)
        buy.assert_not_called()
        with sqlite3.connect(self.db_path) as connection:
            attempts = connection.execute(
                "SELECT COUNT(*) FROM smspool_purchase_attempts WHERE user_id=?",
                (self.user_id,),
            ).fetchone()[0]
        self.assertEqual(attempts, 0)

    def test_duplicate_submission_token_never_calls_provider_twice(self):
        self.fund_wallet()
        with self.pricing_patch(), patch(
            "smspool.buy_sms",
            return_value={
                "success": 1,
                "orders": [{"order_id": "sms-test-123", "status": "Pending"}],
            },
        ) as buy:
            first = self.submit()
            second = self.submit()

        self.assertEqual((first.status_code, second.status_code), (302, 302))
        buy.assert_called_once()
        self.assertEqual(self.balance_now(), 10000 - self.PRICE_KOBO)

    def test_forged_client_price_does_not_submit_or_debit(self):
        self.fund_wallet()
        data = {
            "csrf_token": self.csrf,
            "country": "1",
            "service_id": "12",
            "pool_id": "3",
            "expected_charge_kobo": "1",
            "purchase_token": "forged-price-token",
        }
        with self.pricing_patch(), patch("smspool.buy_sms") as buy:
            response = self.client.post("/smspool/catalogue/buy", data=data)

        self.assertEqual(response.status_code, 302)
        buy.assert_not_called()
        self.assertEqual(self.balance_now(), 10000)

    def test_definitive_purchase_failure_refunds_wallet_once(self):
        self.fund_wallet()
        with self.pricing_patch(), patch(
            "smspool.buy_sms",
            side_effect=smspool.SMSPoolError(
                "SMSPool rejected the order.", definitive=True
            ),
        ) as buy:
            self.submit()
            self.submit()

        buy.assert_called_once()
        self.assertEqual(self.balance_now(), 10000)
        with sqlite3.connect(self.db_path) as connection:
            attempt = connection.execute(
                """SELECT status,refund_applied FROM smspool_purchase_attempts
                   WHERE token=?""",
                ("smspool-purchase-token",),
            ).fetchone()
            refunds = connection.execute(
                "SELECT COUNT(*) FROM ledger WHERE user_id=? AND kind='purchase_refund'",
                (self.user_id,),
            ).fetchone()[0]
        self.assertEqual(attempt, ("failed", 1))
        self.assertEqual(refunds, 1)

    def test_purchase_timeout_keeps_reservation_and_blocks_retry(self):
        self.fund_wallet()
        with self.pricing_patch(), patch(
            "smspool.buy_sms", side_effect=smspool.SMSPoolError("connection timed out")
        ) as buy:
            self.submit()
            self.submit()

        buy.assert_called_once()
        self.assertEqual(self.balance_now(), 10000 - self.PRICE_KOBO)
        with sqlite3.connect(self.db_path) as connection:
            status, order_id = connection.execute(
                """SELECT status,provider_order_id FROM smspool_purchase_attempts
                   WHERE token=?""",
                ("smspool-purchase-token",),
            ).fetchone()
        self.assertEqual((status, order_id), ("uncertain", None))

    def test_order_id_survives_local_order_persistence_failure(self):
        self.fund_wallet()
        with sqlite3.connect(self.db_path) as connection:
            connection.execute(
                """CREATE TRIGGER reject_sms_order BEFORE INSERT ON smspool_orders
                   BEGIN SELECT RAISE(FAIL, 'test persistence failure'); END"""
            )

        with self.pricing_patch(), patch(
            "smspool.buy_sms",
            return_value={
                "success": 1,
                "orders": [{"order_id": "sms-test-123", "status": "Pending"}],
            },
        ):
            self.submit()

        with sqlite3.connect(self.db_path) as connection:
            attempt = connection.execute(
                """SELECT status,provider_order_id FROM smspool_purchase_attempts
                   WHERE token=?""",
                ("smspool-purchase-token",),
            ).fetchone()
        self.assertEqual(attempt, ("uncertain", "sms-test-123"))
        self.assertEqual(self.balance_now(), 10000 - self.PRICE_KOBO)

    def test_refresh_saves_sms_and_refunds_provider_refund_once(self):
        order_id = self.add_order()
        with patch("smspool.check_sms", return_value={
            "success": 1, "status": 6, "sms": "", "full_sms": "",
        }):
            self.client.post(
                f"/smspool/orders/{order_id}/refresh",
                data={"csrf_token": self.csrf},
            )
            self.client.post(
                f"/smspool/orders/{order_id}/refresh",
                data={"csrf_token": self.csrf},
            )

        self.assertEqual(self.balance_now(), 10000)
        with sqlite3.connect(self.db_path) as connection:
            order = connection.execute(
                "SELECT status,refund_applied FROM smspool_orders WHERE id=?",
                (order_id,),
            ).fetchone()
            refunds = connection.execute(
                "SELECT COUNT(*) FROM ledger WHERE user_id=? AND kind='purchase_refund'",
                (self.user_id,),
            ).fetchone()[0]
        self.assertEqual(order, ("Refunded", 1))
        self.assertEqual(refunds, 1)

    def test_refresh_retrieves_sms_and_does_not_regress_received_status(self):
        order_id = self.add_order()
        with patch("smspool.check_sms", return_value={
            "success": 1, "status": 3, "sms": "12345",
        }):
            self.client.post(
                f"/smspool/orders/{order_id}/refresh",
                data={"csrf_token": self.csrf},
            )
        with patch("smspool.check_sms", return_value={
            "success": 1, "status": 1, "sms": "",
        }):
            self.client.post(
                f"/smspool/orders/{order_id}/refresh",
                data={"csrf_token": self.csrf},
            )

        with sqlite3.connect(self.db_path) as connection:
            order = connection.execute(
                "SELECT status,sms_json FROM smspool_orders WHERE id=?",
                (order_id,),
            ).fetchone()
        self.assertEqual(order[0], "Received")
        self.assertIn("12345", order[1])

    def test_refresh_does_not_overwrite_cancelled_status(self):
        order_id = self.add_order(status="Cancelled")
        with patch("smspool.check_sms", return_value={
            "success": 1, "status": 1, "sms": "",
        }):
            self.client.post(
                f"/smspool/orders/{order_id}/refresh",
                data={"csrf_token": self.csrf},
            )

        with sqlite3.connect(self.db_path) as connection:
            status = connection.execute(
                "SELECT status FROM smspool_orders WHERE id=?",
                (order_id,),
            ).fetchone()[0]
        self.assertEqual(status, "Cancelled")

    def test_confirmed_cancellation_refunds_once(self):
        order_id = self.add_order()
        with patch("smspool.cancel_sms", return_value={"success": 1}) as cancel:
            self.client.post(
                f"/smspool/orders/{order_id}/cancel",
                data={"csrf_token": self.csrf},
            )
            self.client.post(
                f"/smspool/orders/{order_id}/cancel",
                data={"csrf_token": self.csrf},
            )

        cancel.assert_called_once_with("sms-test-123")
        self.assertEqual(self.balance_now(), 10000)
        with sqlite3.connect(self.db_path) as connection:
            order = connection.execute(
                "SELECT status,refund_applied FROM smspool_orders WHERE id=?",
                (order_id,),
            ).fetchone()
            refunds = connection.execute(
                "SELECT COUNT(*) FROM ledger WHERE user_id=? AND kind='purchase_refund'",
                (self.user_id,),
            ).fetchone()[0]
        self.assertEqual(order, ("Cancelled", 1))
        self.assertEqual(refunds, 1)

    def test_unconfirmed_cancellation_does_not_refund(self):
        order_id = self.add_order()
        with patch("smspool.cancel_sms", return_value={"success": 0}):
            self.client.post(
                f"/smspool/orders/{order_id}/cancel",
                data={"csrf_token": self.csrf},
            )

        self.assertEqual(self.balance_now(), 10000 - self.PRICE_KOBO)
        with sqlite3.connect(self.db_path) as connection:
            order = connection.execute(
                "SELECT status,refund_applied FROM smspool_orders WHERE id=?",
                (order_id,),
            ).fetchone()
        self.assertEqual(order, ("Pending", 0))

    def test_wallet_price_conversion_rejects_integer_overflow(self):
        with self.assertRaises(ValueError):
            smspool_customer_price_kobo("100000000000000")

    def test_wallet_price_conversion_rejects_zero_kobo_rounding(self):
        with self.assertRaises(ValueError):
            smspool_customer_price_kobo("0.00000001")

    def test_provider_page_exposes_presence_only_for_credentials(self):
        secret = "sms-pool-super-secret-test-key"
        with patch.dict(os.environ, {"SMSPOOL_API_KEY": secret}):
            response = self.client.get("/provider")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Configured", response.data)
        self.assertNotIn(secret.encode(), response.data)


if __name__ == "__main__":
    unittest.main()
