# TallyPoint

**Stock and cash reconciliation for grocery importers and wholesale distributors.**

TallyPoint is in daily use at an import and distribution business that brings grocery products in from overseas suppliers and supplies them to local shops, restaurants and caterers. It is built around how that business actually runs: shipments arrive, stock is counted shift by shift, staff sell on to local customers, and the owner needs to know every day that the stock and the money still add up.

Every shift starts with a count and ends with a count. In between, TallyPoint records what came in (shipments, returns) and what went out (sales, promotions, refunds), then tells you whether the stock and the cash match, and exactly where they don't.

## The problem

A distributor's warehouse never stands still. Containers and pallets arrive from overseas, orders go out to dozens of local shops every day, customers pay by cash, card, bank transfer or mobile wallet, and several staff members handle stock across the day. Small gaps add up fast: a shipment that wasn't logged, an order rung up wrong, a refund with no return, cartons that quietly disappear.

Accounting software tells you what you *should* have at month end. TallyPoint tells you **the same day, shift by shift, who was on duty when the numbers stopped matching**, and by how much.

## Who it's for

- **Importers and wholesale distributors** of grocery and other fast-moving goods (the original use case)
- **Cash-and-carry and wholesale counters** selling to trade customers
- Any business where goods constantly come and go and several people handle them: convenience stores, liquor stores, cafés and bars, warehouses

## How it works

1. **Sign in.** An employee starts a shift. Opening stock is carried over automatically from the previous shift's closing count.
2. **Record activity.** During the shift they record each sale: customer, amount and payment method (Cash, Card, Bank Transfer or Mobile Wallet). Any promotion for that channel is applied automatically.
3. **Sign out.** At the end they enter the closing count for each stock category, shipments received from suppliers, refunds paid out, and any write-offs (damaged or expired goods).
4. **Reconcile.** TallyPoint runs a two-step check on the shift:

| Step | Question | Formula |
|---|---|---|
| **1. Stock check** | Was every item that left recorded? | `Opening + Received + Returned − Closing` must equal `Sales + Promotions` |
| **2. Cash check** | How much money should there be? | `Sales − Refunds` (only calculated once step 1 passes) |

If step 1 fails, the shift is flagged with the exact amount unaccounted for, and the cash figure is withheld, because it can't be trusted until the stock is explained.

**Example:** a shift opens with $10,000 of stock, receives a $2,000 shipment of rice and spices, takes back $100 of returns and closes at $9,350. That means $2,750 of stock left. Staff recorded $2,600 in sales plus $78 in promotions, which is $2,678. **TallyPoint flags $72 missing.**

See [docs/how-it-works.md](docs/how-it-works.md) for the full logic.

## Features

- **Shift accountability:** one active shift at a time, tied to a named employee, with automatic carry-over of opening stock
- **Two-step reconciliation:** stock completeness first, then expected cash, per shift and over any date range
- **Stock categories:** up to 15 configurable categories (defaults cover imported groceries: rice, flour, lentils, spices, oils, snacks...), each with its own movement and P/L
- **Money tab:** reconcile expected cash against your actual payment account balances, track fees and expenses, and chart balances over time
- **Customer insights:** automatic segments for your trade customers (VIP, Regular, At-Risk, Inactive), purchase history, and follow-up tracking for shops that stop ordering
- **Analytics:** sales trends, category performance, incoming shipments and top customers
- **Owner and employee roles:** owners see money, analytics and staff management; employees run shifts
- **Audit trail:** every change logged with who, what and why; closed shifts are locked except for the two most recent
- **Archive:** shifts older than 90 days move to an archive automatically, can be restored at any time, and include weekly reports
- **Export:** CSV export of active and archived shifts
- **Crash recovery:** an open shift survives a restart, shifts open for more than 24 hours are flagged, and owners can force-close a shift through the API
- **Two time zones:** show times in the business's zone plus an optional second zone for remote staff

## Quick start

Requires Python 3.9 or later.

```bash
python -m venv venv
source venv/bin/activate          # Windows: venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env              # then set SECRET_KEY

python demo_data.py               # optional: a fictional business with 70 days of history
python app.py
```

Open http://localhost:5001.

The demo creates a made-up grocery importer, Harbor Street Imports, with three staff and 25 local shop and restaurant customers. It also plants five shifts where stock went missing, so you can watch the reconciliation catch them. On the Money tab there are ten weekly reconciliations: some match to the cent, the weeks with missing stock come up short by exactly that amount, two weeks carry card processing fees, and in one week a customer overpaid. The demo prints its login details when it finishes.

### Setting up for real use

```bash
python manage_employees.py owner-password "a-strong-password"
python manage_employees.py add "Jordan" "their-password"
python manage_employees.py list
```

## Configuration

Everything business-specific is set in `.env` (see [.env.example](.env.example)):

| Setting | Purpose |
|---|---|
| `BUSINESS_NAME`, `BUSINESS_COLOR` | Branding shown throughout the app |
| `STOCK_CATEGORIES` | Names of your stock categories (up to 15) |
| `PROMO_RATES` | Promotional extras per payment channel, e.g. `Cash:0.03` |
| `VIP_MIN_SALES` | Lifetime spend for a customer to count as VIP |
| `BUSINESS_TIMEZONE`, `SECONDARY_TIMEZONE` | Time zones for display |
| `DATABASE_PATH` | SQLite file location |
| `HOST`, `PORT`, `FLASK_DEBUG` | Server settings |

## Scheduled jobs

| Script | Run | Does |
|---|---|---|
| `auto_reconcile_daily.py` | Daily | Creates the previous day's reconciliation record, ready for the owner to enter account balances |
| `auto_archive_weekly.py` | Weekly | Moves shifts older than 90 days to the archive |

Use cron on Linux and macOS, or Task Scheduler on Windows.

## Project structure

```
app.py                  Flask app: services, reconciliation logic, routes
config.py               All business-specific settings, read from .env
demo_data.py            Fictional demo business
manage_employees.py     Owner password and staff accounts (CLI)
auto_reconcile_daily.py Daily reconciliation job
auto_archive_weekly.py  Weekly archive job
templates/              Jinja2 pages (dashboard, shifts, money, analytics...)
static/css/             Shared styles
utils/                  Name normalization
docs/how-it-works.md    Reconciliation logic and data model
```

**Tech stack:** Python, Flask, SQLite, Jinja2, vanilla JavaScript and Chart.js, bcrypt.

## Security notes

- Passwords are hashed with bcrypt, and sessions expire after 8 hours.
- By default the server listens on `127.0.0.1` with debug off. To reach it from other devices, put it behind a reverse proxy with HTTPS. Never expose it with `FLASK_DEBUG=1`.
- Set a long random `SECRET_KEY`. Without one, a temporary key is generated and everyone is logged out on restart.
- The SQLite database contains all business data. Back it up, and keep it out of version control (it is git-ignored).

## Design notes and limits

- **One active shift at a time.** Accountability is per shift, so overlapping shifts are deliberately prevented.
- **Up to 15 stock categories,** tracked as fixed columns. Simple and fast, but adding more needs a schema change.
- **Values, not units.** Stock is counted by value (e.g. at selling price), so mixed goods can be compared and totalled.
- **Four payment channels,** matching the accounts reconciled on the Money tab.

## License

All rights reserved. This repository is published for viewing and evaluation only; no license is granted to use, copy, modify or distribute the code.
