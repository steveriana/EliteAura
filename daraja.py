"""
Elite Aura Daraja (M-Pesa) client.

Settings come from environment variables or a .env file:

    PAYMENTS_ENABLED=true
    DARAJA_ENV=sandbox            (or production)
    DARAJA_CONSUMER_KEY=...
    DARAJA_CONSUMER_SECRET=...
    DARAJA_BUSINESS_SHORTCODE=174379
    DARAJA_PASSKEY=...
    DARAJA_CALLBACK_URL=https://your-public-url/payment/callback
"""

import os
import base64
from datetime import datetime, timedelta, timezone

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:  # python-dotenv is optional
    pass

# Kenya is UTC+3 all year (no daylight saving).
EAT = timezone(timedelta(hours=3), "EAT")

SANDBOX_URL = "https://sandbox.safaricom.co.ke"
PRODUCTION_URL = "https://api.safaricom.co.ke"

REQUIRED_SETTINGS = (
    "DARAJA_CONSUMER_KEY",
    "DARAJA_CONSUMER_SECRET",
    "DARAJA_BUSINESS_SHORTCODE",
    "DARAJA_PASSKEY",
    "DARAJA_CALLBACK_URL",
)


# -----------------------------------
# CONFIGURATION
# -----------------------------------

def daraja_env():
    value = os.getenv("DARAJA_ENV", "sandbox").strip().lower()
    return "production" if value == "production" else "sandbox"


def is_sandbox():
    return daraja_env() == "sandbox"


def base_url():
    return SANDBOX_URL if is_sandbox() else PRODUCTION_URL


def payments_ready():
    """(True, "") when M-Pesa can run, otherwise (False, "why not")."""

    if os.getenv("PAYMENTS_ENABLED", "false").strip().lower() != "true":
        return False, "PAYMENTS_ENABLED is not set to true"

    missing = [
        name for name in REQUIRED_SETTINGS
        if not os.getenv(name, "").strip()
    ]

    if missing:
        return False, "missing settings: " + ", ".join(missing)

    if not os.getenv("DARAJA_CALLBACK_URL", "").strip().startswith("https://"):
        return False, "DARAJA_CALLBACK_URL must start with https://"

    return True, ""


# -----------------------------------
# HELPERS
# -----------------------------------

def normalize_msisdn(phone_number):
    """Return a 12-digit 254XXXXXXXXX number, or None."""

    if phone_number is None:
        return None

    phone = str(phone_number).strip().replace(" ", "").replace("-", "")

    if phone.startswith("+"):
        phone = phone[1:]

    if phone.startswith("0"):
        phone = "254" + phone[1:]

    if len(phone) != 12 or not phone.startswith("254") or not phone.isdigit():
        return None

    return phone


def _timestamp():
    return datetime.now(EAT).strftime("%Y%m%d%H%M%S")


def _password(shortcode, passkey, timestamp):
    raw = f"{shortcode}{passkey}{timestamp}"
    return base64.b64encode(raw.encode("utf-8")).decode("utf-8")


def _post_json(url, payload, access_token):
    """POST to Daraja and return (status_code, json_dict)."""

    import requests

    response = requests.post(
        url,
        json=payload,
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
        },
        timeout=30,
    )

    try:
        data = response.json()
    except ValueError:
        data = {}

    if response.status_code >= 400 and not data:
        raise RuntimeError(
            f"Daraja HTTP {response.status_code}: {response.text[:200]}"
        )

    return response.status_code, data


# -----------------------------------
# ACCESS TOKEN
# -----------------------------------

def get_access_token():
    import requests

    consumer_key = os.getenv("DARAJA_CONSUMER_KEY", "").strip()
    consumer_secret = os.getenv("DARAJA_CONSUMER_SECRET", "").strip()

    if not consumer_key or not consumer_secret:
        raise ValueError("Daraja credentials are missing.")

    response = requests.get(
        f"{base_url()}/oauth/v1/generate?grant_type=client_credentials",
        auth=(consumer_key, consumer_secret),
        timeout=30,
    )

    if response.status_code != 200:
        raise RuntimeError(
            f"Daraja token request failed (HTTP {response.status_code}). "
            "Check DARAJA_CONSUMER_KEY, DARAJA_CONSUMER_SECRET and DARAJA_ENV."
        )

    return response.json()["access_token"]


# -----------------------------------
# STK PUSH
# -----------------------------------

def initiate_stk_push(phone_number, amount, account_reference):
    shortcode = os.getenv("DARAJA_BUSINESS_SHORTCODE", "").strip()
    passkey = os.getenv("DARAJA_PASSKEY", "").strip()
    callback_url = os.getenv("DARAJA_CALLBACK_URL", "").strip()

    if not all([shortcode, passkey, callback_url]):
        raise ValueError("Missing STK Push configuration.")

    if not callback_url.startswith("https://"):
        raise ValueError("A public HTTPS callback URL is required.")

    phone = normalize_msisdn(phone_number)

    if phone is None:
        raise ValueError("Invalid Kenyan phone number.")

    amount = int(amount)

    if amount < 1:
        raise ValueError("Invalid payment amount.")

    timestamp = _timestamp()

    payload = {
        "BusinessShortCode": shortcode,
        "Password": _password(shortcode, passkey, timestamp),
        "Timestamp": timestamp,
        "TransactionType": "CustomerPayBillOnline",
        "Amount": amount,
        "PartyA": phone,
        "PartyB": shortcode,
        "PhoneNumber": phone,
        "CallBackURL": callback_url,
        "AccountReference": str(account_reference)[:12],
        "TransactionDesc": "Elite Aura Ticket",
    }

    _, data = _post_json(
        f"{base_url()}/mpesa/stkpush/v1/processrequest",
        payload,
        get_access_token(),
    )

    return data


# -----------------------------------
# STK PUSH STATUS QUERY
# -----------------------------------

def query_stk_status(checkout_request_id):
    """
    Ask Safaricom directly whether an STK push was paid.
    Works even when the callback URL cannot be reached.

        ResultCode "0"            -> paid
        any other ResultCode      -> failed or cancelled
        errorCode 500.001.1001    -> still being processed
    """

    shortcode = os.getenv("DARAJA_BUSINESS_SHORTCODE", "").strip()
    passkey = os.getenv("DARAJA_PASSKEY", "").strip()

    if not all([shortcode, passkey]):
        raise ValueError("Missing STK query configuration.")

    timestamp = _timestamp()

    payload = {
        "BusinessShortCode": shortcode,
        "Password": _password(shortcode, passkey, timestamp),
        "Timestamp": timestamp,
        "CheckoutRequestID": checkout_request_id,
    }

    _, data = _post_json(
        f"{base_url()}/mpesa/stkpushquery/v1/query",
        payload,
        get_access_token(),
    )

    return data


if __name__ == "__main__":
    ready, reason = payments_ready()
    print(f"Daraja environment: {daraja_env()}")
    print("Payments ready." if ready else f"Payments NOT ready: {reason}")
