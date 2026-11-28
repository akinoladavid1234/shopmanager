# =====================================================================
# ShopManager Stage 1 - app.py
# PART A: imports, config, helpers, parsers, Paystack helpers
# =====================================================================
return SHOP_CREATED_TEXT.format(shop_name=shop_name) + "\n" + MENU_TEXT
import os
import re
import io
import hmac
import json
import time
import base64
import hashlib
import logging
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import pytz
import requests
from dotenv import load_dotenv
from flask import Flask, request, jsonify, Response
from supabase import create_client
from groq import Groq
from apscheduler.schedulers.background import BackgroundScheduler

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
logger = logging.getLogger("shopmanager")

# ---------------------------------------------------------------------
# CONFIG (all values come from environment variables)
# ---------------------------------------------------------------------
EVOLUTION_API_URL = os.getenv("EVOLUTION_API_URL", "").rstrip("/")
EVOLUTION_INSTANCE = os.getenv("EVOLUTION_INSTANCE", "shopmanager")
EVOLUTION_API_KEY = os.getenv("EVOLUTION_API_KEY", "")

SUPABASE_URL = os.getenv("SUPABASE_URL", "")
SUPABASE_KEY = os.getenv("SUPABASE_KEY", "")

GROQ_API_KEY = os.getenv("GROQ_API_KEY", "")

PAYSTACK_SECRET_KEY = os.getenv("PAYSTACK_SECRET_KEY", "")
PAYSTACK_PUBLIC_KEY = os.getenv("PAYSTACK_PUBLIC_KEY", "")

ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "")
CRON_SECRET = os.getenv("CRON_SECRET", "")
APP_URL = os.getenv("APP_URL", "").rstrip("/")

TRIAL_DAYS = 30
SUBSCRIPTION_DAYS = 30
SUBSCRIPTION_PRICE_NAIRA = 1000
SUBSCRIPTION_PRICE_KOBO = SUBSCRIPTION_PRICE_NAIRA * 100
LOW_STOCK_LEVEL = 3

LAGOS_TZ = pytz.timezone("Africa/Lagos")

app = Flask(__name__)

# ---------------------------------------------------------------------
# DATABASE CLIENT AND MULTI-TENANT QUERY HELPERS
# Every query on a tenant table MUST go through these helpers so that
# shop_phone is always applied. Shops can never see each other's data.
# ---------------------------------------------------------------------
_db_client = None


def get_db():
    """Create the Supabase client once and reuse it."""
    global _db_client
    if _db_client is None:
        if not SUPABASE_URL or not SUPABASE_KEY:
            raise RuntimeError("SUPABASE_URL and SUPABASE_KEY must be set")
        _db_client = create_client(SUPABASE_URL, SUPABASE_KEY)
    return _db_client


def q(table, shop_phone):
    """SELECT query that is ALWAYS filtered by shop_phone.
    Chain more filters after it, then call .execute()."""
    if not shop_phone:
        raise ValueError("shop_phone is required for every query")
    return get_db().table(table).select("*").eq("shop_phone", shop_phone)


def q_update(table, shop_phone, values):
    """UPDATE query that is ALWAYS filtered by shop_phone."""
    if not shop_phone:
        raise ValueError("shop_phone is required for every update")
    return get_db().table(table).update(values).eq("shop_phone", shop_phone)


def q_delete(table, shop_phone):
    """DELETE query that is ALWAYS filtered by shop_phone."""
    if not shop_phone:
        raise ValueError("shop_phone is required for every delete")
    return get_db().table(table).delete().eq("shop_phone", shop_phone)


def q_insert(table, shop_phone, values):
    """INSERT that ALWAYS stamps the row with shop_phone."""
    if not shop_phone:
        raise ValueError("shop_phone is required for every insert")
    row = dict(values)
    row["shop_phone"] = shop_phone
    return get_db().table(table).insert(row)


# ---------------------------------------------------------------------
# TIME HELPERS
# ---------------------------------------------------------------------
def now_utc():
    return datetime.now(timezone.utc)


def now_iso():
    return now_utc().isoformat()


def today_lagos():
    return datetime.now(LAGOS_TZ).date()


def today_lagos_str():
    return today_lagos().isoformat()


def parse_ts(value):
    """Turn a Supabase timestamp string into an aware datetime (or None)."""
    if not value:
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        s = str(value).strip().replace("Z", "+00:00")
        if " " in s and "T" not in s:
            s = s.replace(" ", "T", 1)
        m = re.match(r"^(.*?T\d{2}:\d{2}:\d{2})(\.\d+)?(.*)$", s)
        if m:
            frac = m.group(2) or ""
            if frac:
                frac = "." + (frac[1:] + "000000")[:6]
            s = m.group(1) + frac + m.group(3)
        try:
            dt = datetime.fromisoformat(s)
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


# ---------------------------------------------------------------------
# BASIC HELPERS
# ---------------------------------------------------------------------
def safe_int(value, default=0):
    try:
        return int(round(float(value)))
    except (TypeError, ValueError):
        return default


def naira(amount):
    """Format money using plain ASCII, e.g. N5000."""
    value = safe_int(amount, 0)
    if value < 0:
        return "-N" + str(abs(value))
    return "N" + str(value)


def normalize_phone(raw):
    """Convert any Nigerian number style to +234 format.
    08031112222 -> +2348031112222
    2348031112222@s.whatsapp.net -> +2348031112222
    """
    if raw is None:
        return ""
    s = str(raw).split("@")[0].split(":")[0]
    digits = re.sub(r"\D", "", s)
    if not digits:
        return ""
    if digits.startswith("00"):
        digits = digits[2:]
    if digits.startswith("2340") and len(digits) == 14:
        digits = "234" + digits[4:]
    if digits.startswith("234") and len(digits) >= 13:
        return "+" + digits
    if digits.startswith("0") and len(digits) == 11:
        return "+234" + digits[1:]
    if len(digits) == 10 and digits[0] in "789":
        return "+234" + digits
    return "+" + digits


def phone_for_evolution(phone):
    """Convert +2348031112222 to 2348031112222 (no plus, no spaces)."""
    return re.sub(r"\D", "", str(phone or ""))


def title_name(text):
    """Capitalise each word without breaking apostrophes."""
    parts = str(text or "").strip().split()
    return " ".join(p[:1].upper() + p[1:] for p in parts)


# ---------------------------------------------------------------------
# NUMBER WORDS: two=2, thirteen thousand=13000, 5k=5000, N13000, 13,000
# ---------------------------------------------------------------------
UNITS = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
    "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14,
    "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18,
    "nineteen": 19,
}
TENS = {
    "twenty": 20, "thirty": 30, "forty": 40, "fourty": 40, "fifty": 50,
    "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90,
}
SCALES = {"hundred": 100, "thousand": 1000, "million": 1000000}
NUMBER_WORDS = set(UNITS) | set(TENS) | set(SCALES)


def _clean_token(token):
    return re.sub(r"^[^a-z0-9]+|[^a-z0-9]+$", "", str(token).lower())


def _can_continue(prev_word, new_word):
    """Decide if new_word belongs to the same number as prev_word."""
    if new_word in SCALES:
        return True
    if prev_word in SCALES:
        return True
    if prev_word in TENS and new_word in UNITS and 0 < UNITS[new_word] < 10:
        return True
    return False


def _run_to_int(words):
    total = 0
    current = 0
    for w in words:
        if w in UNITS:
            current += UNITS[w]
        elif w in TENS:
            current += TENS[w]
        elif w == "hundred":
            current = (current if current else 1) * 100
        else:
            scale = SCALES[w]
            total += (current if current else 1) * scale
            current = 0
    return total + current


def _k_repl(match):
    return str(int(round(float(match.group(1)) * 1000)))


def _scale_repl(match):
    factor = SCALES[match.group(2)]
    return str(int(round(float(match.group(1)) * factor)))


def words_to_digits(text):
    """Normalise a message: lowercase, remove N and commas, convert
    5k, 13 thousand, thirteen thousand, two hundred and fifty to digits."""
    if text is None:
        return ""
    s = str(text).lower()
    s = re.sub(r"(?<=\d),(?=\d{3})", "", s)
    s = s.replace("\u20a6", " ")
    s = re.sub(r"\bnaira\b", " ", s)
    s = re.sub(r"(?<![a-z0-9])n\s?(?=\d)", "", s)
    s = re.sub(r"\b(\d+(?:\.\d+)?)\s?k\b", _k_repl, s)
    s = re.sub(r"\b(\d+(?:\.\d+)?)\s*(thousand|million|hundred)\b", _scale_repl, s)

    tokens = s.split()
    out = []
    i = 0
    count = len(tokens)
    while i < count:
        word = _clean_token(tokens[i])
        if word in NUMBER_WORDS:
            run = [word]
            last_index = i
            j = i + 1
            while j < count:
                nxt = _clean_token(tokens[j])
                if (
                    nxt == "and"
                    and j + 1 < count
                    and run[-1] in SCALES
                    and _clean_token(tokens[j + 1]) in NUMBER_WORDS
                ):
                    j += 1
                    continue
                if nxt in NUMBER_WORDS and _can_continue(run[-1], nxt):
                    run.append(nxt)
                    last_index = j
                    j += 1
                    continue
                break
            value = _run_to_int(run)
            trailing = ""
            tail = re.search(r"[^a-z0-9]+$", tokens[last_index].lower())
            if tail:
                trailing = tail.group(0)
            out.append(str(value) + trailing)
            i = last_index + 1
        else:
            out.append(tokens[i])
            i += 1
    return re.sub(r"\s+", " ", " ".join(out)).strip()


def clean_text(text):
    """Full cleanup used by every parser."""
    s = words_to_digits(text)
    s = re.sub(r"\b(please|pls|plz|abeg|kindly)\b", " ", s)
    s = s.strip()
    s = re.sub(r"[\s.!?,;:]+$", "", s)
    s = re.sub(r"\s+o{1,3}$", "", s)
    return re.sub(r"\s+", " ", s).strip()


def clean_product(name):
    """Tidy a product name taken from a message."""
    p = re.sub(r"\s+", " ", str(name or "")).strip().lower()
    p = re.sub(r"\s+(for|at|on|to|each|per)$", "", p).strip()
    p = p.strip(" .,'-")
    return p


# ---------------------------------------------------------------------
# PARSERS
# Each parser takes the raw text and returns a dict, or None if the
# message does not match. Call order in handle_text (Part B):
#   parse_payment is tried AFTER parse_credit and parse_cash_sale,
#   parse_add_stock is tried before them.
# ---------------------------------------------------------------------
_NAME = r"[a-z][a-z .'-]*?"
_PROD = r"[a-z][a-z0-9 .'&/-]*?"
_NOT_A_NAME = {
    "i", "she", "he", "they", "we", "you", "me", "him", "her", "dem",
    "it", "who", "someone", "somebody", "customer", "pay", "paid",
}

