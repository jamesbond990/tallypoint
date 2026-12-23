#!/usr/bin/env python3
"""
Auto Daily Reconciliation Script for TallyPoint

This script automatically creates daily reconciliation records with calculated data.
You just need to enter the payment account balances in the Money tab.

Run this script daily (via Task Scheduler or cron) to maintain continuous records.
"""

import sqlite3
from datetime import datetime, timedelta
import os

from config import DATABASE

def get_db_connection():
    conn = sqlite3.connect(DATABASE)
    conn.row_factory = sqlite3.Row
    return conn

def calculate_reconciliation_data(start_date, end_date):
    """Calculate all reconciliation data for the date range"""
    conn = get_db_connection()
    
    # Get all shifts in the date range
    shifts = conn.execute('''
        SELECT * FROM shifts 
        WHERE shift_date >= ? AND shift_date <= ?
        ORDER BY shift_date, shift_time
    ''', (start_date, end_date)).fetchall()
    
    if not shifts:
        conn.close()
        return None
    
    # Opening stock is the closing count of the shift just before the range. If the
    # range starts at the very first shift, that shift becomes the baseline and its
    # own activity is left out, since nothing was counted before it.
    baseline = conn.execute('''
        SELECT * FROM shifts WHERE shift_time < ? ORDER BY shift_time DESC LIMIT 1
    ''', (shifts[0]['shift_time'],)).fetchone()
    counted = shifts
    excluded_shift_id = None
    if baseline is None:
        baseline = shifts[0]
        counted = shifts[1:]
        excluded_shift_id = baseline['id']

    # Calculate days and shifts count
    days_count = (datetime.strptime(end_date, '%Y-%m-%d') - datetime.strptime(start_date, '%Y-%m-%d')).days + 1
    shifts_count = len(shifts)
    
    # Get transaction errors
    transaction_error = sum([shift['transaction_error'] if shift['transaction_error'] else 0 for shift in counted])
    
    # Get customer sales and promos
    sales_data = conn.execute('''
        SELECT 
            SUM(amount) as total_sales,
            SUM(promo_amount) as total_promos
        FROM shift_customers
        WHERE sale_date >= ? AND sale_date <= ? AND shift_id IS NOT ?
    ''', (start_date, end_date, excluded_shift_id)).fetchone()
    
    total_sales = sales_data['total_sales'] if sales_data['total_sales'] else 0
    total_promos = sales_data['total_promos'] if sales_data['total_promos'] else 0
    
    # Get total refunds
    total_refunds = sum([shift['total_refund'] if shift['total_refund'] else 0 for shift in counted])
    
    # Calculate net sales (sales - refunds)
    net_sales = total_sales - total_refunds
    
    # Stock P/L runs from the baseline count to the last count in the range
    first_shift = baseline
    last_shift = shifts[-1]
    
    # Calculate asset P/L
    asset_pl = 0
    for i in range(1, 16):
        asset_key = f'asset_{i}'
        vendor_key = f'vendor_{i}'
        
        # Sum all vendor adds in the period
        total_vendor = sum([shift[vendor_key] if shift[vendor_key] else 0 for shift in counted])
        
        # Get first and last values
        first_val = first_shift[asset_key] if first_shift[asset_key] else 0
        last_val = last_shift[asset_key] if last_shift[asset_key] else 0
        
        # P/L = (first + vendor) - last
        asset_pl += (first_val + total_vendor) - last_val
    
    # Net P/L (expected)
    net_pl = asset_pl - transaction_error
    
    conn.close()
    
    return {
        'start_date': start_date,
        'end_date': end_date,
        'days_count': days_count,
        'shifts_count': shifts_count,
        'asset_pl': asset_pl,
        'transaction_error': transaction_error,
        'net_pl': net_pl,
        'total_sales': total_sales,
        'total_promos': total_promos,
        'total_refunds': total_refunds,
        'net_sales': net_sales,
        # Account balances default to 0 - the owner fills them in
        'card_amount': 0,
        'cash_amount': 0,
        'bank_amount': 0,
        'wallet_amount': 0,
        'your_total': 0,
        'discrepancy': -net_sales  # Negative because we haven't entered account balances yet
    }

def check_existing_reconciliation(date):
    """Check if reconciliation already exists for this date"""
    conn = get_db_connection()
    existing = conn.execute('''
        SELECT id FROM reconciliations 
        WHERE start_date = ? AND end_date = ?
    ''', (date, date)).fetchone()
    conn.close()
    return existing is not None

def create_daily_reconciliation(date):
    """Create a reconciliation for a specific date"""
    
    # Check if already exists
    if check_existing_reconciliation(date):
        print(f"⏭️  Reconciliation for {date} already exists, skipping")
        return False
    
    # Calculate data
    data = calculate_reconciliation_data(date, date)
    
    if not data:
        print(f"⚠️  No shift data found for {date}, skipping")
        return False
    
    # Insert into database
    conn = get_db_connection()
    conn.execute('''
        INSERT INTO reconciliations (
            start_date, end_date, days_count, shifts_count,
            asset_pl, transaction_error, net_pl,
            total_sales, total_promos, total_refunds, net_sales,
            card_amount, cash_amount, bank_amount, wallet_amount,
            your_total, discrepancy
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    ''', (
        data['start_date'], data['end_date'], data['days_count'], data['shifts_count'],
        data['asset_pl'], data['transaction_error'], data['net_pl'],
        data['total_sales'], data['total_promos'], data['total_refunds'], data['net_sales'],
        data['card_amount'], data['cash_amount'], data['bank_amount'], data['wallet_amount'],
        data['your_total'], data['discrepancy']
    ))
    conn.commit()
    conn.close()
    
    print(f"✅ Created reconciliation for {date}")
    print(f"   Stock P/L: ${data['asset_pl']:.2f}")
    print(f"   Net Sales: ${data['net_sales']:.2f}")
    print(f"   Shifts: {data['shifts_count']}")
    return True

def main():
    """Main function - creates reconciliation for yesterday"""
    print("=" * 60)
    print("TallyPoint - Auto Daily Reconciliation")
    print("=" * 60)
    print(f"Run time: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print()
    
    # Get yesterday's date
    yesterday = (datetime.now() - timedelta(days=1)).strftime('%Y-%m-%d')
    
    print(f"Creating reconciliation for: {yesterday}")
    print()
    
    success = create_daily_reconciliation(yesterday)
    
    if success:
        print()
        print("✅ SUCCESS!")
        print()
        print("📝 Next Steps:")
        print("   1. Go to Money tab")
        print("   2. Click on the reconciliation row to expand")
        print("   3. Click 'Edit Reconciliation'")
        print("   4. Enter your actual payment account balances")
        print("   5. Save!")
    else:
        print()
        print("ℹ️  No action needed")
    
    print()
    print("=" * 60)

if __name__ == '__main__':
    main()
