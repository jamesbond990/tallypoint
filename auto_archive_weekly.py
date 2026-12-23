#!/usr/bin/env python3
r"""
Auto Weekly Archive Script for TallyPoint

This script automatically archives shifts older than 90 days to keep the main database fast.
Archived shifts are still accessible via the Archive page.

Run this script weekly (via Task Scheduler or cron) to maintain database performance.

Windows Task Scheduler:
- Run every Sunday at 2 AM
- Command: C:\path\to\venv\Scripts\python.exe C:\path\to\auto_archive_weekly.py

Linux/Mac cron:
- 0 2 * * 0 /path/to/venv/bin/python /path/to/auto_archive_weekly.py
"""

import sqlite3
from datetime import datetime, timedelta
import os

from config import DATABASE
NUM_ASSETS = 15

def get_db_connection():
    conn = sqlite3.connect(DATABASE)
    conn.row_factory = sqlite3.Row
    return conn

def archive_old_shifts(days_old=90):
    """
    Archive shifts older than specified days
    
    Args:
        days_old: Number of days to keep in main database (default: 90)
    
    Returns:
        Number of shifts archived
    """
    conn = get_db_connection()
    cursor = conn.cursor()
    
    # Calculate cutoff date
    cutoff_date = (datetime.now() - timedelta(days=days_old)).strftime('%Y-%m-%d')
    
    try:
        # Get shifts to archive
        shifts_to_archive = cursor.execute('''
            SELECT * FROM shifts 
            WHERE shift_date < ?
            ORDER BY shift_date, shift_time
        ''', (cutoff_date,)).fetchall()
        
        if not shifts_to_archive:
            print(f"ℹ️  No shifts older than {days_old} days found")
            conn.close()
            return 0
        
        archived_count = 0
        
        for shift in shifts_to_archive:
            # Check if already archived
            existing = cursor.execute('''
                SELECT id FROM shifts_archive WHERE original_id = ?
            ''', (shift['id'],)).fetchone()
            
            if existing:
                # Already archived - archive customers if not yet archived, then delete from main table
                customers_to_archive = cursor.execute('''
                    SELECT * FROM shift_customers WHERE shift_id = ?
                ''', (shift['id'],)).fetchall()
                
                for customer in customers_to_archive:
                    existing_cust = cursor.execute(
                        'SELECT id FROM shift_customers_archive WHERE original_id = ?',
                        (customer['id'],)
                    ).fetchone()
                    if not existing_cust:
                        cursor.execute('''
                            INSERT INTO shift_customers_archive (
                                original_id, shift_id, customer_name, amount,
                                payment_method, sale_date, promo_amount
                            ) VALUES (?, ?, ?, ?, ?, ?, ?)
                        ''', (customer['id'], customer['shift_id'], customer['customer_name'],
                              customer['amount'], customer['payment_method'],
                              customer['sale_date'],
                              customer['promo_amount'] if customer['promo_amount'] is not None else 0))
                
                cursor.execute('DELETE FROM shift_customers WHERE shift_id = ?', (shift['id'],))
                cursor.execute('DELETE FROM shifts WHERE id = ?', (shift['id'],))
                archived_count += 1
                continue
            
            # Build asset columns and values
            asset_cols = ', '.join([f'asset_{i}, vendor_{i}' for i in range(1, NUM_ASSETS + 1)])
            asset_vals = []
            for i in range(1, NUM_ASSETS + 1):
                asset_vals.append(shift[f'asset_{i}'])
                asset_vals.append(shift[f'vendor_{i}'])
            
            # Insert into archive
            cursor.execute(f'''
                INSERT INTO shifts_archive (
                    original_id, employee_name, shift_date, shift_time,
                    {asset_cols}, transaction_error, total_refund, notes
                ) VALUES (?, ?, ?, ?, {', '.join(['?' for _ in range(NUM_ASSETS * 2)])}, ?, ?, ?)
            ''', [shift['id'], shift['employee_name'], shift['shift_date'],
                  shift['shift_time']] + asset_vals + [shift['transaction_error'], 
                  shift['total_refund'], shift['notes']])
            
            # Archive related customers
            customers = cursor.execute('''
                SELECT * FROM shift_customers WHERE shift_id = ?
            ''', (shift['id'],)).fetchall()
            
            for customer in customers:
                cursor.execute('''
                    INSERT INTO shift_customers_archive (
                        original_id, shift_id, customer_name, amount, 
                        payment_method, sale_date, promo_amount
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ''', (customer['id'], customer['shift_id'], customer['customer_name'],
                      customer['amount'], customer['payment_method'], 
                      customer['sale_date'], customer['promo_amount']))
            
            # Delete from main tables
            cursor.execute('DELETE FROM shift_customers WHERE shift_id = ?', (shift['id'],))
            cursor.execute('DELETE FROM shifts WHERE id = ?', (shift['id'],))
            
            archived_count += 1
        
        conn.commit()
        conn.close()
        return archived_count
        
    except Exception as e:
        conn.rollback()
        conn.close()
        raise e

