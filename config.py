"""TallyPoint configuration.

Every business-specific value lives here and can be overridden from the
environment (or a .env file), so the same code runs for any business.
"""
import os

from dotenv import load_dotenv

load_dotenv()


def _list(name, default):
    raw = os.environ.get(name, "").strip()
    return [item.strip() for item in raw.split(",") if item.strip()] if raw else default


# Branding
BUSINESS_NAME = os.environ.get("BUSINESS_NAME", "TallyPoint")
BUSINESS_COLOR = os.environ.get("BUSINESS_COLOR", "#4CAF50")

# Storage
DATABASE = os.environ.get("DATABASE_PATH", "tallypoint.db")

# Stock categories: the app tracks a fixed number of slots (one column pair per
# slot in the database). The defaults suit an imported-grocery distributor;
# rename them to fit any business: product groups, storage zones, warehouses, vans...
NUM_ASSETS = 15
_DEFAULT_CATEGORIES = [
    "Rice & Grains", "Flour & Atta", "Lentils & Pulses", "Spices & Masalas", "Cooking Oils & Ghee",
    "Sauces & Pickles", "Snacks", "Sweets", "Tea & Coffee", "Beverages",
    "Canned Goods", "Frozen Foods", "Dairy", "Household", "Miscellaneous",
]
_categories = _list("STOCK_CATEGORIES", _DEFAULT_CATEGORIES)
_categories = (_categories + [f"Category {i}" for i in range(1, NUM_ASSETS + 1)])[:NUM_ASSETS]
ASSET_NAMES = {i: name for i, name in enumerate(_categories, start=1)}

# Payment channels are fixed (the Money tab reconciles one account per
# channel); promotional rates per channel are configurable, e.g.
#   PROMO_RATES="Cash:0.05,Card:0"
PAYMENT_METHODS = ["Cash", "Card", "Bank Transfer", "Mobile Wallet"]
PROMO_RATES = {method: 0.0 for method in PAYMENT_METHODS}
for pair in _list("PROMO_RATES", []):
    method, _, rate = pair.partition(":")
    if method.strip() in PROMO_RATES and rate.strip():
        PROMO_RATES[method.strip()] = float(rate)

# Customer segments: a customer is "VIP" once their lifetime purchases reach
# this amount and they have bought within the last 14 days.
VIP_MIN_SALES = float(os.environ.get("VIP_MIN_SALES", "10000"))

# Time zones: the business's own zone, plus an optional second zone for
# remote staff (e.g. an offshore back office). Times are shown in both.
BUSINESS_TIMEZONE = os.environ.get("BUSINESS_TIMEZONE", "UTC")
BUSINESS_TIMEZONE_LABEL = os.environ.get("BUSINESS_TIMEZONE_LABEL", "Local")
SECONDARY_TIMEZONE = os.environ.get("SECONDARY_TIMEZONE", "").strip()
SECONDARY_TIMEZONE_LABEL = os.environ.get("SECONDARY_TIMEZONE_LABEL", "Remote")

# Server
HOST = os.environ.get("HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT", "5001"))
DEBUG = os.environ.get("FLASK_DEBUG", "0") == "1"