CREDIT_MARKER_RE = re.compile(
    r"\b(on credit|for credit|in credit|credit|never pay|never paid|no pay|"
    r"did not pay|didn't pay|didnt pay|pay later|owing|owe|owes)\b"
)

CREDIT_STRIP_RE = re.compile(
    r"\b(?:(?:she|he|they|dem|him|her|e|im)\s+)?(?:will\s+|go\s+)?"
    r"(?:on credit|for credit|in credit|credit|never pay(?:\s+am|\s+me|\s+finish)?|"
    r"never paid|no pay(?:\s+am)?|did not pay|didn't pay|didnt pay|"
    r"pay later|owing|owes|owe)\b"
)

# ---- Add stock ----
_ADD_VERB = r"(?:i\s+)?(?:don\s+)?(?:add|added|stock|restock|buy|bought|got|get)"
_BUY_WORDS = (
    r"(?:i\s+)?(?:buy|bought|buying|cost|cp|for|at)(?:\s+am)?"
    r"(?:\s+(?:at|for))?\s*"
)
_SELL_WORDS = r"(?:i\s+)?(?:sell|sells|selling|sp)(?:\s+am)?(?:\s+(?:at|for))?\s*"

ADD_BUY_SELL_RE = re.compile(
    r"^" + _ADD_VERB + r"\s+(?P<qty>\d+)\s+(?P<prod>" + _PROD + r")[\s,]+"
    + _BUY_WORDS + r"(?P<buy>\d+)[\s,]+" + _SELL_WORDS + r"(?P<sell>\d+)$"
)
ADD_SELL_BUY_RE = re.compile(
    r"^" + _ADD_VERB + r"\s+(?P<qty>\d+)\s+(?P<prod>" + _PROD + r")[\s,]+"
    + _SELL_WORDS + r"(?P<sell>\d+)[\s,]+" + _BUY_WORDS + r"(?P<buy>\d+)$"
)
ADD_QTY_ONLY_RE = re.compile(
    r"^(?:add|added|stock|restock)\s+(?P<qty>\d+)\s+(?P<prod>" + _PROD + r")$"
)


def parse_add_stock(text):
    """'Add 20 Indomie buy 800 sell 1200' ->
    {"product": "indomie", "qty": 20, "buy_price": 800, "sell_price": 1200}
    If only 'Add 20 Indomie' is sent, buy_price and sell_price are None
    (the handler then only adds quantity to an existing product)."""
    t = clean_text(text)
    if not t:
        return None

    for pattern in (ADD_BUY_SELL_RE, ADD_SELL_BUY_RE):
        m = pattern.match(t)
        if m:
            product = clean_product(m.group("prod"))
            qty = safe_int(m.group("qty"))
            if not product or product.isdigit() or qty <= 0:
                return None
            return {
                "product": product,
                "qty": qty,
                "buy_price": safe_int(m.group("buy")),
                "sell_price": safe_int(m.group("sell")),
            }

    m = ADD_QTY_ONLY_RE.match(t)
    if m:
        product = clean_product(m.group("prod"))
        qty = safe_int(m.group("qty"))
        if not product or product.isdigit() or qty <= 0:
            return None
        return {
            "product": product,
            "qty": qty,
            "buy_price": None,
            "sell_price": None,
        }
    return None


# ---- Cash sale ----
CASH_SALE_RE = re.compile(
    r"^(?:i\s+)?(?:don\s+)?(?:sold|sell|sells|sale)\s+(?P<qty>\d+)\s+"
    r"(?P<prod>" + _PROD + r")"
    r"(?:\s+to\s+(?P<cust>" + _NAME + r"))?"
    r"(?:\s+(?:for|at|=|@)?\s*(?P<amt>\d+))?"
    r"(?:\s+(?P<each>each|per one))?$"
)
CASH_SALE_ALT_RE = re.compile(
    r"^(?P<qty>\d+)\s+(?P<prod>" + _PROD + r")\s+(?:sold|don sell|sell)"
    r"(?:\s+(?:for|at|=|@)?\s*(?P<amt>\d+))?"
    r"(?:\s+(?P<each>each|per one))?$"
)


def parse_cash_sale(text):
    """'Sold 2 Indomie' / 'I sell 2 Indomie 2400' ->
    {"product", "qty", "amount" (None if not given), "per_unit", "customer"}"""
    t = clean_text(text)
    if not t:
        return None
    if CREDIT_MARKER_RE.search(t):
        return None

    m = CASH_SALE_RE.match(t)
    customer = None
    if m:
        customer = m.group("cust")
    else:
        m = CASH_SALE_ALT_RE.match(t)
    if not m:
        return None

    product = clean_product(m.group("prod"))
    qty = safe_int(m.group("qty"))
    if not product or product.isdigit() or qty <= 0:
        return None

    amount = None
    if m.group("amt"):
        amount = safe_int(m.group("amt"))
    customer = clean_product(customer) if customer else None
    if customer in _NOT_A_NAME:
        customer = None

    return {
        "product": product,
        "qty": qty,
        "amount": amount,
        "per_unit": bool(m.group("each")),
        "customer": title_name(customer) if customer else None,
    }


# ---- Credit sale ----
_EACH = r"(?:\s+(?P<each>each|per one))?"
CREDIT_A_RE = re.compile(
    r"^(?P<name>" + _NAME + r")\s+(?:bought|buy|buys|take|took|collect|"
    r"collected|carry|carried)\s+(?P<qty>\d+)\s+(?P<prod>" + _PROD + r")"
    r"(?:\s+(?:for|at|=|@))?(?:\s+(?P<amt>\d+))?" + _EACH + r"$"
)
CREDIT_B_RE = re.compile(
    r"^(?:i\s+)?(?:don\s+)?(?:sold|sell|sale|put|gave|give|supply|supplied)\s+"
    r"(?P<qty>\d+)\s+(?P<prod>" + _PROD + r")"
    r"(?:\s+(?:for|at|=|@)?\s*(?P<amt1>\d+))?"
    r"(?:\s+(?P<each1>each|per one))?"
    r"\s+(?:to|for)\s+(?P<name>" + _NAME + r")"
    r"(?:\s+(?:for|at|=|@)?\s*(?P<amt2>\d+))?"
    r"(?:\s+(?P<each2>each|per one))?$"
)


def parse_credit(text):
    """Credit sale parser. Handles:
    'Ada bought 2 Rice on credit 13000'
    'Sold 2 Rice to Ada on credit'
    'Ada buy 2 Rice she never pay'
    Returns {"customer", "product", "qty", "amount", "per_unit"} or None.
    amount is None when no price was written (use the shelf price)."""
    t = clean_text(text)
    if not t:
        return None
    if not CREDIT_MARKER_RE.search(t):
        return None

    core = CREDIT_STRIP_RE.sub(" ", t)
    core = re.sub(r"\s+", " ", core).strip()
    core = re.sub(r"\s+(for|at|=|@)$", "", core).strip()

    name = None
    qty = 0
    product = ""
    amount = None
    per_unit = False

    m = CREDIT_A_RE.match(core)
    if m:
        name = m.group("name")
        qty = safe_int(m.group("qty"))
        product = clean_product(m.group("prod"))
        if m.group("amt"):
            amount = safe_int(m.group("amt"))
        per_unit = bool(m.group("each"))
    else:
        m = CREDIT_B_RE.match(core)
        if m:
            name = m.group("name")
            qty = safe_int(m.group("qty"))
            product = clean_product(m.group("prod"))
            amt = m.group("amt1") or m.group("amt2")
            if amt:
                amount = safe_int(amt)
            per_unit = bool(m.group("each1") or m.group("each2"))

    if not m:
        return None

    name = clean_product(name)
    if not name or name in _NOT_A_NAME or len(name) > 40:
        return None
    if not product or product.isdigit() or qty <= 0:
        return None

    return {
        "customer": title_name(name),
        "product": product,
        "qty": qty,
        "amount": amount,
        "per_unit": per_unit,
    }


# ---- Debtor payment ----
PAYMENT_RE = re.compile(
    r"^(?P<name>" + _NAME + r")\s+(?:don\s+|just\s+|has\s+|have\s+)?"
    r"(?:paid|pay|pays|payed|bring|brought|give|gave|send|sent|transfer|"
    r"transferred)(?:\s+me)?\s*(?:back\s+)?(?P<rest>.*)$"
)
PAID_ALL_RE = re.compile(
    r"\b(all|finish|finished|full|fully|everything|complete|completely)\b"
)


def parse_payment(text):
    """'Ada paid 5000', 'Ada don pay 5000', 'Ada paid all', 'Ada don pay finish'
    -> {"name": "ada", "amount": 5000 or None, "paid_all": True/False}
    Returns None if the message is not a debtor payment."""
    t = clean_text(text)
    if not t:
        return None

    m = PAYMENT_RE.match(t)
    if not m:
        return None

    name = clean_product(m.group("name"))
    if not name or name in _NOT_A_NAME or len(name) > 40:
        return None

    rest = m.group("rest") or ""
    amount = None
    num = re.search(r"\d+", rest)
    if num:
        amount = safe_int(num.group(0))
        if amount <= 0:
            amount = None

    paid_all = False
    if amount is None and PAID_ALL_RE.search(rest):
        paid_all = True

    if amount is None and not paid_all:
        return None

    return {"name": name, "amount": amount, "paid_all": paid_all}


# ---------------------------------------------------------------------
# PAYSTACK HELPERS
# ---------------------------------------------------------------------
PAYSTACK_BASE = "https://api.paystack.co"


def paystack_headers():
    return {
        "Authorization": "Bearer " + PAYSTACK_SECRET_KEY,
        "Content-Type": "application/json",
    }


def create_paystack_payment_link(shop_phone):
    """Call Paystack Initialize Transaction for N1000 and save a pending
    row in the payments table.
    Returns {"ok": True, "url": ..., "reference": ...}
         or {"ok": False, "error": ...}"""
    if not PAYSTACK_SECRET_KEY:
        return {"ok": False, "error": "Paystack key is not set on the server"}

    email = None
    try:
        res = q("shops", shop_phone).limit(1).execute()
        rows = res.data or []
        if rows:
            email = rows[0].get("paystack_email")
    except Exception as exc:
        logger.error("create_paystack_payment_link shop lookup failed: %s", exc)

    if not email:
        email = phone_for_evolution(shop_phone) + "@shopmanager.ng"

    payload = {
        "email": email,
        "amount": SUBSCRIPTION_PRICE_KOBO,
        "metadata": {
            "shop_phone": shop_phone,
            "custom_fields": [
                {
                    "display_name": "Shop Phone",
                    "variable_name": "shop_phone",
                    "value": shop_phone,
                }
            ],
        },
    }
    if APP_URL:
        payload["callback_url"] = APP_URL + "/paystack-callback"

    try:
        resp = requests.post(
            PAYSTACK_BASE + "/transaction/initialize",
            headers=paystack_headers(),
            json=payload,
            timeout=30,
        )
        data = resp.json()
    except Exception as exc:
        logger.error("Paystack initialize failed: %s", exc)
        return {"ok": False, "error": "Could not reach Paystack"}

    if not data.get("status"):
        message = data.get("message") or "Paystack refused the request"
        logger.error("Paystack initialize error: %s", message)
        return {"ok": False, "error": message}

    info = data.get("data") or {}
    link = info.get("authorization_url")
    reference = info.get("reference")
    if not link or not reference:
        return {"ok": False, "error": "Paystack did not return a payment link"}

    try:
        q_insert(
            "payments",
            shop_phone,
            {
                "paystack_ref": reference,
                "amount": SUBSCRIPTION_PRICE_NAIRA,
                "status": "pending",
                "created_at": now_iso(),
            },
        ).execute()
    except Exception as exc:
        logger.error("Could not save pending payment: %s", exc)

    return {"ok": True, "url": link, "reference": reference}