def get_database_stats():
    """Get database statistics"""
    conn = get_db_connection()
    
    # Count shifts in main table
    main_shifts = conn.execute('SELECT COUNT(*) as count FROM shifts').fetchone()['count']
    
    # Count shifts in archive
    archived_shifts = conn.execute('SELECT COUNT(*) as count FROM shifts_archive').fetchone()['count']
    
    # Get oldest shift in main table
    oldest = conn.execute('''
        SELECT shift_date FROM shifts 
        ORDER BY shift_date ASC LIMIT 1
    ''').fetchone()
    
    oldest_date = oldest['shift_date'] if oldest else 'N/A'
    
    # Get database file size
    db_size = os.path.getsize(DATABASE) / (1024 * 1024)  # Convert to MB
    
    conn.close()
    
    return {
        'main_shifts': main_shifts,
        'archived_shifts': archived_shifts,
        'oldest_date': oldest_date,
        'db_size_mb': db_size
    }

def main():
    """Main function"""
    print("=" * 70)
    print("TallyPoint - Auto Weekly Archive")
    print("=" * 70)
    print(f"Run time: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print()
    
    # Get stats before archiving
    print("📊 Database Statistics (Before):")
    stats_before = get_database_stats()
    print(f"   Active Shifts: {stats_before['main_shifts']}")
    print(f"   Archived Shifts: {stats_before['archived_shifts']}")
    print(f"   Oldest Active Shift: {stats_before['oldest_date']}")
    print(f"   Database Size: {stats_before['db_size_mb']:.2f} MB")
    print()
    
    # Archive shifts older than 90 days
    print("🗄️  Archiving shifts older than 90 days...")
    print()
    
    try:
        archived_count = archive_old_shifts(days_old=90)
        
        if archived_count > 0:
            print(f"✅ Successfully archived {archived_count} shifts")
            print()
            
            # Get stats after archiving
            print("📊 Database Statistics (After):")
            stats_after = get_database_stats()
            print(f"   Active Shifts: {stats_after['main_shifts']}")
            print(f"   Archived Shifts: {stats_after['archived_shifts']}")
            print(f"   Oldest Active Shift: {stats_after['oldest_date']}")
            print(f"   Database Size: {stats_after['db_size_mb']:.2f} MB")
            print()
            
            print("📝 Note:")
            print("   - Archived shifts are still accessible via the Archive page")
            print("   - This keeps your main database fast and responsive")
            print("   - Recommended: Keep 90 days in main database")
        else:
            print("ℹ️  No shifts to archive")
        
        print()
        print("✅ SUCCESS!")
        
    except Exception as e:
        print(f"❌ ERROR: {str(e)}")
        print()
        print("Please check the database and try again")
        return 1
    
    print()
    print("=" * 70)
    return 0

if __name__ == '__main__':
    exit(main())
