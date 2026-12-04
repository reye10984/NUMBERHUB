"""SMSPool client tests. All HTTP calls are mocked; no real orders are placed."""

import json
import os
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs

import smspool


class SMSPoolClientTests(unittest.TestCase):
    class Response:
        status = 200

        def __init__(self, value):
            self.value = value

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def read(self):
            return json.dumps(self.value).encode("utf-8")

    @patch("smspool.urllib.request.urlopen")
    def test_purchase_uses_bearer_auth_idempotency_and_one_number(self, urlopen):
        urlopen.return_value = self.Response({
            "success": 1,
            "orders": [{"order_id": "test-order"}],
        })

        with patch.dict(os.environ, {"SMSPOOL_API_KEY": "test-key"}):
            result = smspool.buy_sms(
                "1", "12", "3", "0.20", "purchase-attempt-token"
            )

        request = urlopen.call_args.args[0]
        body = parse_qs(request.data.decode("utf-8"))
        self.assertEqual(result["success"], 1)
        self.assertEqual(request.full_url, "https://api.smspool.net/purchase/sms")
        self.assertEqual(request.get_header("Authorization"), "Bearer test-key")
        self.assertEqual(
            request.get_header("Idempotency-key"), "purchase-attempt-token"
        )
        self.assertEqual(body["quantity"], ["1"])
        self.assertEqual(body["response"], ["v2"])
        self.assertEqual(body["max_price"], ["0.20"])

    @patch("smspool.urllib.request.urlopen")
    def test_sms_check_uses_order_id_as_form_data(self, urlopen):
        urlopen.return_value = self.Response({"status": 3, "sms": "12345"})

        with patch.dict(os.environ, {"SMSPOOL_API_KEY": "test-key"}):
            result = smspool.check_sms("order-123")

        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, "https://api.smspool.net/sms/check")
        self.assertEqual(parse_qs(request.data.decode("utf-8")), {"orderid": ["order-123"]})
        self.assertEqual(result["status"], 3)

    @patch("smspool.urllib.request.urlopen")
    def test_cancel_uses_authenticated_form_request(self, urlopen):
        urlopen.return_value = self.Response({"success": 1})

        with patch.dict(os.environ, {"SMSPOOL_API_KEY": "test-key"}):
            result = smspool.cancel_sms("order-123")

        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, "https://api.smspool.net/sms/cancel")
        self.assertEqual(request.get_header("Authorization"), "Bearer test-key")
        self.assertEqual(parse_qs(request.data.decode("utf-8")), {"orderid": ["order-123"]})
        self.assertEqual(result["success"], 1)

    @patch("smspool.urllib.request.urlopen")
    def test_cancel_rejects_invalid_order_ids_before_network_call(self, urlopen):
        with self.assertRaises(smspool.SMSPoolError):
            smspool.cancel_sms("order/123")

        urlopen.assert_not_called()

    @patch("smspool.urllib.request.urlopen")
    def test_definitive_rejection_classification(self, urlopen):
        urlopen.side_effect = HTTPError(
            "https://api.smspool.net/purchase/sms", 422, "Unprocessable", {}, None
        )

        with patch.dict(os.environ, {"SMSPOOL_API_KEY": "test-key"}):
            with self.assertRaises(smspool.SMSPoolError) as raised:
                smspool.buy_sms("1", "12", "3", "0.20", "purchase-attempt-token")

        self.assertTrue(raised.exception.definitive)

    @patch("smspool.urllib.request.urlopen")
    def test_http_error_does_not_echo_api_key(self, urlopen):
        secret = "sms-pool-super-secret-test-key"
        urlopen.side_effect = HTTPError(
            "https://api.smspool.net/sms/check", 401, "Unauthorized", {}, None
        )

        with patch.dict(os.environ, {"SMSPOOL_API_KEY": secret}):
            with self.assertRaises(smspool.SMSPoolError) as raised:
                smspool.check_sms("order-123")

        self.assertNotIn(secret, str(raised.exception))


if __name__ == "__main__":
    unittest.main()