def verify_paystack_transaction(reference):
    """Ask Paystack if a transaction really succeeded.
    Returns a dict:
      {"ok": True/False, "status": "success"/..., "amount_kobo": int,
       "customer_code": str or None, "shop_phone": str or None,
       "paid_at": str or None, "error": str or None}
    ok is True only when Paystack says status == success."""
    result = {
        "ok": False,
        "status": None,
        "amount_kobo": 0,
        "customer_code": None,
        "shop_phone": None,
        "paid_at": None,
        "error": None,
    }
    if not PAYSTACK_SECRET_KEY:
        result["error"] = "Paystack key is not set on the server"
        return result
    if not reference:
        result["error"] = "No reference given"
        return result

    try:
        resp = requests.get(
            PAYSTACK_BASE + "/transaction/verify/" + quote(str(reference), safe=""),
            headers=paystack_headers(),
            timeout=30,
        )
        data = resp.json()
    except Exception as exc:
        logger.error("Paystack verify failed: %s", exc)
        result["error"] = "Could not reach Paystack"
        return result

    if not data.get("status"):
        result["error"] = data.get("message") or "Verification failed"
        return result

    info = data.get("data") or {}
    result["status"] = info.get("status")
    result["amount_kobo"] = safe_int(info.get("amount"))
    result["paid_at"] = info.get("paid_at")

    customer = info.get("customer") or {}
    result["customer_code"] = customer.get("customer_code")

    metadata = info.get("metadata")
    if isinstance(metadata, str):
        try:
            metadata = json.loads(metadata)
        except ValueError:
            metadata = {}
    if not isinstance(metadata, dict):
        metadata = {}

    shop_phone = metadata.get("shop_phone")
    if not shop_phone:
        for field in metadata.get("custom_fields") or []:
            if field.get("variable_name") == "shop_phone":
                shop_phone = field.get("value")
                break
    result["shop_phone"] = shop_phone

    result["ok"] = info.get("status") == "success"
    return result


# =====================================================================
# END OF PART A (continue with Part B directly below this line)
# =====================================================================
# =====================================================================
# PART B: database actions, reports, and the handle_text() brain
# =====================================================================

# In-memory memory of shops that were asked "What is your shop name?"
# (Render runs one worker, so this is safe. If the app restarts, the
# user simply types Add Shop again.)
PENDING_SHOP_NAME = {}
PENDING_TTL_SECONDS = 30 * 60


# ---------------------------------------------------------------------
# GENERIC DATABASE HELPERS
# ---------------------------------------------------------------------
def fetch_rows(make_query, page_size=1000):
    """Read ALL rows of a query, page by page (Supabase returns at most
    1000 rows per request). make_query must return a FRESH query each
    time and the query must already be filtered by shop_phone via q()."""
    rows = []
    start = 0
    while True:
        res = make_query().range(start, start + page_size - 1).execute()
        batch = res.data or []
        rows.extend(batch)
        if len(batch) < page_size:
            break
        start += page_size
    return rows


def _norm_name(name):
    return re.sub(r"\s+", " ", str(name or "").lower()).strip()


def _singular(name):
    """Very small plural remover so 'eggs' matches 'egg'."""
    out = []
    for w in _norm_name(name).split():
        if len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
            w = w[:-1]
        out.append(w)
    return " ".join(out)


# ---------------------------------------------------------------------
# SHOPS AND ACCESS (TRIAL / PAID)
# ---------------------------------------------------------------------
def get_shop(shop_phone):
    """Return the shop row for this phone, or None."""
    try:
        res = q("shops", shop_phone).limit(1).execute()
        rows = res.data or []
        return rows[0] if rows else None
    except Exception as exc:
        logger.error("get_shop failed: %s", exc)
        return None


def create_shop(shop_phone, shop_name):
    """Create a new shop with a FREE 7 day trial."""
    now = now_utc()
    row = {
        "shop_name": shop_name,
        "created_at": now.isoformat(),
        "trial_end": (now + timedelta(days=TRIAL_DAYS)).isoformat(),
        "is_paid": False,
    }
    q_insert("shops", shop_phone, row).execute()
    return get_shop(shop_phone)


def get_access_status(shop):
    """Return 'paid', 'trial' or 'expired'.
    BLOCK only when now > trial_end AND not paid AND now > expiry."""
    now = now_utc()
    trial_end = parse_ts(shop.get("trial_end"))
    expiry = parse_ts(shop.get("subscription_expiry"))
    if expiry and expiry > now:
        return "paid"
    if trial_end and now <= trial_end:
        return "trial"
    return "expired"


def shop_has_access(shop):
    """True if the shop may use commands (trial active or paid)."""
    return get_access_status(shop) in ("paid", "trial")


def fmt_date(dt):
    if not dt:
        return "-"
    return dt.astimezone(LAGOS_TZ).strftime("%d %b %Y")


