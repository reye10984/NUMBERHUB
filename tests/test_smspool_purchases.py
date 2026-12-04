"""SMSPool wallet purchase tests. Provider calls are mocked; no real orders."""

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import ANY, patch

from app import create_app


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


if __name__ == "__main__":
    unittest.main()
