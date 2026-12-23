"""Fill TallyPoint with a fictional business so every screen has something to show.

Creates ~70 days of history for "Harbor Street Imports", a fictional distributor
that imports grocery products and sells them on to local shops: three staff
working morning and evening shifts, ~25 shop and restaurant customers with
different buying patterns, shipments arriving from overseas suppliers,
promotions, returns, and a handful of shifts
where stock went missing, so the reconciliation checks have something to catch.

The Money tab gets ten weekly reconciliations against the four payment
accounts: most match to the cent, weeks with missing stock come up short by
exactly that amount, two weeks carry card processing fees, and one week a
customer overpaid.

All data goes through the app's own API, exactly as if staff had entered it.

    python demo_data.py            # refuses to touch an existing database
    python demo_data.py --force    # deletes the database first

Everything here is made up.
"""
import os
import random
import sqlite3
import sys
from datetime import date, timedelta

# Demo promotions, used only if you haven't configured your own
os.environ.setdefault("PROMO_RATES", "Cash:0.03,Bank Transfer:0.02")

import bcrypt  # noqa: E402

import app as tallypoint  # noqa: E402
from config import DATABASE, NUM_ASSETS, PAYMENT_METHODS  # noqa: E402

DAYS = 70
OWNER_PASSWORD = "demo-owner-pass"
STAFF = {"Jordan": "demo-pass-1", "Priya": "demo-pass-2", "Marcus": "demo-pass-3"}

# name, typical order size, active from day, active until day (relative to start)
CUSTOMERS = [
    ("Corner Mart", (300, 900), 0, DAYS), ("Blue Door Cafe", (150, 450), 0, DAYS),
    ("Hilltop Grocers", (600, 1500), 0, DAYS), ("Riverside Deli", (120, 380), 0, DAYS),
    ("Maple Street Market", (250, 800), 0, DAYS), ("Golden Crust Bakery", (100, 300), 0, DAYS),
    ("Sunrise Convenience", (200, 600), 5, DAYS), ("Oak & Ivy Bistro", (180, 520), 0, DAYS),
    ("Lakeside Pantry", (220, 700), 10, DAYS), ("Union Square Foods", (700, 1800), 0, DAYS),
    ("Parkview Minimart", (90, 260), 0, DAYS), ("Copper Kettle Diner", (160, 420), 0, DAYS),
    ("Northgate Supplies", (400, 1100), 20, DAYS), ("Willow Creek Store", (130, 390), 0, DAYS),
    ("Harborview Hotel", (500, 1300), 0, DAYS),
    # drifting away -> "At-Risk"
    ("Elm Road Grocery", (200, 550), 0, DAYS - 40), ("Station Street Kiosk", (60, 180), 0, DAYS - 35),
    ("Brightside Catering", (300, 850), 0, DAYS - 45),
    # long gone -> "Inactive"
    ("Old Mill Snacks", (80, 240), 0, 6), ("Pinecrest Vending", (100, 320), 0, 4),
    # newer customers
    ("Cedar Point Cafe", (110, 330), DAYS - 20, DAYS), ("Bayfront Market", (260, 760), DAYS - 12, DAYS),
    ("Meadowbrook Co-op", (180, 540), DAYS - 25, DAYS), ("Granite Hall Canteen", (140, 420), DAYS - 30, DAYS),
    ("Lighthouse Provisions", (320, 950), DAYS - 8, DAYS),
]

# Days on which some stock "walks out" without being recorded as a sale
SHRINKAGE = {9: 42.0, 23: 118.5, 38: 64.0, 51: 27.25, 63: 89.0}

# Money tab: card processor fees deducted in these weeks (fraction of card sales),
# and a week in which a customer overpaid in cash
CARD_FEE_WEEKS = {3: 0.019, 7: 0.019}
OVERPAID_WEEK, OVERPAID_AMOUNT = 2, 20.0


