"""SMSPool API client for catalogue, pricing, purchases, and SMS status."""

import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from decimal import Decimal, InvalidOperation


API_BASE = "https://api.smspool.net"


class SMSPoolError(Exception):
    """Provider error with a flag for definitive HTTP rejections."""

    def __init__(self, message, definitive=False):
        super().__init__(message)
        self.definitive = definitive


def api_request(path, *, params=None, authenticated=False, idempotency_key=None):
    """Make a bounded-time SMSPool API request."""
    if not path.startswith("/") or ".." in path.split("/"):
        raise SMSPoolError("Invalid API path.")

    headers = {
        "Accept": "application/json",
        "User-Agent": "NumberHub/1.0",
    }
    if authenticated:
        api_key = os.environ.get("SMSPOOL_API_KEY", "").strip()
        if not api_key:
            raise SMSPoolError("The SMSPool API key is not configured.")
        headers["Authorization"] = f"Bearer {api_key}"
    if idempotency_key:
        if not re.fullmatch(r"[!-~]{1,128}", idempotency_key):
            raise SMSPoolError("Invalid purchase idempotency key.")
        headers["Idempotency-Key"] = idempotency_key

    data = None
    if params is not None:
        data = urllib.parse.urlencode(params).encode("utf-8")
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    req = urllib.request.Request(
        API_BASE + path,
        data=data,
        headers=headers,
        method="POST" if data is not None else "GET",
    )

    try:
        with urllib.request.urlopen(req, timeout=12) as response:
            if response.status != 200:
                raise SMSPoolError(
                    f"SMSPool returned HTTP status {response.status}."
                )
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403) and authenticated:
            raise SMSPoolError(
                "SMSPool authentication failed. Check SMSPOOL_API_KEY in Render.",
                definitive=True,
            ) from None
        if exc.code == 429:
            raise SMSPoolError(
                "SMSPool rate limit reached. Try again later."
            ) from None
        raise SMSPoolError(
            f"SMSPool returned HTTP status {exc.code}.",
            definitive=(400 <= exc.code < 500 and exc.code != 409),
        ) from None
    except (urllib.error.URLError, TimeoutError, OSError):
        raise SMSPoolError(
            "Could not connect to SMSPool. Please try again later."
        ) from None
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise SMSPoolError(
            "SMSPool returned an unreadable response."
        ) from None


def configured():
    """Return whether an API key exists without exposing it."""
    return bool(os.environ.get("SMSPOOL_API_KEY", "").strip())


def get_countries():
    """Retrieve the public SMSPool country catalogue."""
    return api_request("/country/retrieve_all")


def get_pricing(country, service=None, pool=None):
    """Retrieve current pricing, optionally for a specific service and pool."""
    params = {"country": str(country)}
    if service is not None:
        params["service"] = str(service)
    if pool not in (None, "", "0", 0):
        params["pool"] = str(pool)
    return api_request("/request/pricing", params=params)


def buy_sms(country, service, pool, max_price, idempotency_key):
    """Purchase one SMS number. Calling this function spends SMSPool balance."""
    try:
        price = Decimal(str(max_price))
    except (InvalidOperation, ValueError, TypeError):
        raise SMSPoolError("Invalid SMSPool price.") from None

    if not str(country).isdigit() or not str(service).isdigit():
        raise SMSPoolError("Country and service IDs must be numeric.")
    if pool not in (None, "", "0", 0) and not str(pool).isdigit():
        raise SMSPoolError("Pool ID must be numeric.")
    if not price.is_finite() or price <= 0:
        raise SMSPoolError("Invalid SMSPool price.")

    params = {
        "country": str(country),
        "service": str(service),
        "max_price": format(price, "f"),
        "pricing_option": "0",
        "quantity": "1",
        "activation_type": "SMS",
        "response": "v2",
    }
    if pool not in (None, "", "0", 0):
        params["pool"] = str(pool)
    return api_request(
        "/purchase/sms",
        params=params,
        authenticated=True,
        idempotency_key=idempotency_key,
    )


def check_sms(order_id):
    """Retrieve the current status and SMS for one SMSPool order."""
    if not isinstance(order_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", order_id):
        raise SMSPoolError("Invalid SMSPool order ID.")
    return api_request(
        "/sms/check",
        params={"orderid": order_id},
        authenticated=True,
    )


def cancel_sms(order_id):
    """Request cancellation of one SMSPool order."""
    if not isinstance(order_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", order_id):
        raise SMSPoolError("Invalid SMSPool order ID.")
    return api_request(
        "/sms/cancel",
        params={"orderid": order_id},
        authenticated=True,
    )
