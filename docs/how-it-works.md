# How TallyPoint works

TallyPoint answers one question per shift: **does what's on the shelves, and what's in the accounts, match what staff recorded?**

## Terms

| Term | Meaning |
|---|---|
| **Stock category** | One of up to 15 groups whose value is counted at the start and end of each shift (a product group, zone, shelf or van) |
| **Opening / closing count** | Value of each category when the shift starts and ends. The opening count is the previous shift's closing count |
| **Received** | Stock delivered by suppliers during the shift |
| **Sale** | Goods sold to a customer, recorded with the amount and payment channel |
| **Promotion** | Extra goods given free with a sale, as a configured percentage per payment channel (e.g. 3% extra for cash) |
| **Refund** | Money paid back to a customer for returned goods. The goods go back into stock |
| **Adjustment** | A manual write-off: damaged goods, samples, corrections |

All amounts are in money terms (e.g. stock at selling price), so different goods can be added together.

## Step 1: Stock check (completeness)

How much stock *must* have left, according to the counts:

```
stock out (implied)  = opening + received + returned − closing
```

How much staff *recorded* as leaving:

```
stock out (reported) = sales + promotions
```

The difference is the **stock delta**:

| Delta | Meaning |
|---|---|
| `0` | Everything is accounted for. The shift passes |
| `> 0` | Stock left that nobody recorded: a missed sale, theft or a counting error |
| `< 0` | More was recorded than left: a duplicate entry or a counting error |

A difference under one cent counts as a match, to absorb rounding.

## Step 2: Cash check (expected cash)

Only if step 1 passes:

```
expected cash = sales − refunds
```

If step 1 fails, expected cash is deliberately left blank. A cash figure built on incomplete sales would look right and be wrong, so the shift has to be explained first.

## Independent cross-check: stock P/L

Calculated from the counts alone, with no reliance on what staff entered:

```
stock P/L (per category) = (previous closing + received) − current closing
```

This shows *where* stock moved, category by category, and makes it easy to spot which category a discrepancy came from.

## Over a date range (Money tab)

The same checks run across any range of dates. Opening stock is the closing count of the shift just before the range, and closing stock is the last count in the range; every delivery, sale, promotion and refund in between is included. A range's stock delta therefore always equals the sum of its shifts' deltas. If the range starts at the very first shift ever recorded, there's no earlier count, so that shift's count becomes the opening stock and its own activity is left out. The owner then enters the actual balances of the four payment accounts (Cash, Card, Bank Transfer, Mobile Wallet). TallyPoint compares them with the expected cash and saves the reconciliation, with its discrepancy, for the record.

## Shift lifecycle

```
sign in ──▶ active shift ──▶ sign out ──▶ completed shift ──(90 days)──▶ archive
               │                              │
           sales added                   editable only while it is
           as they happen                one of the two most recent
```

- Only **one shift can be active** at a time, so every movement belongs to exactly one person's shift.
- An active shift is stored in its own table, so it survives a restart. Shifts open for more than 24 hours are flagged for the owner, who can force-close them (`POST /api/shift/force-sign-out`).
- Every create, edit and delete is written to the audit log.

## Data model

| Table | Holds |
|---|---|
| `shifts` | Completed shifts: closing count and deliveries per category, refunds, adjustments, notes |
| `shift_customers` | Sales recorded in a completed shift, with promotion amounts |
| `active_shifts`, `active_shift_customers` | The shift in progress and its sales |
| `shifts_archive`, `shift_customers_archive` | Shifts older than 90 days |
| `reconciliations` | Saved date-range reconciliations with account balances and discrepancy |
| `account_balances`, `account_expenses` | Confirmed payment account balances and fees and expenses |
| `customer_followups` | Follow-up notes for customers who stopped buying |
| `activity_logs`, `audit_log` | Who changed what, when, and why |
| `admin_credentials`, `employee_credentials` | bcrypt password hashes for the owner and staff |

## Customer segments

| Segment | Rule |
|---|---|
| **VIP** | Lifetime purchases ≥ `VIP_MIN_SALES` and bought within the last 14 days |
| **Regular** | Bought within the last 30 days |
| **At-Risk** | Last purchase 30 to 60 days ago |
| **Inactive** | No purchase for over 60 days |

At-Risk and Inactive customers are marked for follow-up, and staff can log each follow-up.