def save_weekly_reconciliations(client, start):
    """Reconcile each week on the Money tab, the way an owner would: run the
    calculation, then enter what actually landed in each payment account."""
    client.post("/api/auth/login", json={"password": OWNER_PASSWORD})
    conn = sqlite3.connect(DATABASE)
    for week in range(DAYS // 7):
        first = start + timedelta(days=week * 7)
        last = first + timedelta(days=6)
        calc = client.post("/money/calculate-pl", json={
            "start_date": first.isoformat(), "end_date": last.isoformat()}).get_json()

        # money actually received this week, by payment channel. The very first
        # shift has no opening count to reconcile against, so the app leaves it out.
        received = dict(conn.execute(
            "SELECT payment_method, SUM(amount) FROM shift_customers "
            "WHERE sale_date BETWEEN ? AND ? "
            "AND shift_id IS NOT (SELECT id FROM shifts ORDER BY shift_time LIMIT 1) "
            "GROUP BY payment_method",
            (first.isoformat(), last.isoformat())).fetchall())
        balances = {
            "cash": received.get("Cash", 0) - calc["total_refunds"],  # refunds are paid in cash
            "card": received.get("Card", 0),
            "bank": received.get("Bank Transfer", 0),
            "wallet": received.get("Mobile Wallet", 0),
        }
        expense, comment = 0.0, ""
        if week in CARD_FEE_WEEKS:
            expense = round(balances["card"] * CARD_FEE_WEEKS[week], 2)
            balances["card"] -= expense
            comment = "Monthly card processing fees"
        if week == OVERPAID_WEEK:
            balances["cash"] += OVERPAID_AMOUNT
            comment = f"Customer overpaid ${OVERPAID_AMOUNT:.0f} in cash; credit on next order"
        balances = {k: round(v, 2) for k, v in balances.items()}
        your_total = round(sum(balances.values()), 2)

        payload = dict(calc, **balances, expense_amount=expense, expense_comment=comment,
                       your_total=your_total, discrepancy=round(your_total - calc["expected_cash"], 2))
        result = client.post("/money/save-reconciliation", json=payload).get_json()
        assert result["success"], result
        conn.execute("UPDATE reconciliations SET created_at = ? WHERE id = (SELECT MAX(id) FROM reconciliations)",
                     (f"{last} 23:45:00",))
        conn.commit()
    conn.close()


def main():
    force = "--force" in sys.argv
    if os.path.exists(DATABASE):
        if not force:
            sys.exit(f"{DATABASE} already exists. Re-run with --force to replace it with demo data.")
        os.remove(DATABASE)

    rnd = random.Random(7)
    tallypoint.init_db()

    conn = sqlite3.connect(DATABASE)
    hash_ = lambda p: bcrypt.hashpw(p.encode(), bcrypt.gensalt()).decode()  # noqa: E731
    conn.execute("INSERT INTO admin_credentials (password_hash) VALUES (?)", (hash_(OWNER_PASSWORD),))
    for name, password in STAFF.items():
        conn.execute("INSERT INTO employee_credentials (employee_name, password_hash, is_active) VALUES (?, ?, 1)",
                     (name, hash_(password)))
    conn.commit()
    conn.close()

    client = tallypoint.app.test_client()
    start = date.today() - timedelta(days=DAYS - 1)
    stock = {i: float(rnd.randrange(3000, 9000, 250)) for i in range(1, NUM_ASSETS + 1)}
    weights = {i: rnd.uniform(0.5, 2.0) for i in stock}
    staff = list(STAFF)

    for day in range(DAYS):
        d = start + timedelta(days=day)
        for slot, hour in enumerate((8, 16)):
            employee = staff[(day * 2 + slot) % len(staff)]
            r = client.post("/api/shift/sign-in", json={
                "employee_name": employee, "password": STAFF[employee], "shift_date": d.isoformat(),
                "starting_balances": {f"asset_{i}": v for i, v in stock.items()}})
            shift_id = r.get_json()["active_shift_id"]

            # sales
            stock_out = 0.0
            buyers = [c for c in CUSTOMERS if c[2] <= day < c[3]]
            for name, (low, high), *_ in rnd.sample(buyers, k=min(len(buyers), rnd.randint(2, 6))):
                amount = round(rnd.uniform(low, high) / 5) * 5
                method = rnd.choices(PAYMENT_METHODS, weights=[3, 5, 3, 2])[0]
                client.post("/api/shift/add-customer", json={
                    "active_shift_id": shift_id, "customer_name": name, "amount": amount,
                    "payment_method": method, "sale_date": d.isoformat()})
                stock_out += amount * (1 + tallypoint.PROMO_RATES.get(method, 0))

            # occasional returns
            refunds = rnd.choice([0] * 8 + [40, 75, 120])

            # shipments from overseas suppliers for categories running low
            received = {i: 0.0 for i in stock}
            for i, value in stock.items():
                if value < 2500 and rnd.random() < 0.6:
                    received[i] = float(rnd.randrange(1500, 4000, 250))

            # closing counts: stock moves out roughly in proportion to category weight
            net_out = stock_out - refunds
            total_w = sum(weights.values())
            ending = {i: round(stock[i] + received[i] - net_out * weights[i] / total_w, 2) for i in stock}
            # keep the books balanced after rounding
            drift = round(sum(stock.values()) + sum(received.values()) - net_out - sum(ending.values()), 2)
            ending[1] = round(ending[1] + drift, 2)
            if slot == 1 and day in SHRINKAGE:
                ending[rnd.randint(1, NUM_ASSETS)] -= SHRINKAGE[day]

            r = client.post("/api/shift/sign-out", json={
                "active_shift_id": shift_id,
                "ending_balances": {f"asset_{i}": v for i, v in ending.items()},
                "vendor_additions": {f"vendor_{i}": v for i, v in received.items()},
                "total_refund": refunds, "transaction_error": 0, "notes": ""})
            completed_id = r.get_json()["shift_id"]

            conn = sqlite3.connect(DATABASE)
            conn.execute("UPDATE shifts SET shift_time = ?, created_at = ? WHERE id = ?",
                         (f"{d} {hour:02d}:00:00", f"{d} {hour + 7:02d}:30:00", completed_id))
            conn.commit()
            conn.close()
            stock = ending

    save_weekly_reconciliations(client, start)

    print(f"Demo data written to {DATABASE}: {DAYS} days, {DAYS * 2} shifts, {len(CUSTOMERS)} customers, "
          f"{DAYS // 7} weekly reconciliations.")
    print(f"Owner password: {OWNER_PASSWORD}")
    for name, password in STAFF.items():
        print(f"Staff login:    {name} / {password}")


if __name__ == "__main__":
    main()