def trial_status_text(shop):
    status = get_access_status(shop)
    now = now_utc()
    if status == "paid":
        expiry = parse_ts(shop.get("subscription_expiry"))
        left = max(0, -(-int((expiry - now).total_seconds()) // 86400))
        return (
            "[OK] Your ShopManager is ACTIVE. Paid plan ends on "
            + fmt_date(expiry) + " (" + str(left) + " days left)."
        )
    if status == "trial":
        trial_end = parse_ts(shop.get("trial_end"))
        left = max(0, -(-int((trial_end - now).total_seconds()) // 86400))
        return (
            "[OK] You are on the FREE trial. " + str(left)
            + " days left (ends " + fmt_date(trial_end) + ").\n"
            "Type Pay to subscribe for " + naira(SUBSCRIPTION_PRICE_NAIRA)
            + " monthly."
        )
    return (
        "Your free trial ended. Pay " + naira(SUBSCRIPTION_PRICE_NAIRA)
        + " monthly to continue. Type Pay to get payment link."
    )


# ---------------------------------------------------------------------
# PRODUCTS
# ---------------------------------------------------------------------
def list_products(shop_phone):
    return fetch_rows(
        lambda: q("products", shop_phone).order("product_name").order("id")
    )


def get_product_by_id(shop_phone, product_id):
    res = q("products", shop_phone).eq("id", product_id).limit(1).execute()
    rows = res.data or []
    return rows[0] if rows else None


def find_product(shop_phone, name, exact_only=False):
    """Find a product of THIS shop. Case-insensitive.
    exact_only=True is used when adding stock (no fuzzy merge).
    Otherwise a partial match is allowed ('indomie' finds 'indomie super')."""
    target = _singular(name)
    if not target:
        return None
    products = list_products(shop_phone)

    for p in products:
        if _singular(p.get("product_name")) == target:
            return p
    if exact_only:
        return None

    candidates = []
    for p in products:
        pn = _singular(p.get("product_name"))
        if len(pn) < 3:
            continue
        if target in pn or pn in target:
            candidates.append((len(pn), p))
    if candidates:
        candidates.sort(key=lambda item: item[0])
        return candidates[0][1]
    return None


def change_quantity(shop_phone, product_id, old_qty, new_qty, extra=None):
    """Safe stock update. Only succeeds if quantity is still old_qty,
    so two messages at the same moment cannot corrupt the stock."""
    values = {"quantity": new_qty}
    if extra:
        values.update(extra)
    res = (
        q_update("products", shop_phone, values)
        .eq("id", product_id)
        .eq("quantity", old_qty)
        .execute()
    )
    return bool(res.data)


def restore_quantity(shop_phone, product_id, qty):
    """Put stock back (used when a sale could not be saved)."""
    for _ in range(5):
        fresh = get_product_by_id(shop_phone, product_id)
        if not fresh:
            return False
        have = safe_int(fresh.get("quantity"))
        if change_quantity(shop_phone, product_id, have, have + qty):
            return True
    return False


def add_stock(shop_phone, product, qty, buy_price, sell_price):
    """Add stock. If product exists add quantity and update prices
    (when prices were given). Otherwise create a new product.
    Returns {"ok", "product", "qty_added", "now_qty", "buy", "sell", "new"}
    or {"ok": False, "error": text}."""
    qty = safe_int(qty)
    if qty <= 0:
        return {"ok": False, "error": "Quantity must be more than 0."}

    for _ in range(4):
        existing = find_product(shop_phone, product, exact_only=True)
        if existing:
            have = safe_int(existing.get("quantity"))
            extra = {}
            if buy_price is not None:
                extra["buy_price"] = safe_int(buy_price)
            if sell_price is not None:
                extra["sell_price"] = safe_int(sell_price)
            if change_quantity(
                shop_phone, existing["id"], have, have + qty, extra
            ):
                return {
                    "ok": True,
                    "product": existing.get("product_name"),
                    "qty_added": qty,
                    "now_qty": have + qty,
                    "buy": extra.get("buy_price", safe_int(existing.get("buy_price"))),
                    "sell": extra.get("sell_price", safe_int(existing.get("sell_price"))),
                    "new": False,
                }
            continue

        if buy_price is None or sell_price is None:
            return {
                "ok": False,
                "error": (
                    title_name(product) + " is new in your shop. Please add the "
                    "prices like this:\nAdd " + str(qty) + " " + title_name(product)
                    + " buy 800 sell 1200"
                ),
            }
        try:
            q_insert(
                "products",
                shop_phone,
                {
                    "product_name": product,
                    "quantity": qty,
                    "buy_price": safe_int(buy_price),
                    "sell_price": safe_int(sell_price),
                },
            ).execute()
            return {
                "ok": True,
                "product": product,
                "qty_added": qty,
                "now_qty": qty,
                "buy": safe_int(buy_price),
                "sell": safe_int(sell_price),
                "new": True,
            }
        except Exception as exc:
            # Probably a duplicate created at the same moment: try again
            logger.warning("add_stock insert retry: %s", exc)
            continue

    return {"ok": False, "error": "Shop is busy. Please send it again."}


# ---------------------------------------------------------------------
# SALES
# ---------------------------------------------------------------------
def do_sale(shop_phone, product_text, qty, amount, per_unit, sale_type, customer):
    """Reduce stock and record the sale.
    total = amount (or amount * qty when 'each') if given,
    else qty * sell_price. profit = total - qty * buy_price.
    Returns {"ok": True, ...} or {"ok": False, "error": text}."""
    qty = safe_int(qty)
    if qty <= 0:
        return {"ok": False, "error": "Quantity must be more than 0."}

    product = find_product(shop_phone, product_text)
    if not product:
        return {
            "ok": False,
            "error": (
                title_name(product_text) + " is not in your stock. Add it first:\n"
                "Add 20 " + title_name(product_text) + " buy 800 sell 1200"
            ),
        }

    sell_price = safe_int(product.get("sell_price"))
    buy_price = safe_int(product.get("buy_price"))

    if amount is not None:
        total = safe_int(amount) * qty if per_unit else safe_int(amount)
    else:
        total = qty * sell_price

    if total <= 0:
        return {
            "ok": False,
            "error": (
                "No selling price saved for " + title_name(product.get("product_name"))
                + ". Type the amount like: Sold " + str(qty) + " "
                + title_name(product.get("product_name")) + " 2400"
            ),
        }

    profit = total - qty * buy_price
    display_name = product.get("product_name")

    new_qty = None
    for _ in range(4):
        fresh = get_product_by_id(shop_phone, product["id"])
        if not fresh:
            return {"ok": False, "error": "That product was removed. Try again."}
        have = safe_int(fresh.get("quantity"))
        if qty > have:
            return {
                "ok": False,
                "error": (
                    "You only have " + str(have) + " left of "
                    + title_name(display_name) + "."
                ),
            }
        if change_quantity(shop_phone, product["id"], have, have - qty):
            new_qty = have - qty
            break

    if new_qty is None:
        return {"ok": False, "error": "Shop is busy. Please send it again."}

    try:
        res = q_insert(
            "sales",
            shop_phone,
            {
                "product_name": display_name,
                "quantity": qty,
                "total_amount": total,
                "profit": profit,
                "sale_type": sale_type,
                "customer_name": customer,
                "sale_date": today_lagos_str(),
            },
        ).execute()
        rows = res.data or []
        sale_id = rows[0].get("id") if rows else None
    except Exception as exc:
        logger.error("do_sale insert failed: %s", exc)
        restore_quantity(shop_phone, product["id"], qty)
        return {"ok": False, "error": "Could not save the sale. Please try again."}

    return {
        "ok": True,
        "sale_id": sale_id,
        "product_id": product["id"],
        "product": display_name,
        "qty": qty,
        "total": total,
        "profit": profit,
        "left": new_qty,
    }


def undo_sale(shop_phone, sale):
    """Cancel a sale that was just saved (stock goes back, row deleted)."""
    try:
        restore_quantity(shop_phone, sale["product_id"], sale["qty"])
        if sale.get("sale_id") is not None:
            q_delete("sales", shop_phone).eq("id", sale["sale_id"]).execute()
    except Exception as exc:
        logger.error("undo_sale failed: %s", exc)


# ---------------------------------------------------------------------
# DEBTORS
# ---------------------------------------------------------------------
def list_debtors(shop_phone, only_owing=False):
    def make():
        query = q("debtors", shop_phone)
        if only_owing:
            query = query.gt("amount_owing", 0)
        return query.order("id")
    return fetch_rows(make)


def total_owing(shop_phone):
    try:
        rows = list_debtors(shop_phone, only_owing=True)
        return sum(safe_int(r.get("amount_owing")) for r in rows)
    except Exception as exc:
        logger.error("total_owing failed: %s", exc)
        return 0


def add_debt(shop_phone, customer, amount):
    """Add to the debtor's amount_owing (same name, any capital letters),
    or create the debtor. Returns {"ok", "customer", "total_owing"}."""
    name = title_name(customer)
    amount = safe_int(amount)
    if not name or amount <= 0:
        return {"ok": False}

    for _ in range(4):
        existing = None
        for row in list_debtors(shop_phone):
            if _norm_name(row.get("customer_name")) == _norm_name(name):
                existing = row
                break

        if existing:
            old = safe_int(existing.get("amount_owing"))
            new_total = old + amount
            res = (
                q_update(
                    "debtors",
                    shop_phone,
                    {"amount_owing": new_total, "updated_at": now_iso()},
                )
                .eq("id", existing["id"])
                .eq("amount_owing", old)
                .execute()
            )
            if res.data:
                return {
                    "ok": True,
                    "customer": existing.get("customer_name") or name,
                    "total_owing": new_total,
                }
            continue

        try:
            q_insert(
                "debtors",
                shop_phone,
                {
                    "customer_name": name,
                    "amount_owing": amount,
                    "updated_at": now_iso(),
                },
            ).execute()
            return {"ok": True, "customer": name, "total_owing": amount}
        except Exception as exc:
            logger.warning("add_debt insert retry: %s", exc)
            continue

    return {"ok": False}


def find_debtor(shop_phone, name):
    """Find who is OWING in THIS shop. Case-insensitive, partial allowed
    ('ada' finds 'Adaeze'). Only debtors with a balance above 0 count.
    Returns ("ok", row) or ("ambiguous", [rows]) or ("none", None)."""
    target = _norm_name(name)
    if not target:
        return ("none", None)
    rows = list_debtors(shop_phone, only_owing=True)

    exact = [r for r in rows if _norm_name(r.get("customer_name")) == target]
    if exact:
        return ("ok", exact[0])

    prefix = []
    for r in rows:
        full = _norm_name(r.get("customer_name"))
        words = full.split()
        if full.startswith(target) or any(w.startswith(target) for w in words):
            prefix.append(r)
    if len(prefix) == 1:
        return ("ok", prefix[0])
    if len(prefix) > 1:
        return ("ambiguous", prefix)

    contains = [r for r in rows if target in _norm_name(r.get("customer_name"))]
    if len(contains) == 1:
        return ("ok", contains[0])
    if len(contains) > 1:
        return ("ambiguous", contains)

    return ("none", None)


def record_debtor_payment(shop_phone, name, amount, paid_all):
    """Handle: Ada paid 5000 / Ada paid all / Ada don pay finish.
    Returns a dict with status:
      "not_found", "ambiguous", "error", or "ok" with
      customer, paid, balance, overpayment, cleared, owed_before."""
    status, found = find_debtor(shop_phone, name)
    if status == "none":
        return {"status": "not_found"}
    if status == "ambiguous":
        return {"status": "ambiguous", "matches": found}

    debtor = found
    for _ in range(4):
        owing = safe_int(debtor.get("amount_owing"))
        if owing <= 0:
            return {"status": "not_found"}

        overpayment = 0
        if paid_all:
            applied = owing
        else:
            wanted = safe_int(amount)
            if wanted <= 0:
                return {"status": "error", "error": "Amount must be more than 0."}
            if wanted > owing:
                overpayment = wanted - owing
                applied = owing
            else:
                applied = wanted

        balance_after = max(0, owing - applied)

        res = (
            q_update(
                "debtors",
                shop_phone,
                {"amount_owing": balance_after, "updated_at": now_iso()},
            )
            .eq("id", debtor["id"])
            .eq("amount_owing", owing)
            .execute()
        )
        if not res.data:
            fresh = (
                q("debtors", shop_phone).eq("id", debtor["id"]).limit(1).execute()
            )
            rows = fresh.data or []
            if not rows:
                return {"status": "not_found"}
            debtor = rows[0]
            continue

        try:
            q_insert(
                "debtor_payments",
                shop_phone,
                {
                    "customer_name": debtor.get("customer_name"),
                    "amount_paid": applied,
                    "balance_after": balance_after,
                    "created_at": now_iso(),
                },
            ).execute()
        except Exception as exc:
            logger.error("debtor_payments insert failed: %s", exc)
            # Put the old balance back so books stay correct
            try:
                q_update(
                    "debtors",
                    shop_phone,
                    {"amount_owing": owing, "updated_at": now_iso()},
                ).eq("id", debtor["id"]).execute()
            except Exception as exc2:
                logger.error("debtor rollback failed: %s", exc2)
            return {
                "status": "error",
                "error": "Could not save the payment. Please try again.",
            }

        return {
            "status": "ok",
            "customer": debtor.get("customer_name"),
            "paid": applied,
            "balance": balance_after,
            "overpayment": overpayment,
            "cleared": balance_after == 0,
            "owed_before": owing,
            "paid_all": bool(paid_all),
        }

    return {"status": "error", "error": "Shop is busy. Please send it again."}


# ---------------------------------------------------------------------
# REPORTS
# ---------------------------------------------------------------------
def lagos_day_start_utc_iso(day):
    """Start of a Lagos calendar day, as a UTC ISO string."""
    local = LAGOS_TZ.localize(datetime(day.year, day.month, day.day))
    return local.astimezone(timezone.utc).isoformat()


def low_stock_text(shop_phone):
    products = list_products(shop_phone)
    low = [p for p in products if safe_int(p.get("quantity")) <= LOW_STOCK_LEVEL]
    if not low:
        return "None"
    parts = []
    for p in low:
        parts.append(
            title_name(p.get("product_name")) + " (" + str(safe_int(p.get("quantity"))) + ")"
        )
    return ", ".join(parts)


def build_daily_report(shop_phone):
    """Today's report for ONE shop (Lagos date)."""
    shop = get_shop(shop_phone) or {}
    shop_name = shop.get("shop_name") or "Your Shop"
    today = today_lagos()
    today_str = today.isoformat()

    sales = fetch_rows(
        lambda: q("sales", shop_phone).eq("sale_date", today_str).order("id")
    )

    total_sales = 0
    total_profit = 0
    cash_total = 0
    credit_total = 0
    by_product = {}
    for s in sales:
        amount = safe_int(s.get("total_amount"))
        total_sales += amount
        total_profit += safe_int(s.get("profit"))
        if s.get("sale_type") == "credit":
            credit_total += amount
        else:
            cash_total += amount
        key = _norm_name(s.get("product_name"))
        by_product[key] = by_product.get(key, 0) + safe_int(s.get("quantity"))

    collected = 0
    try:
        start_iso = lagos_day_start_utc_iso(today)
        pays = fetch_rows(
            lambda: q("debtor_payments", shop_phone).gte("created_at", start_iso).order("id")
        )
        collected = sum(safe_int(p.get("amount_paid")) for p in pays)
    except Exception as exc:
        logger.error("daily report debt payments failed: %s", exc)

    lines = []
    lines.append("[Shop] " + shop_name)
    lines.append("DAILY REPORT - " + today.strftime("%d %b %Y"))
    lines.append("")
    if not sales:
        lines.append("No sales recorded today yet.")
    else:
        lines.append("[Money] Total Sales: " + naira(total_sales))
        lines.append("[Money] Total Profit: " + naira(total_profit))
        lines.append("Cash: " + naira(cash_total))
        lines.append("Credit: " + naira(credit_total))
        top_key = max(by_product, key=lambda k: by_product[k])
        lines.append(
            "Top Seller: " + title_name(top_key) + " (" + str(by_product[top_key]) + " sold)"
        )
    if collected > 0:
        lines.append("Debt paid back today: " + naira(collected))
    lines.append("Low Stock: " + low_stock_text(shop_phone))
    lines.append("Total Owing: " + naira(total_owing(shop_phone)))
    return "\n".join(lines)


def build_weekly_report(shop_phone):
    """Last 7 days (today and the 6 days before) for ONE shop."""
    shop = get_shop(shop_phone) or {}
    shop_name = shop.get("shop_name") or "Your Shop"
    today = today_lagos()
    start = today - timedelta(days=6)
    start_str = start.isoformat()
    today_str = today.isoformat()

    sales = fetch_rows(
        lambda: q("sales", shop_phone)
        .gte("sale_date", start_str)
        .lte("sale_date", today_str)
        .order("id")
    )

    total_sales = 0
    total_profit = 0
    cash_total = 0
    credit_total = 0
    by_day = {}
    for s in sales:
        amount = safe_int(s.get("total_amount"))
        total_sales += amount
        total_profit += safe_int(s.get("profit"))
        if s.get("sale_type") == "credit":
            credit_total += amount
        else:
            cash_total += amount
        day = str(s.get("sale_date"))[:10]
        by_day[day] = by_day.get(day, 0) + amount

    lines = []
    lines.append("[Shop] " + shop_name)
    lines.append(
        "WEEKLY REPORT - " + start.strftime("%d %b") + " to " + today.strftime("%d %b %Y")
    )
    lines.append("")
    if not sales:
        lines.append("No sales recorded in the last 7 days.")
    else:
        lines.append("[Money] Total Sales: " + naira(total_sales))
        lines.append("[Money] Total Profit: " + naira(total_profit))
        lines.append("Cash: " + naira(cash_total))
        lines.append("Credit: " + naira(credit_total))
        best_day = max(by_day, key=lambda d: by_day[d])
        try:
            best_label = datetime.strptime(best_day, "%Y-%m-%d").strftime("%a %d %b")
        except ValueError:
            best_label = best_day
        lines.append("Best Day: " + best_label + " (" + naira(by_day[best_day]) + ")")
    lines.append("Total Owing: " + naira(total_owing(shop_phone)))
    return "\n".join(lines)


def build_owing_list(shop_phone):
    rows = list_debtors(shop_phone, only_owing=True)
    if not rows:
        return "[OK] Nobody is owing you. Well done!"
    rows.sort(key=lambda r: safe_int(r.get("amount_owing")), reverse=True)
    lines = ["[Money] PEOPLE OWING YOU", ""]
    total = 0
    number = 1
    for r in rows:
        amount = safe_int(r.get("amount_owing"))
        total += amount
        lines.append(str(number) + ". " + str(r.get("customer_name")) + " - " + naira(amount))
        number += 1
    lines.append("")
    lines.append("TOTAL OWING: " + naira(total))
    return "\n".join(lines)


def build_stock_list(shop_phone):
    products = list_products(shop_phone)
    if not products:
        return (
            "[Shop] You have no stock yet.\n"
            "Add some like this: Add 20 Indomie buy 800 sell 1200"
        )
    lines = ["[Shop] YOUR STOCK", ""]
    for p in products:
        qty = safe_int(p.get("quantity"))
        mark = "  (LOW)" if qty <= LOW_STOCK_LEVEL else ""
        lines.append(
            title_name(p.get("product_name")) + ": " + str(qty)
            + " | sell " + naira(p.get("sell_price")) + mark
        )
    lines.append("")
    lines.append("Total products: " + str(len(products)))
    return "\n".join(lines)


# ---------------------------------------------------------------------
# TEXT MESSAGES
# ---------------------------------------------------------------------
# --- 1. FIRST MESSAGE - GREETING ---
# --- 1. FIRST MESSAGE - FOR NEW CUSTOMERS ONLY ---
GREETING_TEXT = (
    "👋 *Welcome to ShopManager!*\n"
    "━━━━━━━━━━━━━━━━━━━━\n"
    "Your smart shop assistant.\n"
    "Track sales, stock & debtors — never lose money again.\n"
    "━━━━━━━━━━━━━━━━━━━━\n"
    "\n"
    "What would you like to do?\n"
    "\n"
    "┌───────────────────┐\n"
    "│  *0*  │  🏪 Create Your Shop  │\n"
    "│  *1*  │  📋 See More Options  │\n"
    "└───────────────────┘\n"
    "\n"
    "👉 Just reply *0* or *1*"
)

WELCOME_NEW_TEXT = GREETING_TEXT

# --- 2. ASK FOR SHOP NAME ---
ASK_SHOP_NAME_TEXT = (
    "🏪 *Let's Create Your Shop*\n"
    "━━━━━━━━━━━━━━━━━━━━\n"
    "\n"
    "What is your shop name?\n"
    "\n"
    "Example: *Ada Provision Store*\n"
    "\n"
    "👉 Just type your shop name now."
)

# --- 3. FULL MENU - AFTER SHOP IS CREATED (NO CREATE SHOP HERE) ---
MENU_TEXT = (
    "📋 *ShopManager Menu*\n"
    "━━━━━━━━━━━━━━━━━━━━\n"
    "\n"
    " *1* ┆ 📦 *ADD STOCK*\n"
    "       Add products to your shop\n"
    "       _Ex: 20 Indomie pack buy 1000 sell 1500_\n"
    "\n"
    " *2* ┆ 💰 *RECORD SALE*\n"
    "       Record what you sold\n"
    "       _Ex: Sold 2 Indomie pack 3000_\n"
    "\n"
    " *4* ┆ 🧾 *CREDIT & DEBTORS*\n"
    "       Sell on credit & track who owes you\n"
    "       _Ex: Mama Ada bought 2 Indomie on credit 3000_\n"
    "       _Ex: Mama Ada paid 2000_\n"
    "       _Ex: Mama Ada paid all_\n"
    "\n"
    " *5* ┆ 📊 *REPORTS*\n"
    "       • *Report* - Today's report\n"
    "       • *Weekly* - Last 7 days\n"
    "       • *Owing* - Who owes you money\n"
    "       • *Stock* - What is remaining / restock\n"
    "\n"
    " *6* ┆ 💳 *SUBSCRIPTION*\n"
    "       • *Trial* - Check your days left\n"
    # "       • Pay - Pay ₦1000 monthly\n"  # COMMENTED OUT FOR NOW
    "\n"
    "━━━━━━━━━━━━━━━━━━━━\n"
    "🎤 *Voice Note:* Just talk, I will understand.\n"
    "👉 Reply *1, 2, 4, 5, 6* or type what you want to do."
)

# --- 4. CONGRATS + FULL MENU TOGETHER ---
SHOP_CREATED_TEXT = (
    "🎉 *Congratulations {shop_name}!*\n"
    "━━━━━━━━━━━━━━━━━━━━\n"
    "✅ Your shop has been created successfully.\n"
    "🎁 You are on *FREE 7 days trial*. Enjoy!\n"
    "━━━━━━━━━━━━━━━━━━━━\n"
    "\n"
)

# --- Keep these, DO NOT DELETE ---
MENU_WORDS = {"menu", "help", "hi", "hello", "hey", "start", "commands", "options"}
REPORT_WORDS = {"report", "today", "daily", "daily report", "today report", "report today"}
WEEKLY_WORDS = {"weekly", "week", "weekly report", "week report"}
OWING_WORDS = {"owing", "debtors", "debtor", "owing list", "who is owing"}
STOCK_WORDS = {"stock", "stock list", "my stock", "inventory", "products"}
PAY_WORDS = {"pay", "payment", "pay now", "subscribe", "renew"}
TRIAL_WORDS = {"trial", "my trial", "status", "subscription"}

ADD_SHOP_RE = re.compile(r"^\s*add\s+shop\b[\s:,\-]*(.*)$", re.IGNORECASE | re.DOTALL)


def command_key(text):
    """Lowercase, no punctuation at the ends, single spaces."""
    s = str(text or "").lower().strip()
    s = re.sub(r"^[^a-z0-9]+|[^a-z0-9]+$", "", s)
    return re.sub(r"\s+", " ", s)


def clean_shop_name(name):
    n = re.sub(r"\s+", " ", str(name or "")).strip()
    n = n.strip(" .,:;!?-\"'")
    return n[:60]


def start_shop(shop_phone, shop_name):
    """Create the shop and return the welcome reply."""
    PENDING_SHOP_NAME.pop(shop_phone, None)
    try:
        create_shop(shop_phone, shop_name)
    except Exception as exc:
        logger.error("create_shop failed: %s", exc)
        if get_shop(shop_phone):
            return "Your shop is already set up. Type Menu to see what you can do."
        return "Sorry, I could not save your shop now. Please try again."
    return (
        "Saved [OK] Your shop is ready. You have FREE 7 days trial.\n"
        "Shop: " + shop_name + "\n"
        "Type Menu to see what you can do."
    )


def handle_pay_command(shop_phone):
    result = create_paystack_payment_link(shop_phone)
    if not result.get("ok"):
        logger.error("Pay command failed: %s", result.get("error"))
        return "Sorry, I could not create your payment link now. Please try again in a minute."
    return (
        "Click to pay " + naira(SUBSCRIPTION_PRICE_NAIRA) + " monthly:\n"
        + result["url"] + "\n"
        "After payment, your account will activate automatically."
    )


def reply_add_stock(data):
    res = add_stock(
        data["shop_phone"], data["product"], data["qty"],
        data["buy_price"], data["sell_price"],
    )
    if not res.get("ok"):
        return res.get("error") or "Could not add stock."
    word = "New product created" if res.get("new") else "Stock updated"
    return (
        "[OK] " + word + ": " + title_name(res["product"]) + "\n"
        "Added: " + str(res["qty_added"]) + "\n"
        "Now in stock: " + str(res["now_qty"]) + "\n"
        "Buy " + naira(res["buy"]) + " | Sell " + naira(res["sell"])
    )


def low_stock_warning(left):
    if left <= LOW_STOCK_LEVEL:
        return "\nLow stock: only " + str(left) + " left."
    return ""


def reply_cash_sale(shop_phone, data):
    sale = do_sale(
        shop_phone, data["product"], data["qty"], data["amount"],
        data["per_unit"], "cash", data["customer"],
    )
    if not sale.get("ok"):
        return sale.get("error") or "Could not record the sale."
    return (
        "[OK] Sold " + str(sale["qty"]) + " " + title_name(sale["product"])
        + " for " + naira(sale["total"]) + "\n"
        "Profit: " + naira(sale["profit"]) + "\n"
        "Left in stock: " + str(sale["left"]) + low_stock_warning(sale["left"])
    )


def reply_credit_sale(shop_phone, data):
    sale = do_sale(
        shop_phone, data["product"], data["qty"], data["amount"],
        data["per_unit"], "credit", data["customer"],
    )
    if not sale.get("ok"):
        return sale.get("error") or "Could not record the sale."

    debt = add_debt(shop_phone, data["customer"], sale["total"])
    if not debt.get("ok"):
        undo_sale(shop_phone, sale)
        return "Could not save the debt, so the sale was cancelled. Please try again."

    return (
        "[OK] Credit sale saved\n"
        + debt["customer"] + " took " + str(sale["qty"]) + " "
        + title_name(sale["product"]) + " = " + naira(sale["total"]) + "\n"
        + debt["customer"] + " now owes you " + naira(debt["total_owing"]) + "\n"
        "Left in stock: " + str(sale["left"]) + low_stock_warning(sale["left"])
    )


def reply_debtor_payment(shop_phone, data):
    typed = title_name(data["name"])
    res = record_debtor_payment(
        shop_phone, data["name"], data["amount"], data["paid_all"]
    )
    status = res.get("status")

    if status == "not_found":
        return typed + " is not owing you. Type Owing to see list."

    if status == "ambiguous":
        names = []
        for row in res.get("matches", [])[:6]:
            names.append(
                str(row.get("customer_name")) + " (" + naira(row.get("amount_owing")) + ")"
            )
        return (
            "I found more than one debtor like " + typed + ": "
            + ", ".join(names) + ".\n"
            "Please type the full name, for example: "
            + str(res["matches"][0].get("customer_name")) + " paid 5000"
        )

    if status != "ok":
        return res.get("error") or "Could not save the payment. Please try again."

    who = str(res["customer"])
    paid = res["paid"]

    if res["cleared"]:
        text = (
            "Received! " + who + " paid " + naira(paid) + " in full. "
            "Her debt is now fully cleared. Balance N0. Well done!"
        )
        if res["overpayment"] > 0:
            text += (
                "\n" + "She was owing only " + naira(res["owed_before"])
                + ", so balance is now N0. Overpayment " + naira(res["overpayment"]) + "."
            )
        return text

    return (
        "Received! " + who + " paid " + naira(paid) + ". "
        "Her remaining debt is " + naira(res["balance"]) + ". Thank you."
    )


def process_message(shop_phone, text):
    """The brain. Takes one message, returns the reply text.
    Order: shop setup, trial check, commands, parsers."""
    raw = str(text or "").strip()
    if not raw:
        return ""

    key = command_key(raw)
    shop = get_shop(shop_phone)
    add_shop_match = ADD_SHOP_RE.match(raw)

    # --- NEW: 0 and 1 menu ---
        # --- NEW: 0 and 1 menu - CORRECT FLOW ---
    if key == "0":
        if shop:
            return MENU_TEXT
        return ASK_SHOP_NAME_TEXT

    if key == "1":
        # If no shop, show greeting options? No - show full menu preview
        # But if they have shop, show full menu
        return MENU_TEXT

    # If user says Hi / Menu
    if key in MENU_WORDS:
        if shop:
            return MENU_TEXT  # Already has shop -> Full menu, NO 0 again
        return GREETING_TEXT  # No shop yet -> Greeting with 0 and 1

    # If user has NO shop yet, treat typed name as shop name
    if not shop and not add_shop_match:
        if key not in MENU_WORDS and key not in REPORT_WORDS and key not in WEEKLY_WORDS and key not in OWING_WORDS and key not in STOCK_WORDS and key not in TRIAL_WORDS and key not in PAY_WORDS:
            if len(raw) >= 2 and not raw.isdigit():
                add_shop_match = ADD_SHOP_RE.match(f"Add Shop {raw}")
    # --- END NEW ---

    # ---------- Phone has no shop yet ----------
    if shop is None:
        if add_shop_match:
            name = clean_shop_name(add_shop_match.group(1))
            if not name:
                PENDING_SHOP_NAME[shop_phone] = time.time()
                return "What is your shop name?"
            return start_shop(shop_phone, name)

        asked_at = PENDING_SHOP_NAME.get(shop_phone)
        if asked_at and (time.time() - asked_at) < PENDING_TTL_SECONDS:
            if key in MENU_WORDS:
                return MENU_TEXT
            name = clean_shop_name(raw)
            if not name:
                return "What is your shop name?"
            return start_shop(shop_phone, name)

        if key in MENU_WORDS:
            return MENU_TEXT
        return WELCOME_NEW_TEXT

    # ---------- Shop exists: Add Shop again = rename ----------
    if add_shop_match:
        name = clean_shop_name(add_shop_match.group(1))
        if not name:
            return (
                "Your shop is already set up: " + str(shop.get("shop_name"))
                + ".\nTo change the name type: Add Shop NEW NAME"
            )
        try:
            q_update("shops", shop_phone, {"shop_name": name}).execute()
        except Exception as exc:
            logger.error("shop rename failed: %s", exc)
            return "Sorry, I could not change the shop name now."
        return "[OK] Shop name changed to " + name + "."

    # ---------- Trial / payment check on EVERY message ----------
    if not shop_has_access(shop):
        if key in PAY_WORDS:
            return handle_pay_command(shop_phone)
        if key in MENU_WORDS:
            return MENU_TEXT
        if key in TRIAL_WORDS:
            return trial_status_text(shop)
        return (
            "Your free trial ended. Pay " + naira(SUBSCRIPTION_PRICE_NAIRA)
            + " monthly to continue. Type Pay to get payment link."
        )

    # ---------- Simple commands ----------
    if key in MENU_WORDS:
        return MENU_TEXT
    if key in PAY_WORDS:
        return handle_pay_command(shop_phone)
    if key in TRIAL_WORDS:
        return trial_status_text(shop)
    if key in REPORT_WORDS:
        return build_daily_report(shop_phone)
    if key in WEEKLY_WORDS:
        return build_weekly_report(shop_phone)
    if key in OWING_WORDS:
        return build_owing_list(shop_phone)
    if key in STOCK_WORDS:
        return build_stock_list(shop_phone)

    # ---------- Parsers (order matters) ----------
    stock = parse_add_stock(raw)
    if stock:
        stock["shop_phone"] = shop_phone
        return reply_add_stock(stock)

    credit = parse_credit(raw)
    if credit:
        return reply_credit_sale(shop_phone, credit)

    cash = parse_cash_sale(raw)
    if cash:
        return reply_cash_sale(shop_phone, cash)

    payment = parse_payment(raw)
    if payment:
        return reply_debtor_payment(shop_phone, payment)

    return (
        "Sorry, I did not understand that.\n"
        "Try: Sold 2 Indomie\n"
        "Or type Menu to see all commands."
    )


def handle_text(shop_phone, text):
    """Entry point for typed text AND voice note transcripts.
    Runs the brain, sends the reply on WhatsApp (send_whatsapp_message
    is defined in Part C) and also returns the reply text."""
    try:
        reply = process_message(shop_phone, text)
    except Exception as exc:
        logger.exception("handle_text crashed: %s", exc)
        reply = "Sorry, something went wrong. Please try again."
    if reply:
        send_whatsapp_message(shop_phone, reply)
    return reply


# =====================================================================
# END OF PART B (continue with Part C directly below this line)
# =====================================================================
# =====================================================================
# PART C: WhatsApp (Evolution API), voice notes (Groq), Paystack
# webhook, admin dashboard, scheduler, main run
# =====================================================================

import threading

VOICE_FAIL_TEXT = (
    "Sorry, I didn't hear you well. Please type it like: Sold 2 Indomie"
)
UNSUPPORTED_TEXT = "Please send text or voice note only."

# Message types we answer with "text or voice only"
UNSUPPORTED_KEYS = (
    "imageMessage", "videoMessage", "stickerMessage", "documentMessage",
    "contactMessage", "contactsArrayMessage", "locationMessage",
    "liveLocationMessage",
)

# Remember recent WhatsApp message ids so a retry is not processed twice
SEEN_MESSAGE_IDS = {}
SEEN_LOCK = threading.Lock()
SEEN_TTL_SECONDS = 600

# Only one "send to all shops" run at a time
REPORT_LOCK = threading.Lock()


def run_in_background(func, *args):
    """Run func(*args) in a thread so the webhook can answer 200 fast."""
    def runner():
        try:
            func(*args)
        except Exception as exc:
            logger.exception("Background task failed: %s", exc)

    worker = threading.Thread(target=runner, daemon=True)
    worker.start()
    return worker


def already_seen(message_id):
    """True if this WhatsApp message id was handled in the last 10 minutes."""
    if not message_id:
        return False
    now = time.time()
    with SEEN_LOCK:
        old = [k for k, t in SEEN_MESSAGE_IDS.items() if now - t > SEEN_TTL_SECONDS]
        for k in old:
            SEEN_MESSAGE_IDS.pop(k, None)
        if message_id in SEEN_MESSAGE_IDS:
            return True
        SEEN_MESSAGE_IDS[message_id] = now
    return False


def safe_equal(a, b):
    """Constant time string compare that never crashes on odd characters."""
    try:
        return hmac.compare_digest(
            str(a or "").encode("utf-8"), str(b or "").encode("utf-8")
        )
    except Exception:
        return False


def html_escape(value):
    s = str(value if value is not None else "")
    s = s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return s.replace('"', "&quot;").replace("'", "&#39;")


# ---------------------------------------------------------------------
# EVOLUTION API: SEND A WHATSAPP MESSAGE
# ---------------------------------------------------------------------
def evolution_headers():
    return {"apikey": EVOLUTION_API_KEY, "Content-Type": "application/json"}


def send_whatsapp_message(to, text):
    """Send plain text through Evolution API.
    'to' can be +2348031112222 or 2348031112222. Returns True or False."""
    if not EVOLUTION_API_URL or not EVOLUTION_API_KEY:
        logger.error("Evolution API is not configured")
        return False
    number = phone_for_evolution(to)
    if not number or not text:
        return False

    url = EVOLUTION_API_URL + "/message/sendText/" + EVOLUTION_INSTANCE
    body = {"number": number, "text": str(text)}

    for attempt in range(2):
        try:
            resp = requests.post(
                url, headers=evolution_headers(), json=body, timeout=30
            )
            if resp.status_code in (200, 201):
                return True
            logger.error(
                "Evolution send failed (%s): %s", resp.status_code, resp.text[:300]
            )
        except Exception as exc:
            logger.error("Evolution send error: %s", exc)
        time.sleep(1)
    return False


# ---------------------------------------------------------------------
# VOICE NOTES: DOWNLOAD AUDIO AND TRANSCRIBE WITH GROQ WHISPER
# ---------------------------------------------------------------------
def decode_base64_audio(value):
    """Turn a base64 string (or data URL) into bytes. None if bad."""
    if not value or not isinstance(value, str):
        return None
    s = value.strip()
    if s.startswith("data:") and "," in s:
        s = s.split(",", 1)[1]
    try:
        raw = base64.b64decode(s, validate=False)
    except Exception:
        return None
    return raw if raw else None


def get_voice_bytes(data, message):
    """Get the voice note audio. Tries, in order:
    1. base64 audio that Evolution put inside the webhook
    2. Evolution media endpoint (it decrypts the audio for us)
    3. the raw audio url (often encrypted, last resort)"""
    outer = data.get("message") if isinstance(data.get("message"), dict) else {}
    audio_part = message.get("audioMessage") if isinstance(message, dict) else None
    if not isinstance(audio_part, dict):
        audio_part = {}

    # 1. base64 inside the webhook
    for candidate in (
        outer.get("base64"),
        message.get("base64") if isinstance(message, dict) else None,
        data.get("base64"),
        audio_part.get("base64"),
    ):
        audio = decode_base64_audio(candidate)
        if audio:
            return audio

    # 2. ask Evolution to download and decrypt it
    key = data.get("key")
    if EVOLUTION_API_URL and EVOLUTION_API_KEY and isinstance(key, dict) and key.get("id"):
        try:
            resp = requests.post(
                EVOLUTION_API_URL + "/chat/getBase64FromMediaMessage/" + EVOLUTION_INSTANCE,
                headers=evolution_headers(),
                json={"message": {"key": key}, "convertToMp4": False},
                timeout=60,
            )
            if resp.status_code in (200, 201):
                body = resp.json()
                if isinstance(body, dict):
                    audio = decode_base64_audio(body.get("base64"))
                    if audio:
                        return audio
            else:
                logger.error(
                    "Evolution media download failed (%s): %s",
                    resp.status_code, resp.text[:200],
                )
        except Exception as exc:
            logger.error("Evolution media download error: %s", exc)

    # 3. raw url
    url = audio_part.get("url")
    if url and str(url).startswith("http"):
        try:
            resp = requests.get(url, timeout=60)
            if resp.status_code == 200 and resp.content:
                return resp.content
            logger.error("Raw audio download failed (%s)", resp.status_code)
        except Exception as exc:
            logger.error("Raw audio download error: %s", exc)

    return None


def transcribe_audio(audio_bytes):
    """Send audio to Groq Whisper. Returns the text, or '' on failure."""
    if not audio_bytes:
        return ""
    if not GROQ_API_KEY:
        logger.error("GROQ_API_KEY is not set")
        return ""
    try:
        client = Groq(api_key=os.getenv("GROQ_API_KEY"))
        transcription = client.audio.transcriptions.create(
            file=("voice.ogg", audio_bytes),
            model="whisper-large-v3",
            response_format="text",
        )
    except Exception as exc:
        logger.error("Groq transcription failed: %s", exc)
        return ""

    if isinstance(transcription, str):
        text = transcription
    else:
        text = str(getattr(transcription, "text", "") or "")
    return text.strip()


def handle_voice(shop_phone, data, message):
    """Voice note -> text -> the SAME handle_text() as typed messages."""
    audio = get_voice_bytes(data, message)
    transcript = transcribe_audio(audio) if audio else ""
    if not transcript:
        send_whatsapp_message(shop_phone, VOICE_FAIL_TEXT)
        return
    send_whatsapp_message(shop_phone, 'I heard: "' + transcript + '"')
    handle_text(shop_phone, transcript)


# ---------------------------------------------------------------------
# EVOLUTION API: RECEIVE MESSAGES
# ---------------------------------------------------------------------
def unwrap_message(message):
    """Some messages are wrapped (disappearing chats, view once, edits).
    Return the inner message dictionary."""
    msg = message if isinstance(message, dict) else {}
    wrappers = (
        "ephemeralMessage", "viewOnceMessage", "viewOnceMessageV2",
        "documentWithCaptionMessage", "editedMessage",
    )
    for _ in range(5):
        moved = False
        for name in wrappers:
            part = msg.get(name)
            if isinstance(part, dict) and isinstance(part.get("message"), dict):
                msg = part["message"]
                moved = True
                break
        if not moved:
            break
    return msg


def extract_text(message):
    """Typed text from conversation or extendedTextMessage."""
    text = message.get("conversation")
    if isinstance(text, str) and text.strip():
        return text.strip()
    extended = message.get("extendedTextMessage")
    if isinstance(extended, dict):
        text = extended.get("text")
        if isinstance(text, str) and text.strip():
            return text.strip()
    return ""


def handle_incoming_message(data):
    """Process ONE messages.upsert item. Runs in a background thread."""
    if not isinstance(data, dict):
        return
    key = data.get("key")
    if not isinstance(key, dict):
        return
    if key.get("fromMe"):
        return

    jid = str(key.get("remoteJid") or "")
    if "@g.us" in jid or "broadcast" in jid:
        return
    if jid.endswith("@lid"):
        alt = key.get("remoteJidAlt") or data.get("senderPn") or ""
        if not alt:
            logger.warning("Message from hidden id with no phone number, ignored")
            return
        jid = str(alt)

    shop_phone = normalize_phone(jid)
    if not shop_phone:
        return

    if already_seen(key.get("id")):
        return

    message = unwrap_message(data.get("message"))

    text = extract_text(message)
    if text:
        handle_text(shop_phone, text)
        return

    if "audioMessage" in message or message.get("ptt"):
        handle_voice(shop_phone, data, message)
        return

    for name in UNSUPPORTED_KEYS:
        if name in message:
            send_whatsapp_message(shop_phone, UNSUPPORTED_TEXT)
            return
    # Anything else (reactions, protocol messages, receipts) is ignored


@app.route("/", methods=["GET"])
def home():
    return "ShopManager OK", 200


@app.route("/webhook/evolution", methods=["GET", "POST"])
@app.route("/webhook/evolution/<path:subpath>", methods=["POST"])
def evolution_webhook(subpath=None):
    """Evolution API sends every WhatsApp event here."""
    if request.method == "GET":
        return "Evolution Webhook OK", 200

    try:
        payload = request.get_json(force=True, silent=True) or {}
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        return "OK", 200

    event = str(payload.get("event") or "").lower().replace("_", ".")
    if event != "messages.upsert":
        return "OK", 200

    data = payload.get("data")
    items = data if isinstance(data, list) else [data]
    for item in items:
        if isinstance(item, dict):
            run_in_background(handle_incoming_message, item)
    return "OK", 200


@app.route("/evolution-status", methods=["GET"])
def evolution_status():
    """Is the WhatsApp number connected to Evolution?"""
    if not EVOLUTION_API_URL or not EVOLUTION_API_KEY:
        return jsonify({"connected": False, "state": "not configured"}), 500
    try:
        resp = requests.get(
            EVOLUTION_API_URL + "/instance/connectionState/" + EVOLUTION_INSTANCE,
            headers={"apikey": EVOLUTION_API_KEY},
            timeout=20,
        )
        body = resp.json()
    except Exception as exc:
        logger.error("evolution-status failed: %s", exc)
        return jsonify({"connected": False, "state": "unreachable"}), 502

    state = None
    if isinstance(body, dict):
        inner = body.get("instance")
        if isinstance(inner, dict):
            state = inner.get("state")
        if not state:
            state = body.get("state")
    state = state or "unknown"
    return jsonify({
        "connected": state == "open",
        "state": state,
        "instance": EVOLUTION_INSTANCE,
    })


# ---------------------------------------------------------------------
# PAYSTACK: ACTIVATE A SHOP AFTER PAYMENT
# ---------------------------------------------------------------------
def process_successful_payment(reference):
    """Verify with Paystack, mark the payment as success, activate the
    shop for 30 days (added on top of any paid time still left), and
    tell the shop on WhatsApp. Safe to run twice for the same reference.
    Returns True if the payment is (now) fully processed."""
    info = verify_paystack_transaction(reference)
    if not info.get("ok"):
        logger.warning(
            "Payment %s not successful: %s", reference,
            info.get("error") or info.get("status"),
        )
        return False
    if info.get("amount_kobo", 0) < SUBSCRIPTION_PRICE_KOBO:
        logger.error("Payment %s amount too small: %s", reference, info.get("amount_kobo"))
        return False

    # Find the payment row we created when the shop typed Pay
    rows = []
    try:
        res = (
            get_db().table("payments").select("*")
            .eq("paystack_ref", reference).limit(1).execute()
        )
        rows = res.data or []
    except Exception as exc:
        logger.error("Payment lookup failed: %s", exc)

    shop_phone = ""
    if rows:
        shop_phone = str(rows[0].get("shop_phone") or "")
        if rows[0].get("status") == "success":
            return True
    if not shop_phone and info.get("shop_phone"):
        shop_phone = normalize_phone(info.get("shop_phone"))
    if not shop_phone:
        logger.error("Payment %s has no shop_phone", reference)
        return False

    shop = get_shop(shop_phone)
    if not shop:
        logger.error("Payment %s is for an unknown shop %s", reference, shop_phone)
        return False

    paid_at = info.get("paid_at") or now_iso()

    # Claim this payment so a retry or the callback cannot add days twice
    claimed = False
    try:
        if rows:
            res = (
                q_update(
                    "payments", shop_phone,
                    {"status": "success", "paid_at": paid_at},
                )
                .eq("paystack_ref", reference)
                .neq("status", "success")
                .execute()
            )
            claimed = bool(res.data)
        else:
            q_insert(
                "payments", shop_phone,
                {
                    "paystack_ref": reference,
                    "amount": SUBSCRIPTION_PRICE_NAIRA,
                    "status": "success",
                    "created_at": now_iso(),
                    "paid_at": paid_at,
                },
            ).execute()
            claimed = True
    except Exception as exc:
        logger.warning("Could not claim payment %s: %s", reference, exc)
        claimed = False
    if not claimed:
        return True

    # Activate the shop
    now = now_utc()
    base = now
    current = parse_ts(shop.get("subscription_expiry"))
    if current and current > now:
        base = current
    new_expiry = base + timedelta(days=SUBSCRIPTION_DAYS)

    values = {"is_paid": True, "subscription_expiry": new_expiry.isoformat()}
    if info.get("customer_code"):
        values["paystack_customer_code"] = info.get("customer_code")

    try:
        q_update("shops", shop_phone, values).execute()
    except Exception as exc:
        logger.error("Could not activate shop %s: %s", shop_phone, exc)
        try:
            q_update("payments", shop_phone, {"status": "pending"}).eq(
                "paystack_ref", reference
            ).execute()
        except Exception as exc2:
            logger.error("Could not reopen payment %s: %s", reference, exc2)
        return False

    send_whatsapp_message(
        shop_phone,
        "Payment received! Your ShopManager is active for "
        + str(SUBSCRIPTION_DAYS) + " days. Thank you!\n"
        "Active until: " + fmt_date(new_expiry),
    )
    return True


@app.route("/paystack-webhook", methods=["POST"])
def paystack_webhook():
    """Paystack calls this after every event. We check the signature,
    answer 200 fast, and do the real work in the background."""
    raw = request.get_data()
    signature = request.headers.get("x-paystack-signature", "")

    if not PAYSTACK_SECRET_KEY:
        return "Not configured", 500

    expected = hmac.new(
        PAYSTACK_SECRET_KEY.encode("utf-8"), raw, hashlib.sha512
    ).hexdigest()
    if not safe_equal(expected, signature):
        logger.warning("Paystack webhook with a bad signature")
        return "Invalid signature", 401

    try:
        payload = json.loads(raw.decode("utf-8"))
    except Exception:
        return "OK", 200
    if not isinstance(payload, dict):
        return "OK", 200

    if payload.get("event") == "charge.success":
        body = payload.get("data") or {}
        reference = body.get("reference") if isinstance(body, dict) else None
        if reference:
            run_in_background(process_successful_payment, reference)
    return "OK", 200


@app.route("/paystack-callback", methods=["GET"])
def paystack_callback():
    """The page the customer sees after paying."""
    reference = request.args.get("reference") or request.args.get("trxref")
    if reference:
        # Backup in case the webhook is slow. It is safe to run twice.
        run_in_background(process_successful_payment, reference)

    page = (
        "<!DOCTYPE html><html><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
        "<title>Payment</title>"
        "<style>body{font-family:Arial,sans-serif;text-align:center;"
        "padding:60px 20px;background:#f4f7f5;color:#1a1a1a}"
        ".box{max-width:420px;margin:auto;background:#fff;padding:30px;"
        "border-radius:12px;box-shadow:0 2px 10px rgba(0,0,0,.1)}"
        "h1{color:#1b8a3b;font-size:24px}</style></head><body>"
        "<div class=\"box\"><h1>Payment successful!</h1>"
        "<p>Go back to WhatsApp, your shop will activate in 1 minute.</p>"
        "</div></body></html>"
    )
    return Response(page, mimetype="text/html")


# ---------------------------------------------------------------------
# SEND REPORTS TO ALL SHOPS
# ---------------------------------------------------------------------
def list_all_shops():
    return fetch_rows(
        lambda: get_db().table("shops").select("*").order("shop_phone")
    )


def _send_reports_to_all(builder, label):
    """Send a report to every shop that is paid or on an active trial."""
    summary = {"sent": 0, "failed": 0, "skipped": 0, "busy": False}
    if not REPORT_LOCK.acquire(blocking=False):
        summary["busy"] = True
        logger.warning("%s reports: another run is still going", label)
        return summary
    try:
        try:
            shops = list_all_shops()
        except Exception as exc:
            logger.error("%s reports: could not read shops: %s", label, exc)
            return summary

        for shop in shops:
            shop_phone = shop.get("shop_phone")
            if not shop_phone:
                continue
            if not shop_has_access(shop):
                summary["skipped"] += 1
                continue
            try:
                text = builder(shop_phone)
                if send_whatsapp_message(shop_phone, text):
                    summary["sent"] += 1
                else:
                    summary["failed"] += 1
            except Exception as exc:
                logger.error("%s report for %s failed: %s", label, shop_phone, exc)
                summary["failed"] += 1
            time.sleep(1.5)  # go slowly so WhatsApp does not flag the number
    finally:
        REPORT_LOCK.release()

    logger.info("%s reports done: %s", label, summary)
    return summary


def send_daily_report_to_all_shops():
    return _send_reports_to_all(build_daily_report, "Daily")


def send_weekly_report_to_all_shops():
    return _send_reports_to_all(build_weekly_report, "Weekly")


# ---------------------------------------------------------------------
# ADMIN DASHBOARD
# ---------------------------------------------------------------------
def is_admin():
    """Admin password in ?password=, in the form, or in X-Admin-Password."""
    if not ADMIN_PASSWORD:
        return False
    supplied = request.values.get("password") or request.headers.get("X-Admin-Password") or ""
    return safe_equal(supplied, ADMIN_PASSWORD)


def is_admin_or_cron():
    """The send buttons accept the admin password or the CRON_SECRET."""
    if is_admin():
        return True
    if not CRON_SECRET:
        return False
    supplied = (
        request.values.get("secret")
        or request.headers.get("X-Cron-Secret")
        or request.values.get("password")
        or ""
    )
    return safe_equal(supplied, CRON_SECRET)


def get_admin_stats():
    """Numbers for the dashboard (all shops together)."""
    stats = {
        "total": 0, "trial": 0, "expired": 0, "paid": 0,
        "sales_today": 0, "owing": 0,
    }
    try:
        shops = list_all_shops()
        stats["total"] = len(shops)
        for shop in shops:
            status = get_access_status(shop)
            if status == "paid":
                stats["paid"] += 1
            elif status == "trial":
                stats["trial"] += 1
            else:
                stats["expired"] += 1
    except Exception as exc:
        logger.error("admin stats shops failed: %s", exc)

    try:
        today_str = today_lagos_str()
        sales = fetch_rows(
            lambda: get_db().table("sales").select("total_amount")
            .eq("sale_date", today_str).order("id")
        )
        stats["sales_today"] = sum(safe_int(s.get("total_amount")) for s in sales)
    except Exception as exc:
        logger.error("admin stats sales failed: %s", exc)

    try:
        debts = fetch_rows(
            lambda: get_db().table("debtors").select("amount_owing")
            .gt("amount_owing", 0).order("id")
        )
        stats["owing"] = sum(safe_int(d.get("amount_owing")) for d in debts)
    except Exception as exc:
        logger.error("admin stats owing failed: %s", exc)

    return stats


def build_admin_page(password, notice=""):
    stats = get_admin_stats()
    pw = html_escape(password)

    cards = [
        ("Total shops", str(stats["total"])),
        ("Shops on trial", str(stats["trial"])),
        ("Shops expired", str(stats["expired"])),
        ("Shops paid", str(stats["paid"])),
        ("Total sales today", naira(stats["sales_today"])),
        ("Total owing (all shops)", naira(stats["owing"])),
    ]

    parts = []
    parts.append(
        "<!DOCTYPE html><html><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
        "<title>ShopManager Admin</title>"
        "<style>"
        "body{font-family:Arial,sans-serif;background:#f4f7f5;color:#1a1a1a;"
        "margin:0;padding:20px}"
        "h1{font-size:24px;margin:0 0 6px 0}"
        ".sub{color:#666;margin-bottom:20px}"
        ".grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));"
        "gap:12px;margin-bottom:24px}"
        ".card{background:#fff;padding:16px;border-radius:10px;"
        "box-shadow:0 1px 6px rgba(0,0,0,.1)}"
        ".label{font-size:13px;color:#666}"
        ".value{font-size:26px;font-weight:bold;margin-top:6px}"
        ".notice{background:#e6f6ea;border:1px solid #1b8a3b;padding:12px;"
        "border-radius:8px;margin-bottom:20px}"
        "form{display:inline-block;margin-right:10px;margin-bottom:10px}"
        "button{background:#1b8a3b;color:#fff;border:0;padding:14px 22px;"
        "font-size:16px;border-radius:8px;cursor:pointer}"
        "button:hover{background:#146b2d}"
        ".note{color:#666;font-size:13px;margin-top:20px}"
        "</style></head><body>"
    )
    parts.append("<h1>ShopManager Admin</h1>")
    parts.append("<div class=\"sub\">Today: " + html_escape(today_lagos().strftime("%d %b %Y")) + " (Lagos time)</div>")
    if notice:
        parts.append("<div class=\"notice\">" + html_escape(notice) + "</div>")

    parts.append("<div class=\"grid\">")
    for label, value in cards:
        parts.append(
            "<div class=\"card\"><div class=\"label\">" + html_escape(label)
            + "</div><div class=\"value\">" + html_escape(value) + "</div></div>"
        )
    parts.append("</div>")

    parts.append(
        "<form method=\"post\" action=\"/admin/send-daily\">"
        "<input type=\"hidden\" name=\"password\" value=\"" + pw + "\">"
        "<button type=\"submit\">Send Daily Reports Now</button></form>"
    )
    parts.append(
        "<form method=\"post\" action=\"/admin/send-weekly\">"
        "<input type=\"hidden\" name=\"password\" value=\"" + pw + "\">"
        "<button type=\"submit\">Send Weekly Reports Now</button></form>"
    )
    parts.append(
        "<div class=\"note\">Reports go to every shop that is paid or on an "
        "active trial. Sending runs in the background and takes about 1.5 "
        "seconds per shop. Keep Render awake by pinging /admin/ping every "
        "10 minutes with cron-job.org.</div>"
    )
    parts.append("</body></html>")
    return "".join(parts)


@app.route("/admin", methods=["GET"])
def admin_dashboard():
    if not is_admin():
        return Response("Forbidden", status=403, mimetype="text/plain")
    return Response(
        build_admin_page(request.values.get("password") or ""),
        mimetype="text/html",
    )


@app.route("/admin/send-daily", methods=["POST"])
def admin_send_daily():
    if not is_admin_or_cron():
        return Response("Forbidden", status=403, mimetype="text/plain")
    run_in_background(send_daily_report_to_all_shops)
    notice = "Daily reports started. They are being sent in the background."
    if is_admin():
        return Response(
            build_admin_page(request.values.get("password") or "", notice),
            mimetype="text/html",
        )
    return Response("OK - daily reports started", mimetype="text/plain")


@app.route("/admin/send-weekly", methods=["POST"])
def admin_send_weekly():
    if not is_admin_or_cron():
        return Response("Forbidden", status=403, mimetype="text/plain")
    run_in_background(send_weekly_report_to_all_shops)
    notice = "Weekly reports started. They are being sent in the background."
    if is_admin():
        return Response(
            build_admin_page(request.values.get("password") or "", notice),
            mimetype="text/html",
        )
    return Response("OK - weekly reports started", mimetype="text/plain")


@app.route("/admin/ping", methods=["GET"])
def admin_ping():
    """Ping this with cron-job.org every 10 minutes to keep Render awake."""
    return Response("OK", mimetype="text/plain")


# ---------------------------------------------------------------------
# SCHEDULER: 8pm daily report (Africa/Lagos)
# The admin button is the backup when Render was asleep at 8pm.
# ---------------------------------------------------------------------
_scheduler = None


def scheduled_daily_job():
    logger.info("Scheduler: sending daily reports")
    send_daily_report_to_all_shops()


def start_scheduler():
    global _scheduler
    if _scheduler is not None:
        return
    try:
        scheduler = BackgroundScheduler(timezone=LAGOS_TZ)
        scheduler.add_job(
            scheduled_daily_job,
            "cron",
            hour=20,
            minute=0,
            id="daily_reports",
            misfire_grace_time=3600,
            coalesce=True,
            replace_existing=True,
        )
        scheduler.start()
        _scheduler = scheduler
        logger.info("Scheduler started: daily reports at 20:00 Africa/Lagos")
    except Exception as exc:
        logger.error("Scheduler could not start: %s", exc)


# Start the scheduler when the app loads (also works under gunicorn
# with --workers 1, which is what the README tells you to use).
start_scheduler()


# ---------------------------------------------------------------------
# MAIN RUN (local testing; on Render gunicorn runs app:app)
# ---------------------------------------------------------------------
if __name__ == "__main__":
    port = safe_int(os.getenv("PORT", "5000"), 5000)
    app.run(host="0.0.0.0", port=port, debug=False, use_reloader=False)


# =====================================================================
# END OF PART C - END OF app.py
# =====================================================================
