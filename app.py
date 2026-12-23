from flask import Flask, render_template, request, redirect, url_for, flash, send_from_directory, session, jsonify
import sqlite3
from datetime import datetime, timedelta
import os
import bcrypt
import json
from utils.normalization import normalize_name
import pytz
import secrets

app = Flask(__name__)

# ============================================
# SECURITY CONFIGURATION
# ============================================

# Secure secret key from environment or generate one
SECRET_KEY = os.environ.get('SECRET_KEY')
if not SECRET_KEY:
    # Generate a secure secret key if not in environment
    SECRET_KEY = secrets.token_hex(32)
    print("⚠️  WARNING: Using generated SECRET_KEY. For production, set SECRET_KEY environment variable.")
    print(f"   Add this to your .env file: SECRET_KEY={SECRET_KEY}")

app.secret_key = SECRET_KEY

# Session configuration for security
app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(hours=8)
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
# app.config['SESSION_COOKIE_SECURE'] = True  # Uncomment when using HTTPS

@app.before_request
def make_session_permanent():
    """Make sessions permanent with 8-hour timeout"""
    session.permanent = True

# Disable template caching for development
app.config['TEMPLATES_AUTO_RELOAD'] = True
app.config['SEND_FILE_MAX_AGE_DEFAULT'] = 0

# Configure static folder
app.config['UPLOAD_FOLDER'] = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'static')

# ============================================
# CONFIGURATION (see config.py / .env)
# ============================================

from config import (
    BUSINESS_NAME, BUSINESS_COLOR, ASSET_NAMES, NUM_ASSETS, PAYMENT_METHODS, PROMO_RATES,
    DATABASE, BUSINESS_TIMEZONE, BUSINESS_TIMEZONE_LABEL, SECONDARY_TIMEZONE, SECONDARY_TIMEZONE_LABEL,
    VIP_MIN_SALES,
)

PRIMARY_TZ = pytz.timezone(BUSINESS_TIMEZONE)
SECONDARY_TZ = pytz.timezone(SECONDARY_TIMEZONE) if SECONDARY_TIMEZONE else None

# Add datetime to Jinja environment
app.jinja_env.globals['now'] = datetime.now
app.jinja_env.globals.update(
    tz_primary=BUSINESS_TIMEZONE, tz_primary_label=BUSINESS_TIMEZONE_LABEL,
    tz_secondary=SECONDARY_TIMEZONE or None, tz_secondary_label=SECONDARY_TIMEZONE_LABEL,
)


def _format_in_zones(dt_string, fmt):
    """Render a timestamp in the business time zone, plus the optional second
    zone for remote staff, in 12-hour format."""
    if not dt_string:
        return ""
    try:
        dt = datetime.fromisoformat(dt_string.replace('Z', '+00:00')) if isinstance(dt_string, str) else dt_string
        if dt.tzinfo is None:  # stored timestamps are UTC
            dt = pytz.utc.localize(dt)
        primary = dt.astimezone(PRIMARY_TZ).strftime(fmt).lstrip('0')
        if not SECONDARY_TZ:
            return primary
        secondary = dt.astimezone(SECONDARY_TZ).strftime(fmt).lstrip('0')
        return f"{BUSINESS_TIMEZONE_LABEL}: {primary} | {SECONDARY_TIMEZONE_LABEL}: {secondary}"
    except Exception:
        return dt_string


def format_dual_timezone(dt_string):
    return _format_in_zones(dt_string, '%I:%M %p')


def format_dual_timezone_full(dt_string):
    return _format_in_zones(dt_string, '%Y-%m-%d %I:%M %p')


# Register Jinja2 filters
app.jinja_env.filters['dual_tz'] = format_dual_timezone
app.jinja_env.filters['dual_tz_full'] = format_dual_timezone_full

# ============================================
# DATABASE FUNCTIONS
# ============================================

def get_db_connection():
    conn = sqlite3.connect(DATABASE)
    conn.row_factory = sqlite3.Row
    return conn


def log_activity(action_type, entity_type, entity_name, employee_name=None, reason=None, details=None):
    """Log activity to activity_logs table"""
    try:
        conn = get_db_connection()
        conn.execute('''
            INSERT INTO activity_logs (action_type, entity_type, entity_name, employee_name, reason, details)
            VALUES (?, ?, ?, ?, ?, ?)
        ''', (action_type, entity_type, entity_name, employee_name, reason, details))
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"Error logging activity: {e}")


# ============================================
# ACTIVE SHIFT SYSTEM SERVICES
# ============================================

class ActiveShiftManager:
    """Manages active shift lifecycle: sign-in, sign-out, cancellation"""
    
    @staticmethod
    def get_active_shift():
        """Get the currently active shift, if any"""
        conn = get_db_connection()
        active_shift = conn.execute('SELECT * FROM active_shifts ORDER BY start_time DESC LIMIT 1').fetchone()
        conn.close()
        return active_shift
    
    @staticmethod
    def check_multiple_active_shifts():
        """
        Check for multiple active shifts (data corruption detection).
        Returns: (has_multiple, count)
        """
        conn = get_db_connection()
        count = conn.execute('SELECT COUNT(*) as count FROM active_shifts').fetchone()['count']
        conn.close()
        return (count > 1, count)
    
    @staticmethod
    def sign_in(employee_name, shift_date, starting_balances):
        """
        Create a new active shift.
        Raises ValueError if another shift is active.
        Returns: active_shift_id
        """
        conn = get_db_connection()
        cursor = conn.cursor()
        
        try:
            # Check for existing active shift
            existing = cursor.execute('SELECT * FROM active_shifts').fetchone()
            if existing:
                conn.close()
                raise ValueError(f"Employee {existing['employee_name']} is currently signed in. They must sign out first.")
            
            # Build column names and values for starting balances
            balance_columns = ', '.join([f'asset_{i}_start' for i in range(1, NUM_ASSETS + 1)])
            balance_placeholders = ', '.join(['?' for _ in range(NUM_ASSETS)])
            balance_values = [starting_balances.get(f'asset_{i}', 0) for i in range(1, NUM_ASSETS + 1)]
            
            # Create active shift
            cursor.execute(f'''
                INSERT INTO active_shifts (employee_name, shift_date, start_time, {balance_columns})
                VALUES (?, ?, ?, {balance_placeholders})
            ''', [employee_name, shift_date, datetime.now()] + balance_values)
            
            active_shift_id = cursor.lastrowid
            conn.commit()
            
            # Log the sign-in
            AuditLogger.log_action('sign_in', 'active_shift', active_shift_id, employee_name, 
                                   f"Started shift on {shift_date}")
            
            return active_shift_id
            
        except Exception as e:
            conn.rollback()
            raise
        finally:
            conn.close()
    
    @staticmethod
    def sign_out(active_shift_id, ending_balances, vendor_additions, total_refund, transaction_error, notes):
        """
        Complete an active shift and create final shift record.
        Fetches customers from active_shift_customers table.
        Returns: completed shift_id
        """
        conn = get_db_connection()
        cursor = conn.cursor()
        
        try:
            # Get active shift
            active_shift = cursor.execute('SELECT * FROM active_shifts WHERE id = ?', (active_shift_id,)).fetchone()
            if not active_shift:
                raise ValueError("Active shift not found")
            
            # Fetch customers from active_shift_customers table
            customers = cursor.execute('''
                SELECT customer_name, amount, payment_method, sale_date, promo_amount
                FROM active_shift_customers
                WHERE active_shift_id = ?
                ORDER BY created_at ASC
            ''', (active_shift_id,)).fetchall()
            
            # Build asset columns and values for final shift
            asset_cols = ', '.join([f'asset_{i}, vendor_{i}' for i in range(1, NUM_ASSETS + 1)])
            asset_placeholders = ', '.join(['?, ?' for _ in range(NUM_ASSETS)])
            
            # Interleave ending balances and vendor additions
            asset_values = []
            for i in range(1, NUM_ASSETS + 1):
                asset_values.append(ending_balances.get(f'asset_{i}', 0))
                asset_values.append(vendor_additions.get(f'vendor_{i}', 0))
            
            # Create completed shift
            cursor.execute(f'''
                INSERT INTO shifts (employee_name, shift_date, {asset_cols}, transaction_error, total_refund, notes, completed_by)
                VALUES (?, ?, {asset_placeholders}, ?, ?, ?, ?)
            ''', [active_shift['employee_name'], active_shift['shift_date']] + asset_values + 
                 [transaction_error, total_refund, notes, active_shift['employee_name']])
            
            shift_id = cursor.lastrowid
            
            # Transfer customers from active_shift_customers to shift_customers
            for customer in customers:
                cursor.execute('''
                    INSERT INTO shift_customers (shift_id, customer_name, amount, payment_method, sale_date, promo_amount)
                    VALUES (?, ?, ?, ?, ?, ?)
                ''', (shift_id, customer['customer_name'], customer['amount'], customer['payment_method'], 
                      customer['sale_date'], customer['promo_amount']))
            
            # Delete customers from active_shift_customers
            cursor.execute('DELETE FROM active_shift_customers WHERE active_shift_id = ?', (active_shift_id,))
            
            # Delete active shift
            cursor.execute('DELETE FROM active_shifts WHERE id = ?', (active_shift_id,))
            
            conn.commit()
            
            # Log the sign-out
            AuditLogger.log_action('sign_out', 'shift', shift_id, active_shift['employee_name'],
                                   f"Completed shift on {active_shift['shift_date']}")
            
            return shift_id
            
        except Exception as e:
            conn.rollback()
            raise
        finally:
            conn.close()
    
    @staticmethod
    def cancel_shift(active_shift_id, user):
        """
        Cancel an active shift (only if no customers added).
        Returns: True if cancelled, False if customers exist
        """
        conn = get_db_connection()
        cursor = conn.cursor()
        
        try:
            # Get active shift
            active_shift = cursor.execute('SELECT * FROM active_shifts WHERE id = ?', (active_shift_id,)).fetchone()
            if not active_shift:
                raise ValueError("Active shift not found")
            
            # Check for customers - prevent cancellation if any were added
            customer_count = cursor.execute(
                'SELECT COUNT(*) as count FROM active_shift_customers WHERE active_shift_id = ?',
                (active_shift_id,)
            ).fetchone()['count']
            
            if customer_count > 0:
                conn.close()
                return False
            
            # Delete active shift
            cursor.execute('DELETE FROM active_shifts WHERE id = ?', (active_shift_id,))
            conn.commit()
            
            # Log the cancellation
            AuditLogger.log_action('cancel', 'active_shift', active_shift_id, user,
                                   f"Cancelled shift for {active_shift['employee_name']}")
            
            return True
            
        except Exception as e:
            conn.rollback()
            raise
        finally:
            conn.close()
    
    @staticmethod
    def force_sign_out(active_shift_id, ending_balances, vendor_additions, total_refund, transaction_error, notes, owner_id):
        """
        Owner-initiated force completion of active shift.
        Marks shift as force-completed and logs the action.
        Returns: completed shift_id
        """
        conn = get_db_connection()
        cursor = conn.cursor()
        
        try:
            # Get active shift
            active_shift = cursor.execute('SELECT * FROM active_shifts WHERE id = ?', (active_shift_id,)).fetchone()
            if not active_shift:
                raise ValueError("Active shift not found")
            
            # Build asset columns and values
            asset_cols = ', '.join([f'asset_{i}, vendor_{i}' for i in range(1, NUM_ASSETS + 1)])
            asset_placeholders = ', '.join(['?, ?' for _ in range(NUM_ASSETS)])
            
            asset_values = []
            for i in range(1, NUM_ASSETS + 1):
                asset_values.append(ending_balances.get(f'asset_{i}', 0))
                asset_values.append(vendor_additions.get(f'vendor_{i}', 0))
            
            # Create completed shift with force_completed flag
            cursor.execute(f'''
                INSERT INTO shifts (employee_name, shift_date, {asset_cols}, transaction_error, total_refund, notes, 
                                    completed_by, force_completed)
                VALUES (?, ?, {asset_placeholders}, ?, ?, ?, ?, 1)
            ''', [active_shift['employee_name'], active_shift['shift_date']] + asset_values + 
                 [transaction_error, total_refund, notes, owner_id])
            
            shift_id = cursor.lastrowid
            
            # Transfer customers from active_shift_customers to shift_customers
            customers = cursor.execute('''
                SELECT customer_name, amount, payment_method, sale_date, promo_amount
                FROM active_shift_customers
                WHERE active_shift_id = ?
                ORDER BY created_at ASC
            ''', (active_shift_id,)).fetchall()
            
            for customer in customers:
                cursor.execute('''
                    INSERT INTO shift_customers (shift_id, customer_name, amount, payment_method, sale_date, promo_amount)
                    VALUES (?, ?, ?, ?, ?, ?)
                ''', (shift_id, customer['customer_name'], customer['amount'], customer['payment_method'],
                      customer['sale_date'], customer['promo_amount']))
            
            # Delete customers from active_shift_customers
            cursor.execute('DELETE FROM active_shift_customers WHERE active_shift_id = ?', (active_shift_id,))
            
            # Delete active shift
            cursor.execute('DELETE FROM active_shifts WHERE id = ?', (active_shift_id,))
            
            conn.commit()
            
            # Log the force sign-out
            AuditLogger.log_action('force_sign_out', 'shift', shift_id, owner_id,
                                   f"Force-completed shift for {active_shift['employee_name']}")
            
            return shift_id
            
        except Exception as e:
            conn.rollback()
            raise
        finally:
            conn.close()


class BalanceAutoFillService:
    """Retrieves and populates starting balances from previous shifts"""
    
    @staticmethod
    def get_starting_balances():
        """
        Get starting balances from most recent shift.
        Returns: Dict of asset balances (vendor balances NOT included)
        """
        previous_shift = BalanceAutoFillService.get_previous_shift()
        
        if not previous_shift:
            # No previous shift, return zeros
            return {f'asset_{i}': 0 for i in range(1, NUM_ASSETS + 1)}
        
        # Extract ending balances from previous shift
        balances = {}
        for i in range(1, NUM_ASSETS + 1):
            balances[f'asset_{i}'] = previous_shift[f'asset_{i}'] or 0
        
        return balances
    
    @staticmethod
    def get_previous_shift():
        """Get the most recent completed shift"""
        conn = get_db_connection()
        previous_shift = conn.execute(
            'SELECT * FROM shifts ORDER BY shift_time DESC LIMIT 1'
        ).fetchone()
        conn.close()
        return previous_shift


class AuditLogger:
    """Logs all data modifications and administrative actions"""
    
    @staticmethod
    def log_modification(entity_type, entity_id, field, old_value, new_value, user):
        """Log a data modification to activity_logs"""
        details = f"Changed {field} from '{old_value}' to '{new_value}'"
        log_activity(
            action_type='UPDATE',
            entity_type=entity_type,
            entity_name=str(entity_id),
            employee_name=user,
            reason=field,
            details=details
        )
    
    @staticmethod
    def log_action(action_type, entity_type, entity_id, user, details):
        """Log an administrative action to activity_logs"""
        log_activity(
            action_type=action_type.upper(),
            entity_type=entity_type,
            entity_name=str(entity_id),
            employee_name=user,
            reason=None,
            details=details
        )
    
    @staticmethod
    def get_audit_trail(entity_type, entity_id):
        """Retrieve audit trail for an entity from activity_logs"""
        conn = get_db_connection()
        trail = conn.execute('''
            SELECT * FROM activity_logs 
            WHERE entity_type = ? AND entity_name = ?
            ORDER BY action_date DESC
        ''', (entity_type, str(entity_id))).fetchall()
        conn.close()
        return trail


class DiscrepancyDetector:
    """Identifies and flags balance mismatches"""
    
    @staticmethod
    def check_balances(starting_balances, previous_ending_balances):
        """
        Compare balances and detect discrepancies.
        Returns: dict with 'has_discrepancy' and 'details'
        """
        discrepancies = {}
        has_discrepancy = False
        
        for i in range(1, NUM_ASSETS + 1):
            asset_key = f'asset_{i}'
            starting = starting_balances.get(asset_key, 0)
            previous_ending = previous_ending_balances.get(asset_key, 0)
            
            if abs(starting - previous_ending) > 0.01:  # Allow for floating point errors
                has_discrepancy = True
                discrepancies[asset_key] = {
                    'expected': previous_ending,
                    'actual': starting,
                    'difference': starting - previous_ending
                }
        
        return {
            'has_discrepancy': has_discrepancy,
            'details': discrepancies
        }
    
    @staticmethod
    def flag_shift(shift_id, discrepancies):
        """Mark shift with discrepancy flag and details"""
        conn = get_db_connection()
        import json
        conn.execute('''
            UPDATE shifts 
            SET discrepancy_flag = 1, discrepancy_details = ?
            WHERE id = ?
        ''', (json.dumps(discrepancies), shift_id))
        conn.commit()
        conn.close()


class CrashRecoveryService:
    """Detects and recovers orphaned active shifts"""
    
    @staticmethod
    def recover_active_shifts():
        """
        Check for and restore active shifts on startup.
        Returns: Active shift if found, None otherwise
        """
        active_shift = ActiveShiftManager.get_active_shift()
        
        if active_shift:
            # Check if stale (older than 24 hours)
            start_time = datetime.fromisoformat(active_shift['start_time'])
            age_hours = (datetime.now() - start_time).total_seconds() / 3600
            
            if age_hours > 24:
                CrashRecoveryService.flag_for_review(active_shift)
                return None
        
        return active_shift
    
    @staticmethod
    def is_stale(active_shift):
        """Check if active shift is older than 24 hours"""
        start_time = datetime.fromisoformat(active_shift['start_time'])
        age_hours = (datetime.now() - start_time).total_seconds() / 3600
        return age_hours > 24
    
    @staticmethod
    def flag_for_review(active_shift):
        """Mark stale shift for owner review"""
        AuditLogger.log_action('stale_shift_detected', 'active_shift', active_shift['id'], 
                               'system', f"Shift older than 24 hours for {active_shift['employee_name']}")


class AuthenticationManager:
    """Handles owner password authentication and session management"""
    
    @staticmethod
    def authenticate(password):
        """
        Validate owner password.
        Returns: True if password is correct
        """
        conn = get_db_connection()
        cred = conn.execute('SELECT password_hash FROM admin_credentials ORDER BY id DESC LIMIT 1').fetchone()
        conn.close()
        
        if not cred:
            return False
        
        stored_hash = cred['password_hash'].encode('utf-8')
        return bcrypt.checkpw(password.encode('utf-8'), stored_hash)
    
    @staticmethod
    def create_session(user_type='owner'):
        """
        Create authenticated session.
        Returns: Session token (stored in Flask session)
        """
        session['user_type'] = user_type
        session['authenticated'] = True
        session['auth_time'] = datetime.now().isoformat()
        return True
    
    @staticmethod
    def validate_session():
        """Check if session is valid"""
        if not session.get('authenticated'):
            return False
        
        # Check session age (8 hours max)
        auth_time = session.get('auth_time')
        if auth_time:
            auth_datetime = datetime.fromisoformat(auth_time)
            age_hours = (datetime.now() - auth_datetime).total_seconds() / 3600
            if age_hours > 8:
                AuthenticationManager.logout()
                return False
        
        return True
    
    @staticmethod
    def logout():
        """Invalidate session"""
        session.pop('user_type', None)
        session.pop('authenticated', None)
        session.pop('auth_time', None)
    
    @staticmethod
    def is_owner():
        """Check if current session is owner"""
        return session.get('user_type') == 'owner' and session.get('authenticated')
    
    @staticmethod
    def hash_password(password):
        """Hash password for secure storage"""
        return bcrypt.hashpw(password.encode('utf-8'), bcrypt.gensalt()).decode('utf-8')
    
    @staticmethod
    def change_password(old_password, new_password):
        """Change admin password"""
        if not AuthenticationManager.authenticate(old_password):
            return False
        
        new_hash = AuthenticationManager.hash_password(new_password)
        conn = get_db_connection()
        conn.execute('''
            UPDATE admin_credentials 
            SET password_hash = ?, updated_at = ?
            WHERE id = (SELECT id FROM admin_credentials ORDER BY id DESC LIMIT 1)
        ''', (new_hash, datetime.now()))
        conn.commit()
        conn.close()
        
        AuditLogger.log_action('password_change', 'admin_credentials', 1, 'owner', 'Password changed')
        return True
    
    # ============================================
    # EMPLOYEE AUTHENTICATION METHODS
    # ============================================
    
    @staticmethod
    def authenticate_employee(employee_name, password):
        """
        Validate employee credentials.
        Returns: True if credentials are correct
        """
        conn = get_db_connection()
        cred = conn.execute('''
            SELECT password_hash, is_active 
            FROM employee_credentials 
            WHERE employee_name = ?
        ''', (employee_name,)).fetchone()
        conn.close()
        
        if not cred:
            return False
        
        if not cred['is_active']:
            return False
        
        stored_hash = cred['password_hash'].encode('utf-8')
        return bcrypt.checkpw(password.encode('utf-8'), stored_hash)
    
    @staticmethod
    def create_employee_session(employee_name):
        """
        Create employee session.
        Stores employee name in session
        """
        session['user_type'] = 'employee'
        session['authenticated'] = True
        session['employee_name'] = employee_name
        session['auth_time'] = datetime.now().isoformat()
        return True
    
    @staticmethod
    def get_current_employee():
        """Get currently logged in employee name"""
        if session.get('user_type') == 'employee' and session.get('authenticated'):
            return session.get('employee_name')
        return None
    
    @staticmethod
    def is_employee_logged_in():
        """Check if an employee is logged in"""
        return session.get('user_type') == 'employee' and session.get('authenticated')
    
    @staticmethod
    def employee_logout():
        """Logout employee"""
        session.pop('employee_name', None)
        AuthenticationManager.logout()
    
    @staticmethod
    def can_access_shift(active_shift):
        """
        Check if current user can access/edit the active shift.
        Returns: (can_access, can_edit, reason)
        """
        # Owner can do anything
        if AuthenticationManager.is_owner():
            return (True, True, "owner")
        
        # Check if employee is logged in
        current_employee = AuthenticationManager.get_current_employee()
        if not current_employee:
            return (False, False, "not_logged_in")
        
        # Check if this is their shift
        if active_shift and active_shift['employee_name'] == current_employee:
            return (True, True, "shift_owner")
        
        # Can view but not edit other employee's shifts
        return (True, False, "different_employee")


class AccessControlManager:
    """Enforces role-based data visibility and feature access"""
    
    @staticmethod
    def filter_shifts(shifts, user_role='employee'):
        """
        Filter shifts based on user role.
        Employees see max 7 days, owners see all.
        """
        if user_role == 'owner':
            return shifts
        
        # Employee: limit to 7 days
        cutoff_date = (datetime.now() - timedelta(days=7)).strftime('%Y-%m-%d')
        return [s for s in shifts if s['shift_date'] >= cutoff_date]
    
    @staticmethod
    def can_access_feature(feature, user_role='employee'):
        """Check if user can access a feature"""
        restricted_features = ['analytics', 'money', 'admin', 'force_sign_out', 'audit_log']
        
        if user_role == 'owner':
            return True
        
        return feature not in restricted_features
    
    @staticmethod
    def filter_financial_data(data, user_role='employee'):
        """
        Remove financial aggregates for employee role.
        Owners see all data.
        """
        if user_role == 'owner':
            return data
        
        # Employee: remove financial aggregates
        filtered = data.copy()
        
        # Remove financial totals
        filtered.pop('total_pl', None)
        filtered.pop('total_sales', None)
        filtered.pop('total_refunds', None)
        filtered.pop('total_promos', None)
        filtered.pop('net_activity', None)
        filtered.pop('avg_pl', None)
        
        # Keep only counts
        # filtered keeps: total_shifts, total_customers, employee_leaderboard (without financial details)
        
        return filtered
    
    @staticmethod
    def get_max_date_range(user_role='employee'):
        """
        Get maximum days of history for role.
        Returns: 7 for employees, unlimited for owners
        """
        return None if user_role == 'owner' else 7
    
    @staticmethod
    def get_user_role():
        """Get current user's role from session"""
        if AuthenticationManager.is_owner():
            return 'owner'
        return 'employee'


def init_db():
    """Initialize all database tables"""
    conn = get_db_connection()
    cursor = conn.cursor()

    # Create shifts table
    asset_columns = ', '.join([f'asset_{i} REAL, vendor_{i} REAL DEFAULT 0' for i in range(1, NUM_ASSETS + 1)])

    cursor.execute(f'''
        CREATE TABLE IF NOT EXISTS shifts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            employee_name TEXT NOT NULL,
            shift_date TEXT NOT NULL,
            shift_time TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            {asset_columns},
            transaction_error REAL DEFAULT 0,
            total_refund REAL DEFAULT 0,
            notes TEXT,
            completed_by TEXT,
            force_completed INTEGER DEFAULT 0,
            discrepancy_flag INTEGER DEFAULT 0,
            discrepancy_details TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')

    # Create shift_customers table (links customers to shifts)
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS shift_customers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            shift_id INTEGER NOT NULL,
            customer_name TEXT NOT NULL,
            amount REAL NOT NULL,
            payment_method TEXT,
            sale_date TEXT NOT NULL,
            promo_amount REAL DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (shift_id) REFERENCES shifts (id)
        )
    ''')

    # Create shifts_archive table (same structure as shifts)
    cursor.execute(f'''
        CREATE TABLE IF NOT EXISTS shifts_archive (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            original_id INTEGER,
            employee_name TEXT NOT NULL,
            shift_date TEXT NOT NULL,
            shift_time TIMESTAMP,
            {asset_columns},
            transaction_error REAL DEFAULT 0,
            total_refund REAL DEFAULT 0,
            notes TEXT,
            archived_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')

    # Create shift_customers_archive table
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS shift_customers_archive (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            original_id INTEGER,
            shift_id INTEGER,
            customer_name TEXT NOT NULL,
            amount REAL NOT NULL,
            payment_method TEXT,
            sale_date TEXT NOT NULL,
            promo_amount REAL DEFAULT 0,
            archived_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')

    # Create account_balances table (for Money tab)
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS account_balances (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account TEXT NOT NULL,
            confirmed_balance REAL NOT NULL,
            expected_balance REAL NOT NULL,
            difference REAL NOT NULL,
            confirmed_date TEXT NOT NULL,
            confirmed_by TEXT,
            notes TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')

    # Create account_expenses table (for Money tab)
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS account_expenses (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account TEXT NOT NULL,
            amount REAL NOT NULL,
            expense_type TEXT NOT NULL,
            reason TEXT NOT NULL,
            expense_date TEXT NOT NULL,
            created_by TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')

    # Create customer_followups table (for tracking follow-up actions)
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS customer_followups (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            customer_name TEXT NOT NULL,
            followup_date TEXT NOT NULL,
            followup_note TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')

    # Create activity_logs table (for tracking critical actions)
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS activity_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            action_type TEXT NOT NULL,
            entity_type TEXT NOT NULL,
            entity_name TEXT NOT NULL,
            employee_name TEXT,
            reason TEXT,
            details TEXT,
            action_date TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')

    # Create reconciliations table (for Money tab calculator)
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS reconciliations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            start_date TEXT NOT NULL,
            end_date TEXT NOT NULL,
            days_count INTEGER DEFAULT 1,
            shifts_count INTEGER DEFAULT 0,
            asset_pl REAL DEFAULT 0,
            transaction_error REAL DEFAULT 0,
            net_pl REAL DEFAULT 0,
            total_sales REAL DEFAULT 0,
            total_promos REAL DEFAULT 0,
            total_refunds REAL DEFAULT 0,
            net_sales REAL DEFAULT 0,
            card_amount REAL DEFAULT 0,
            cash_amount REAL DEFAULT 0,
            bank_amount REAL DEFAULT 0,
            wallet_amount REAL DEFAULT 0,
            your_total REAL NOT NULL,
            discrepancy REAL NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')

    # Migration: Add promo_amount column to existing tables if it doesn't exist
    try:
        # Check if promo_amount column exists in shift_customers
        cursor.execute("PRAGMA table_info(shift_customers)")
        columns = [col[1] for col in cursor.fetchall()]
        if 'promo_amount' not in columns:
            cursor.execute('ALTER TABLE shift_customers ADD COLUMN promo_amount REAL DEFAULT 0')
            print("✅ Added promo_amount column to shift_customers")
    except Exception as e:
        print(f"Note: {e}")

    try:
        # Check if promo_amount column exists in shift_customers_archive
        cursor.execute("PRAGMA table_info(shift_customers_archive)")
        columns = [col[1] for col in cursor.fetchall()]
        if 'promo_amount' not in columns:
            cursor.execute('ALTER TABLE shift_customers_archive ADD COLUMN promo_amount REAL DEFAULT 0')
            print("✅ Added promo_amount column to shift_customers_archive")
    except Exception as e:
        print(f"Note: {e}")

    # Migration: Add expense columns to reconciliations table
    try:
        cursor.execute("PRAGMA table_info(reconciliations)")
        columns = [col[1] for col in cursor.fetchall()]
        if 'expense_amount' not in columns:
            cursor.execute('ALTER TABLE reconciliations ADD COLUMN expense_amount REAL DEFAULT 0')
            print("✅ Added expense_amount column to reconciliations")
        if 'expense_comment' not in columns:
            cursor.execute('ALTER TABLE reconciliations ADD COLUMN expense_comment TEXT')
            print("✅ Added expense_comment column to reconciliations")
    except Exception as e:
        print(f"Note: {e}")

    # Create active_shifts table (for active shift system)
    asset_start_columns = ', '.join([f'asset_{i}_start REAL DEFAULT 0' for i in range(1, NUM_ASSETS + 1)])
    cursor.execute(f'''
        CREATE TABLE IF NOT EXISTS active_shifts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            employee_name TEXT NOT NULL,
            shift_date TEXT NOT NULL,
            start_time TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            {asset_start_columns},
            notes TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            last_updated TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')

    # Create active_shift_customers table (for tracking customers during active shifts)
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS active_shift_customers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            active_shift_id INTEGER NOT NULL,
            customer_name TEXT NOT NULL,
            amount REAL NOT NULL,
            payment_method TEXT NOT NULL,
            sale_date TEXT NOT NULL,
            promo_amount REAL DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (active_shift_id) REFERENCES active_shifts (id) ON DELETE CASCADE
        )
    ''')

    # Create audit_log table (for tracking all modifications)
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS audit_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            entity_type TEXT NOT NULL,
            entity_id INTEGER NOT NULL,
            action_type TEXT NOT NULL,
            field_name TEXT,
            old_value TEXT,
            new_value TEXT,
            user_identifier TEXT,
            timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            details TEXT
        )
    ''')

    # Create admin_credentials table (for owner authentication)
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS admin_credentials (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            password_hash TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')

    # Create employee_credentials table (for employee authentication)
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS employee_credentials (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            employee_name TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            is_active BOOLEAN DEFAULT 1,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')

    # Create indexes for performance (wrapped in try/except to handle missing columns gracefully)
    try:
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_active_shifts_employee ON active_shifts(employee_name)')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_active_shift_customers_shift ON active_shift_customers(active_shift_id)')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_shifts_completed_by ON shifts(completed_by)')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_shifts_date ON shifts(shift_date)')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_audit_log_entity ON audit_log(entity_type, entity_id)')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_audit_log_timestamp ON audit_log(timestamp)')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_employee_name ON employee_credentials(employee_name)')
    except Exception as e:
        print(f"Note (index): {e}")

    # Migration: Add new columns to shifts table if they don't exist
    try:
        cursor.execute("PRAGMA table_info(shifts)")
        shifts_columns = [col[1] for col in cursor.fetchall()]
        
        if 'completed_by' not in shifts_columns:
            cursor.execute('ALTER TABLE shifts ADD COLUMN completed_by TEXT')
            print("✅ Added completed_by column to shifts")
        
        if 'force_completed' not in shifts_columns:
            cursor.execute('ALTER TABLE shifts ADD COLUMN force_completed BOOLEAN DEFAULT 0')
            print("✅ Added force_completed column to shifts")
        
        if 'discrepancy_flag' not in shifts_columns:
            cursor.execute('ALTER TABLE shifts ADD COLUMN discrepancy_flag BOOLEAN DEFAULT 0')
            print("✅ Added discrepancy_flag column to shifts")
        
        if 'discrepancy_details' not in shifts_columns:
            cursor.execute('ALTER TABLE shifts ADD COLUMN discrepancy_details TEXT')
            print("✅ Added discrepancy_details column to shifts")
    except Exception as e:
        print(f"Note: {e}")

    # Migration: Add total_refund column to shifts and shifts_archive if it doesn't exist
    try:
        cursor.execute("PRAGMA table_info(shifts)")
        columns = [col[1] for col in cursor.fetchall()]
        if 'total_refund' not in columns:
            cursor.execute('ALTER TABLE shifts ADD COLUMN total_refund REAL DEFAULT 0')
            print("✅ Added total_refund column to shifts")
    except Exception as e:
        print(f"Note: {e}")

    try:
        cursor.execute("PRAGMA table_info(shifts_archive)")
        columns = [col[1] for col in cursor.fetchall()]
        if 'total_refund' not in columns:
            cursor.execute('ALTER TABLE shifts_archive ADD COLUMN total_refund REAL DEFAULT 0')
            print("✅ Added total_refund column to shifts_archive")
    except Exception as e:
        print(f"Note: {e}")

    # Migration: Add total_refunds column to reconciliations if it doesn't exist
    try:
        cursor.execute("PRAGMA table_info(reconciliations)")
        columns = [col[1] for col in cursor.fetchall()]
        if 'total_refunds' not in columns:
            cursor.execute('ALTER TABLE reconciliations ADD COLUMN total_refunds REAL DEFAULT 0')
            print("✅ Added total_refunds column to reconciliations")
    except Exception as e:
        print(f"Note: {e}")

    conn.commit()
    conn.close()
    print("✅ All database tables initialized!")


def get_shift_by_id(shift_id):
    """Get specific shift by ID"""
    conn = get_db_connection()
    shift = conn.execute('SELECT * FROM shifts WHERE id = ?', (shift_id,)).fetchone()
    conn.close()
    return shift


def get_latest_shift():
    """Get the most recent shift entry"""
    conn = get_db_connection()
    shift = conn.execute(
        'SELECT * FROM shifts ORDER BY shift_time DESC LIMIT 1'
    ).fetchone()
    conn.close()
    return shift


def get_all_shifts(limit=50):
    """Get all shifts for history view"""
    conn = get_db_connection()
    shifts = conn.execute(
        'SELECT * FROM shifts ORDER BY shift_time DESC LIMIT ?',
        (limit,)
    ).fetchall()
    conn.close()
    return shifts


def get_previous_shift_for_comparison(shift_id):
    """Get the shift that came before this one"""
    conn = get_db_connection()
    shift = conn.execute(
        'SELECT * FROM shifts WHERE id < ? ORDER BY shift_time DESC LIMIT 1',
        (shift_id,)
    ).fetchone()
    conn.close()
    return shift


def calculate_shift_pl(current_shift, previous_shift):
    """Calculate P/L for the shift with detailed breakdown and two-phase validation"""
    if not previous_shift:
        return None

    results = {
        'assets': [],
        'total_pl': 0,
        'total_current': 0,
        'total_previous': 0,
        'total_vendor': 0
    }

    for i in range(1, NUM_ASSETS + 1):
        asset_key = f'asset_{i}'
        vendor_key = f'vendor_{i}'

        current_val = current_shift[asset_key] if current_shift[asset_key] is not None else 0
        previous_val = previous_shift[asset_key] if previous_shift[asset_key] is not None else 0
        vendor_add = current_shift[vendor_key] if current_shift[vendor_key] is not None else 0

        # CORRECT FORMULA: P/L = (Previous + Vendor) - Current
        expected = previous_val + vendor_add
        asset_pl = expected - current_val

        percentage = (asset_pl / expected * 100) if expected != 0 else 0

        results['assets'].append({
            'number': i,
            'name': ASSET_NAMES[i],
            'current': current_val,
            'previous': previous_val,
            'vendor': vendor_add,
            'expected': expected,
            'pl': asset_pl,
            'percentage': percentage,
            'is_profit': asset_pl >= 0
        })

        results['total_current'] += current_val
        results['total_previous'] += previous_val
        results['total_vendor'] += vendor_add
        results['total_pl'] += asset_pl

    # Add transaction error
    results['transaction_error'] = current_shift['transaction_error'] if current_shift['transaction_error'] else 0
    results['net_pl'] = results['total_pl'] - results['transaction_error']
    results['total_expected'] = results['total_previous'] + results['total_vendor']

    return results


def validate_shift_sales(current_shift, previous_shift, customer_sales, customer_promos, refund):
    """
    Two-Phase Validation for a single shift
    Returns validation results with phase1_passed flag and expected_cash_pl
    """
    if not previous_shift:
        return {
            'phase1_passed': None,
            'validation_status': 'no_baseline',
            'validation_message': 'No previous shift for comparison',
            'implied_stock_out': 0,
            'reported_stock_out': 0,
            'stock_delta': 0,
            'expected_cash_pl': None,
            'asset_pl': 0
        }
    
    # Calculate totals
    starting_total = 0
    ending_total = 0
    total_vendor = 0
    
    for i in range(1, NUM_ASSETS + 1):
        asset_key = f'asset_{i}'
        vendor_key = f'vendor_{i}'
        
        starting_total += previous_shift[asset_key] if previous_shift[asset_key] is not None else 0
        ending_total += current_shift[asset_key] if current_shift[asset_key] is not None else 0
        total_vendor += current_shift[vendor_key] if current_shift[vendor_key] is not None else 0
    
    # PHASE 1: SALE COMPLETENESS CHECK
    implied_stock_out = (starting_total + total_vendor + refund) - ending_total
    reported_stock_out = customer_sales + customer_promos
    stock_delta = implied_stock_out - reported_stock_out
    
    phase1_passed = abs(stock_delta) < 0.01
    
    # PHASE 2: EXPECTED CASH P/L
    if phase1_passed:
        expected_cash_pl = customer_sales - refund
        validation_status = "complete"
        validation_message = "✓ All sales accounted for"
    else:
        expected_cash_pl = None
        validation_status = "incomplete"
        if stock_delta > 0:
            validation_message = f"⚠️ Missing ${stock_delta:.2f} in sales"
        else:
            validation_message = f"⚠️ Over-reported ${abs(stock_delta):.2f}"
    
    # ASSET P/L (Independent Cross-Check)
    asset_pl = (starting_total + total_vendor) - ending_total
    
    return {
        'phase1_passed': phase1_passed,
        'validation_status': validation_status,
        'validation_message': validation_message,
        'implied_stock_out': implied_stock_out,
        'reported_stock_out': reported_stock_out,
        'stock_delta': stock_delta,
        'expected_cash_pl': expected_cash_pl,
        'asset_pl': asset_pl
    }


def group_shifts_by_day(shifts_with_calc):
    """Group shifts by day and calculate daily summaries"""
    from collections import defaultdict
    
    daily_groups = defaultdict(list)
    
    for item in shifts_with_calc:
        date = item['shift']['shift_date']
        daily_groups[date].append(item)
    
    # Calculate daily summaries
    result = []
    for date in sorted(daily_groups.keys(), reverse=True):
        day_shifts = daily_groups[date]
        
        # Calculate daily total — use total_pl (asset P/L), not net_pl (which incorrectly subtracts transaction errors)
        daily_pl = sum([item['calc']['total_pl'] for item in day_shifts if item['calc']])
        
        result.append({
            'date': date,
            'shifts': day_shifts,
            'daily_pl': daily_pl,
            'shift_count': len(day_shifts)
        })
    
    return result


def group_archived_shifts_by_week(archived_shifts):
    """Group archived shifts by week and calculate weekly summaries with P/L and detailed metrics"""
    from collections import defaultdict
    from datetime import datetime, timedelta
    import calendar
    
    weekly_groups = defaultdict(list)
    
    for shift in archived_shifts:
        # Parse the shift date
        shift_date = datetime.strptime(shift['shift_date'], '%Y-%m-%d')
        
        # Get the Monday of that week (ISO week start)
        week_start = shift_date - timedelta(days=shift_date.weekday())
        week_end = week_start + timedelta(days=6)
        
        week_key = f"{week_start.strftime('%Y-%m-%d')} to {week_end.strftime('%Y-%m-%d')}"
        weekly_groups[week_key].append(shift)
    
    # Pre-fetch all customer data for all weeks in one pass to avoid N+1 DB connections
    all_week_ranges = list(weekly_groups.keys())
    if all_week_ranges:
        all_start = min(r.split(' to ')[0] for r in all_week_ranges)
        all_end = max(r.split(' to ')[1] for r in all_week_ranges)
        conn = get_db_connection()
        all_customer_data = conn.execute('''
            SELECT 
                sale_date,
                COUNT(DISTINCT customer_name) as unique_customers,
                COUNT(*) as total_sales,
                SUM(amount) as total_amount,
                AVG(amount) as avg_amount,
                customer_name,
                amount
            FROM shift_customers_archive
            WHERE sale_date >= ? AND sale_date <= ?
        ''', (all_start, all_end)).fetchall()
        conn.close()
    else:
        all_customer_data = []

    # Calculate weekly summaries with P/L and enhanced metrics
    result = []
    for week_range in sorted(weekly_groups.keys(), reverse=True):
        week_shifts = weekly_groups[week_range]
        
        # Sort shifts by date
        week_shifts_sorted = sorted(week_shifts, key=lambda x: x['shift_date'])
        
        # Get first and last shift of the week
        first_shift = week_shifts_sorted[0]
        last_shift = week_shifts_sorted[-1]
        
        # Calculate P/L for the week (last - first)
        week_calc = calculate_shift_pl(last_shift, first_shift) if len(week_shifts_sorted) > 1 else None
        
        # Calculate employee performance
        employee_performance = {}
        shift_details = []
        
        for i, shift in enumerate(week_shifts_sorted):
            employee = shift['employee_name']
            
            # Initialize employee stats
            if employee not in employee_performance:
                employee_performance[employee] = {
                    'name': employee,
                    'shift_count': 0,
                    'total_pl': 0,
                    'shifts': []
                }
            
            # Calculate P/L for this individual shift
            if i > 0:
                previous_shift = week_shifts_sorted[i - 1]
                shift_calc = calculate_shift_pl(shift, previous_shift)
                shift_pl = shift_calc['total_pl'] if shift_calc else 0
            else:
                shift_pl = 0  # First shift has no P/L
            
            employee_performance[employee]['shift_count'] += 1
            employee_performance[employee]['total_pl'] += shift_pl
            employee_performance[employee]['shifts'].append({
                'date': shift['shift_date'],
                'pl': shift_pl
            })
            
            # Add to shift details
            shift_details.append({
                'date': shift['shift_date'],
                'employee': employee,
                'pl': shift_pl,
                'shift_id': shift['id']
            })
        
        # Calculate percentages and averages for employees
        total_week_pl = week_calc['total_pl'] if week_calc else 0
        for employee in employee_performance.values():
            employee['avg_pl'] = employee['total_pl'] / employee['shift_count'] if employee['shift_count'] > 0 else 0
            employee['percentage'] = (employee['total_pl'] / total_week_pl * 100) if total_week_pl != 0 else 0
        
        # Sort employees by total P/L
        employee_leaderboard = sorted(employee_performance.values(), key=lambda x: x['total_pl'], reverse=True)
        
        # Calculate asset performance ranking
        asset_performance = []
        if week_calc:
            for asset in week_calc['assets']:
                asset_performance.append({
                    'name': asset['name'],
                    'pl': asset['pl'],
                    'percentage': asset['percentage'],
                    'is_profit': asset['is_profit']
                })
            # Sort by P/L (best to worst)
            asset_performance = sorted(asset_performance, key=lambda x: x['pl'], reverse=True)
        
        # Filter pre-fetched customer data for this week's date range
        week_start_date = week_range.split(' to ')[0]
        week_end_date = week_range.split(' to ')[1]
        
        week_rows = [r for r in all_customer_data if week_start_date <= r['sale_date'] <= week_end_date]
        
        unique_customers = len(set(r['customer_name'] for r in week_rows))
        total_sales_count = len(week_rows)
        total_amount = sum(r['amount'] or 0 for r in week_rows)
        avg_amount = (total_amount / total_sales_count) if total_sales_count > 0 else 0
        
        # Build a sqlite3.Row-compatible dict for customer_data
        customer_data = {
            'unique_customers': unique_customers,
            'total_sales': total_sales_count,
            'total_amount': total_amount,
            'avg_amount': avg_amount,
        }
        
        # Top buyers from pre-fetched data
        buyer_totals = {}
        for r in week_rows:
            name = r['customer_name']
            if name not in buyer_totals:
                buyer_totals[name] = {'customer_name': name, 'total_purchased': 0, 'sale_count': 0}
            buyer_totals[name]['total_purchased'] += r['amount'] or 0
            buyer_totals[name]['sale_count'] += 1
        top_buyers = sorted(buyer_totals.values(), key=lambda x: x['total_purchased'], reverse=True)[:5]
        
        # Calculate day-of-week performance
        day_performance = defaultdict(lambda: {'shifts': 0, 'total_pl': 0})
        for i, shift in enumerate(week_shifts_sorted):
            if i > 0:
                previous_shift = week_shifts_sorted[i - 1]
                shift_calc = calculate_shift_pl(shift, previous_shift)
                shift_pl = shift_calc['total_pl'] if shift_calc else 0
                
                shift_date = datetime.strptime(shift['shift_date'], '%Y-%m-%d')
                day_name = calendar.day_name[shift_date.weekday()]
                
                day_performance[day_name]['shifts'] += 1
                day_performance[day_name]['total_pl'] += shift_pl
        
        # Calculate averages for days
        for day in day_performance.values():
            day['avg_pl'] = day['total_pl'] / day['shifts'] if day['shifts'] > 0 else 0
        
        # Find best and worst shifts
        shifts_with_pl = [s for s in shift_details if s['pl'] != 0]
        best_shift = max(shifts_with_pl, key=lambda x: x['pl']) if shifts_with_pl else None
        worst_shift = min(shifts_with_pl, key=lambda x: x['pl']) if shifts_with_pl else None
        
        # Parse dates for better labeling
        start_date = datetime.strptime(week_range.split(' to ')[0], '%Y-%m-%d')
        end_date = datetime.strptime(week_range.split(' to ')[1], '%Y-%m-%d')
        
        # Get week number in month
        week_of_month = (start_date.day - 1) // 7 + 1
        week_labels = {1: 'First', 2: 'Second', 3: 'Third', 4: 'Fourth', 5: 'Fifth'}
        week_label = week_labels.get(week_of_month, str(week_of_month))
        
        # Format: "First Week of January 2026 (Jan 1-7)"
        month_name = calendar.month_name[start_date.month]
        short_month = calendar.month_abbr[start_date.month]
        week_display = f"{week_label} Week of {month_name} {start_date.year} ({short_month} {start_date.day}-{end_date.day})"
        
        result.append({
            'week_range': week_range,
            'week_display': week_display,
            'shifts': week_shifts_sorted,
            'shift_count': len(week_shifts),
            'employees': list(set([s['employee_name'] for s in week_shifts])),
            'first_shift': first_shift,
            'last_shift': last_shift,
            'week_calc': week_calc,
            'employee_performance': employee_leaderboard,
            'asset_performance': asset_performance,
            'shift_details': shift_details,
            'customer_data': {
                'unique_customers': customer_data['unique_customers'] or 0,
                'total_sales': customer_data['total_sales'] or 0,
                'total_amount': customer_data['total_amount'] or 0,
                'avg_amount': customer_data['avg_amount'] or 0
            },
            'top_buyers': [dict(d) for d in top_buyers],
            'day_performance': dict(day_performance),
            'best_shift': best_shift,
            'worst_shift': worst_shift
        })
    
    return result


def group_weeks_by_month(grouped_by_week):
    """Group weeks by month and calculate monthly summaries"""
    from collections import defaultdict
    from datetime import datetime
    import calendar
    
    monthly_groups = defaultdict(list)
    
    for week_group in grouped_by_week:
        # Parse the week start date
        week_start_str = week_group['week_range'].split(' to ')[0]
        week_start = datetime.strptime(week_start_str, '%Y-%m-%d')
        
        # Group by year-month
        month_key = week_start.strftime('%Y-%m')
        monthly_groups[month_key].append(week_group)
    
    # Calculate monthly summaries
    result = []
    for month_key in sorted(monthly_groups.keys(), reverse=True):
        month_weeks = monthly_groups[month_key]
        
        # Parse month for display
        month_date = datetime.strptime(month_key, '%Y-%m')
        month_name = calendar.month_name[month_date.month]
        year = month_date.year
        
        # Calculate total P/L for the month
        total_pl = sum([week['week_calc']['total_pl'] for week in month_weeks if week.get('week_calc')])
        total_shifts = sum([week['shift_count'] for week in month_weeks])
        
        result.append({
            'month_key': month_key,
            'month_display': f"{month_name} {year}",
            'weeks': month_weeks,
            'week_count': len(month_weeks),
            'total_shifts': total_shifts,
            'total_pl': total_pl
        })
    
    return result


def get_shift_customers(shift_id):
    """Get all customers for a specific shift"""
    conn = get_db_connection()
    customers = conn.execute(
        'SELECT * FROM shift_customers WHERE shift_id = ? ORDER BY created_at',
        (shift_id,)
    ).fetchall()
    conn.close()
    return customers


def get_all_customers_with_last_sale():
    """Get all unique customers with their last sale info"""
    conn = get_db_connection()
    customers = conn.execute('''
        SELECT 
            customer_name,
            MAX(sale_date) as last_sale_date,
            amount as last_amount,
            payment_method as last_payment_method,
            COUNT(*) as total_sales,
            SUM(amount) as total_amount
        FROM shift_customers
        GROUP BY customer_name
        ORDER BY last_sale_date DESC
    ''').fetchall()
    conn.close()
    return customers


def get_inactive_customers(days=7):
    """Get customers who haven't purchased in X days"""
    cutoff_date = (datetime.now() - timedelta(days=days)).strftime('%Y-%m-%d')
    conn = get_db_connection()
    customers = conn.execute('''
        SELECT 
            customer_name,
            MAX(sale_date) as last_sale_date,
            amount as last_amount,
            payment_method as last_payment_method,
            COUNT(*) as total_sales
        FROM shift_customers
        GROUP BY customer_name
        HAVING last_sale_date < ?
        ORDER BY last_sale_date DESC
    ''', (cutoff_date,)).fetchall()
    conn.close()
    return customers


def get_analytics_data():
    """Get analytics data for dashboard"""
    conn = get_db_connection()
    
    # Get all shifts with calculations
    shifts = get_all_shifts(limit=1000)
    
    analytics = {
        'pl_trend': [],
        'asset_performance': {},
        'employee_performance': {},
        'customer_stats': {
            'total': 0,
            'active_7d': 0,
            'active_30d': 0,
            'retention_rate': 0
        },
        'alerts': []
    }
    
    # Calculate P/L trend (last 30 days)
    # Skip the very first shift (last in list) - it's the baseline
    for i, shift in enumerate(shifts[:30]):
        if i < len(shifts) - 1 and i + 1 < len(shifts) - 1:
            previous = shifts[i + 1]
            calc = calculate_shift_pl(shift, previous)
            if calc:
                analytics['pl_trend'].append({
                    'date': shift['shift_date'],
                    'pl': calc['total_pl']
                })
    
    # Calculate asset performance
    for i, shift in enumerate(shifts):
        if i < len(shifts) - 1 and i + 1 < len(shifts) - 1:
            previous = shifts[i + 1]
            calc = calculate_shift_pl(shift, previous)
            if calc:
                for asset in calc['assets']:
                    if asset['name'] not in analytics['asset_performance']:
                        analytics['asset_performance'][asset['name']] = {
                            'total_pl': 0,
                            'count': 0
                        }
                    if asset['pl'] != 0:
                        analytics['asset_performance'][asset['name']]['total_pl'] += asset['pl']
                        analytics['asset_performance'][asset['name']]['count'] += 1
    
    # Sort assets by performance
    analytics['top_assets'] = sorted(
        [{'name': k, 'pl': v['total_pl'], 'count': v['count']} 
         for k, v in analytics['asset_performance'].items()],
        key=lambda x: x['pl'],
        reverse=True
    )[:5]
    
    # Customer stats
    all_customers = conn.execute('SELECT COUNT(DISTINCT customer_name) FROM shift_customers').fetchone()[0]
    active_7d = len(get_inactive_customers(7))
    active_30d = len(get_inactive_customers(30))
    
    analytics['customer_stats']['total'] = all_customers
    analytics['customer_stats']['active_7d'] = all_customers - active_7d
    analytics['customer_stats']['active_30d'] = all_customers - active_30d
    if all_customers > 0:
        analytics['customer_stats']['retention_rate'] = ((all_customers - active_30d) / all_customers) * 100
    
    # Generate alerts
    if len(analytics['pl_trend']) >= 7:
        recent_avg = sum([x['pl'] for x in analytics['pl_trend'][:7]]) / 7
        older_avg = sum([x['pl'] for x in analytics['pl_trend'][7:14]]) / 7 if len(analytics['pl_trend']) >= 14 else recent_avg
        
        if recent_avg < older_avg * 0.7:
            analytics['alerts'].append({
                'type': 'warning',
                'message': f'⚠️ P/L down {abs(((recent_avg - older_avg) / older_avg) * 100):.0f}% from last week'
            })
    
    inactive_30d = get_inactive_customers(30)
    if len(inactive_30d) >= 3:
        analytics['alerts'].append({
            'type': 'info',
            'message': f'🔔 {len(inactive_30d)} customers haven\'t purchased in 30+ days'
        })
    
    conn.close()
    return analytics


def get_analytics_data_filtered(start_date, end_date):
    """Get analytics data for specific date range with complete asset performance"""
    conn = get_db_connection()
    
    # Get shifts within date range
    shifts = conn.execute(
        'SELECT * FROM shifts WHERE shift_date >= ? AND shift_date <= ? ORDER BY shift_time DESC',
        (start_date, end_date)
    ).fetchall()
    
    analytics = {
        'pl_trend': [],
        'asset_performance': {},
        'complete_asset_performance': [],
        'category_popularity': {},
        'vendor_additions': {},
        'employee_performance': {},
        'customer_stats': {
            'total': 0,
            'active_7d': 0,
            'active_30d': 0,
            'retention_rate': 0
        },
        'alerts': []
    }
    
    # Calculate P/L trend for date range
    # Skip the very first shift (last in list) - it's the baseline
    for i, shift in enumerate(shifts):
        if i < len(shifts) - 1 and i + 1 < len(shifts) - 1:
            previous = shifts[i + 1]
            calc = calculate_shift_pl(shift, previous)
            if calc:
                analytics['pl_trend'].append({
                    'date': shift['shift_date'],
                    'pl': calc['total_pl']
                })
    
    # Initialize complete asset tracking
    complete_assets = {}
    for i in range(1, NUM_ASSETS + 1):
        asset_name = ASSET_NAMES[i]
        complete_assets[asset_name] = {
            'name': asset_name,
            'pl': 0,
            'percentage': 0,
            'total_vendor_added': 0
        }
    
    # Calculate asset performance - ONLY P/L and Vendor totals
    for i, shift in enumerate(shifts):
        if i < len(shifts) - 1 and i + 1 < len(shifts) - 1:
            previous = shifts[i + 1]
            calc = calculate_shift_pl(shift, previous)
            if calc:
                for asset in calc['assets']:
                    asset_name = asset['name']
                    
                    # Accumulate P/L
                    complete_assets[asset_name]['pl'] += asset['pl']
                    
                    # Track vendor additions
                    if asset['vendor'] > 0:
                        complete_assets[asset_name]['total_vendor_added'] += asset['vendor']
                    
                    # Old tracking for compatibility
                    if asset_name not in analytics['asset_performance']:
                        analytics['asset_performance'][asset_name] = {
                            'total_pl': 0,
                            'count': 0
                        }
                    if asset['pl'] != 0:
                        analytics['asset_performance'][asset_name]['total_pl'] += asset['pl']
                        analytics['asset_performance'][asset_name]['count'] += 1
    
    # Calculate percentages and prepare complete asset performance list
    total_pl = sum([a['pl'] for a in complete_assets.values()])
    total_vendor = sum([a['total_vendor_added'] for a in complete_assets.values()])
    
    # Calculate percentage based on absolute values (contribution to total activity)
    total_pl_abs = sum([abs(a['pl']) for a in complete_assets.values()])
    
    for asset in complete_assets.values():
        if total_pl_abs != 0:
            # Use absolute value to show contribution regardless of profit/loss direction
            asset['percentage'] = (abs(asset['pl']) / total_pl_abs) * 100
        else:
            asset['percentage'] = 0
    
    # Sort by P/L (best to worst)
    analytics['complete_asset_performance'] = sorted(
        complete_assets.values(),
        key=lambda x: x['pl'],
        reverse=True
    )
    
    # Add totals
    analytics['total_pl'] = total_pl
    analytics['total_vendor'] = total_vendor
    
    # Vendor additions (sorted by total vendor added)
    analytics['vendor_additions'] = sorted(
        [{'name': a['name'], 'total_vendor': a['total_vendor_added']} 
         for a in complete_assets.values() if a['total_vendor_added'] > 0],
        key=lambda x: x['total_vendor'],
        reverse=True
    )
    
    # Sort assets by performance (old format for compatibility)
    analytics['top_assets'] = sorted(
        [{'name': k, 'pl': v['total_pl'], 'count': v['count']} 
         for k, v in analytics['asset_performance'].items()],
        key=lambda x: x['pl'],
        reverse=True
    )[:5]
    
    # Calculate employee performance for date range
    employee_stats = {}
    for i, shift in enumerate(shifts):
        employee = shift['employee_name']
        if employee not in employee_stats:
            employee_stats[employee] = {'name': employee, 'total_pl': 0, 'shift_count': 0}
        
        if i < len(shifts) - 1 and i + 1 < len(shifts) - 1:
            previous = shifts[i + 1]
            calc = calculate_shift_pl(shift, previous)
            if calc:
                employee_stats[employee]['total_pl'] += calc['total_pl']
        
        employee_stats[employee]['shift_count'] += 1
    
    analytics['employee_leaderboard'] = sorted(
        employee_stats.values(),
        key=lambda x: x['total_pl'],
        reverse=True
    )
    
    # Customer stats (still use overall, not date-filtered)
    all_customers = conn.execute('SELECT COUNT(DISTINCT customer_name) FROM shift_customers').fetchone()[0]
    active_7d = len(get_inactive_customers(7))
    active_30d = len(get_inactive_customers(30))
    
    analytics['customer_stats']['total'] = all_customers
    analytics['customer_stats']['active_7d'] = all_customers - active_7d
    analytics['customer_stats']['active_30d'] = all_customers - active_30d
    if all_customers > 0:
        analytics['customer_stats']['retention_rate'] = ((all_customers - active_30d) / all_customers) * 100
    
    # NEW: Refund trends over time
    refund_by_date = {}
    for shift in shifts:
        date = shift['shift_date']
        refund = shift['total_refund'] if shift['total_refund'] else 0
        if date not in refund_by_date:
            refund_by_date[date] = 0
        refund_by_date[date] += refund
    
    analytics['refund_trend'] = [{'date': date, 'amount': amount} for date, amount in sorted(refund_by_date.items())]
    
    # NEW: Sale trends over time (from customer data)
    sale_by_date = conn.execute('''
        SELECT sale_date, SUM(amount) as total_sales, SUM(promo_amount) as total_promos
        FROM shift_customers
        WHERE sale_date >= ? AND sale_date <= ?
        GROUP BY sale_date
        ORDER BY sale_date
    ''', (start_date, end_date)).fetchall()
    
    analytics['sale_trend'] = [{'date': row['sale_date'], 'sales': row['total_sales'], 'promos': row['total_promos']} for row in sale_by_date]
    
    # NEW: Promo distribution by payment method
    promo_by_method = conn.execute('''
        SELECT payment_method, SUM(promo_amount) as total_promo, COUNT(*) as count
        FROM shift_customers
        WHERE sale_date >= ? AND sale_date <= ?
        GROUP BY payment_method
    ''', (start_date, end_date)).fetchall()
    
    analytics['promo_by_method'] = [{'method': row['payment_method'], 'total': row['total_promo'], 'count': row['count']} for row in promo_by_method]
    
    # NEW: Payment method preferences
    payment_methods = conn.execute('''
        SELECT payment_method, COUNT(*) as count, SUM(amount) as total_amount
        FROM shift_customers
        WHERE sale_date >= ? AND sale_date <= ?
        GROUP BY payment_method
        ORDER BY count DESC
    ''', (start_date, end_date)).fetchall()
    
    analytics['payment_methods'] = [{'method': row['payment_method'], 'count': row['count'], 'total': row['total_amount']} for row in payment_methods]
    
    conn.close()
    return analytics


def preview_archive(date_str):
    """Preview what will be archived (deprecated - use preview_archive_range)"""
    conn = get_db_connection()
    shifts = conn.execute(
        'SELECT * FROM shifts WHERE shift_date < ? ORDER BY shift_date',
        (date_str,)
    ).fetchall()
    conn.close()
    
    if not shifts:
        return None
    
    return {
        'count': len(shifts),
        'oldest_date': shifts[0]['shift_date'],
        'newest_date': shifts[-1]['shift_date'],
        'employees': list(set([s['employee_name'] for s in shifts]))
    }


def archive_shifts_before_date(date_str):
    """Archive all shifts before a specific date (deprecated - use archive_shifts_date_range)"""
    conn = get_db_connection()
    cursor = conn.cursor()

    try:
        # Get shifts to archive
        shifts_to_archive = cursor.execute(
            'SELECT * FROM shifts WHERE shift_date < ?',
            (date_str,)
        ).fetchall()

        archived_count = 0

        for shift in shifts_to_archive:
            # Insert into archive
            asset_cols = ', '.join([f'asset_{i}, vendor_{i}' for i in range(1, NUM_ASSETS + 1)])
            asset_vals = []
            for i in range(1, NUM_ASSETS + 1):
                asset_vals.append(shift[f'asset_{i}'])
                asset_vals.append(shift[f'vendor_{i}'])

            cursor.execute(f'''
                INSERT INTO shifts_archive (
                    original_id, employee_name, shift_date, shift_time,
                    {asset_cols}, transaction_error, notes
                ) VALUES (?, ?, ?, ?, {', '.join(['?' for _ in range(NUM_ASSETS * 2)])}, ?, ?)
            ''', [shift['id'], shift['employee_name'], shift['shift_date'],
                  shift['shift_time']] + asset_vals + [shift['transaction_error'], shift['notes']])

            # Archive related customers
            customers = cursor.execute(
                'SELECT * FROM shift_customers WHERE shift_id = ?',
                (shift['id'],)
            ).fetchall()

            for customer in customers:
                cursor.execute('''
                    INSERT INTO shift_customers_archive (
                        original_id, shift_id, customer_name, amount, payment_method, sale_date, promo_amount
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ''', (customer['id'], customer['shift_id'], customer['customer_name'],
                      customer['amount'], customer['payment_method'], customer['sale_date'],
                      customer['promo_amount'] if customer['promo_amount'] is not None else 0))

            # Delete customers first (foreign key constraint)
            cursor.execute('DELETE FROM shift_customers WHERE shift_id = ?', (shift['id'],))

            # Delete shift
            cursor.execute('DELETE FROM shifts WHERE id = ?', (shift['id'],))

            archived_count += 1

        conn.commit()
        return archived_count

    except Exception as e:
        conn.rollback()
        raise e
    finally:
        conn.close()


def get_dashboard_stats():
    """Get overall stats for dashboard"""
    conn = get_db_connection()

    # Get all shifts with their calculations
    shifts = get_all_shifts(limit=1000)

    stats = {
        'total_shifts': len(shifts),
        'total_pl': 0,
        'employee_stats': {}
    }

    for i, shift in enumerate(shifts):
        employee = shift['employee_name']

        if employee not in stats['employee_stats']:
            stats['employee_stats'][employee] = {
                'name': employee,
                'total_pl': 0,
                'shift_count': 0,
                'avg_pl': 0
            }

        # Calculate P/L if there's a previous shift
        # Skip the very first shift (last in list) - it's the baseline
        if i < len(shifts) - 1 and i + 1 < len(shifts) - 1:
            previous = shifts[i + 1]
            calc = calculate_shift_pl(shift, previous)
            if calc:
                total_pl = calc['total_pl']
                stats['total_pl'] += total_pl
                stats['employee_stats'][employee]['total_pl'] += total_pl

        stats['employee_stats'][employee]['shift_count'] += 1

    # Calculate averages
    for employee in stats['employee_stats']:
        emp_stats = stats['employee_stats'][employee]
        if emp_stats['shift_count'] > 0:
            emp_stats['avg_pl'] = emp_stats['total_pl'] / emp_stats['shift_count']

    # Sort employees by total P/L
    stats['employee_leaderboard'] = sorted(
        stats['employee_stats'].values(),
        key=lambda x: x['total_pl'],
        reverse=True
    )

    # Overall average
    stats['avg_pl'] = stats['total_pl'] / stats['total_shifts'] if stats['total_shifts'] > 0 else 0

    # Customer stats
    total_customers = conn.execute('SELECT COUNT(DISTINCT customer_name) FROM shift_customers').fetchone()[0]
    stats['total_customers'] = total_customers

    conn.close()
    return stats


def get_dashboard_stats_for_range(start_date, end_date):
    """Get stats for a date range (for dashboard date filter)"""
    conn = get_db_connection()

    # Get shifts for this date range
    shifts = conn.execute(
        'SELECT * FROM shifts WHERE shift_date >= ? AND shift_date <= ? ORDER BY shift_time ASC',
        (start_date, end_date)
    ).fetchall()

    stats = {
        'total_shifts': len(shifts),
        'total_pl': 0,
        'employee_stats': {},
        'start_date': start_date,
        'end_date': end_date,
        'shift_performance': [],  # For chart data
        'recent_shifts': [],  # Last 5 shifts
        'total_sales': 0,
        'total_refunds': 0,
        'total_promos': 0
    }

    if len(shifts) == 0:
        stats['employee_leaderboard'] = []
        stats['avg_pl'] = 0
        stats['total_customers'] = 0
        conn.close()
        return stats

    # Get previous shift before range for P/L calculation
    previous_shift = conn.execute(
        'SELECT * FROM shifts WHERE shift_date < ? ORDER BY shift_time DESC LIMIT 1',
        (start_date,)
    ).fetchone()

    for i, shift in enumerate(shifts):
        employee = shift['employee_name']

        if employee not in stats['employee_stats']:
            stats['employee_stats'][employee] = {
                'name': employee,
                'total_pl': 0,
                'shift_count': 0,
                'avg_pl': 0,
                'customer_count': 0,
                'shift_ids': []
            }

        # Calculate P/L
        if i == 0 and previous_shift:
            # First shift uses previous day's last shift
            calc = calculate_shift_pl(shift, previous_shift)
        elif i > 0:
            # Subsequent shifts use previous shift in range
            calc = calculate_shift_pl(shift, shifts[i-1])
        else:
            calc = None

        if calc:
            shift_total_pl = calc['total_pl']
            stats['total_pl'] += shift_total_pl
            stats['employee_stats'][employee]['total_pl'] += shift_total_pl
            
            # Add to shift performance data for chart
            stats['shift_performance'].append({
                'employee': employee,
                'date': shift['shift_date'],
                'pl': shift_total_pl,
                'shift_id': shift['id']
            })
            
            # Add to recent shifts (last 5)
            if len(stats['recent_shifts']) < 5:
                stats['recent_shifts'].append({
                    'id': shift['id'],
                    'employee': employee,
                    'date': shift['shift_date'],
                    'pl': shift_total_pl
                })

        stats['employee_stats'][employee]['shift_count'] += 1
        stats['employee_stats'][employee]['shift_ids'].append(shift['id'])
        
        # Aggregate refunds and transaction errors
        stats['total_refunds'] += shift['total_refund'] if shift['total_refund'] else 0

    # Get customer data for this range
    customers = conn.execute(
        'SELECT * FROM shift_customers WHERE sale_date >= ? AND sale_date <= ?',
        (start_date, end_date)
    ).fetchall()
    
    for customer in customers:
        if customer['amount'] > 0:
            stats['total_sales'] += customer['amount']
        stats['total_promos'] += customer['promo_amount'] if customer['promo_amount'] else 0
        
        # Count customers per employee
        shift_id = customer['shift_id']
        for employee in stats['employee_stats']:
            if shift_id in stats['employee_stats'][employee]['shift_ids']:
                stats['employee_stats'][employee]['customer_count'] += 1
                break

    # Calculate averages
    for employee in stats['employee_stats']:
        emp_stats = stats['employee_stats'][employee]
        if emp_stats['shift_count'] > 0:
            emp_stats['avg_pl'] = emp_stats['total_pl'] / emp_stats['shift_count']

    # Sort employees by total P/L
    stats['employee_leaderboard'] = sorted(
        stats['employee_stats'].values(),
        key=lambda x: x['total_pl'],
        reverse=True
    )

    # Overall average
    stats['avg_pl'] = stats['total_pl'] / stats['total_shifts'] if stats['total_shifts'] > 0 else 0

    # Customer stats for this range
    customer_count = conn.execute(
        'SELECT COUNT(DISTINCT customer_name) FROM shift_customers WHERE sale_date >= ? AND sale_date <= ?',
        (start_date, end_date)
    ).fetchone()[0]
    stats['total_customers'] = customer_count
    
    # Reverse recent shifts to show newest first
    stats['recent_shifts'].reverse()

    conn.close()
    return stats


def archive_shifts_date_range(start_date, end_date):
    """Archive shifts within a date range (COPY to archive, DO NOT DELETE)"""
    conn = get_db_connection()
    cursor = conn.cursor()

    try:
        # Get shifts to archive
        shifts_to_archive = cursor.execute(
            'SELECT * FROM shifts WHERE shift_date >= ? AND shift_date <= ?',
            (start_date, end_date)
        ).fetchall()

        archived_count = 0

        for shift in shifts_to_archive:
            # Check if already archived
            existing = cursor.execute(
                'SELECT id FROM shifts_archive WHERE original_id = ?',
                (shift['id'],)
            ).fetchone()
            
            if existing:
                continue  # Skip if already archived
            
            # Insert into archive (COPY, not move)
            asset_cols = ', '.join([f'asset_{i}, vendor_{i}' for i in range(1, NUM_ASSETS + 1)])
            asset_vals = []
            for i in range(1, NUM_ASSETS + 1):
                asset_vals.append(shift[f'asset_{i}'])
                asset_vals.append(shift[f'vendor_{i}'])

            cursor.execute(f'''
                INSERT INTO shifts_archive (
                    original_id, employee_name, shift_date, shift_time,
                    {asset_cols}, transaction_error, notes
                ) VALUES (?, ?, ?, ?, {', '.join(['?' for _ in range(NUM_ASSETS * 2)])}, ?, ?)
            ''', [shift['id'], shift['employee_name'], shift['shift_date'],
                  shift['shift_time']] + asset_vals + [shift['transaction_error'], shift['notes']])

            # Archive customer relationships (COPY, not move)
            customers = cursor.execute(
                'SELECT * FROM shift_customers WHERE shift_id = ?',
                (shift['id'],)
            ).fetchall()

            for customer in customers:
                # Check if already archived
                existing_cust = cursor.execute(
                    'SELECT id FROM shift_customers_archive WHERE original_id = ?',
                    (customer['id'],)
                ).fetchone()
                
                if not existing_cust:
                    cursor.execute('''
                        INSERT INTO shift_customers_archive (
                            original_id, shift_id, customer_name, amount, payment_method, sale_date, promo_amount
                        ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    ''', (customer['id'], customer['shift_id'], customer['customer_name'],
                          customer['amount'], customer['payment_method'], customer['sale_date'],
                          customer['promo_amount'] if customer['promo_amount'] is not None else 0))

            # DO NOT DELETE - Keep all data in main tables
            archived_count += 1

        conn.commit()
        return archived_count

    except Exception as e:
        conn.rollback()
        raise e
    finally:
        conn.close()


def unarchive_shifts(shift_ids):
    """Restore archived shifts back to active shifts table"""
    conn = get_db_connection()
    cursor = conn.cursor()

    try:
        unarchived_count = 0

        for shift_id in shift_ids:
            # Get archived shift
            archived_shift = cursor.execute(
                'SELECT * FROM shifts_archive WHERE id = ?',
                (shift_id,)
            ).fetchone()

            if not archived_shift:
                continue

            # Insert back into active shifts table
            asset_cols = ', '.join([f'asset_{i}, vendor_{i}' for i in range(1, NUM_ASSETS + 1)])
            asset_vals = []
            for i in range(1, NUM_ASSETS + 1):
                asset_vals.append(archived_shift[f'asset_{i}'])
                asset_vals.append(archived_shift[f'vendor_{i}'])

            cursor.execute(f'''
                INSERT INTO shifts (
                    employee_name, shift_date, shift_time,
                    {asset_cols}, transaction_error, notes
                ) VALUES (?, ?, ?, {', '.join(['?' for _ in range(NUM_ASSETS * 2)])}, ?, ?)
            ''', [archived_shift['employee_name'], archived_shift['shift_date'],
                  archived_shift['shift_time']] + asset_vals + [archived_shift['transaction_error'], archived_shift['notes']])

            new_shift_id = cursor.lastrowid

            # Restore customer relationships
            archived_customers = cursor.execute(
                'SELECT * FROM shift_customers_archive WHERE shift_id = ?',
                (shift_id,)
            ).fetchall()

            for customer in archived_customers:
                cursor.execute('''
                    INSERT INTO shift_customers (
                        shift_id, customer_name, amount, payment_method, sale_date, promo_amount
                    ) VALUES (?, ?, ?, ?, ?, ?)
                ''', (new_shift_id, customer['customer_name'], customer['amount'],
                      customer['payment_method'], customer['sale_date'],
                      customer['promo_amount'] if customer['promo_amount'] is not None else 0))

            # Delete from archive
            cursor.execute('DELETE FROM shift_customers_archive WHERE shift_id = ?', (shift_id,))
            cursor.execute('DELETE FROM shifts_archive WHERE id = ?', (shift_id,))

            unarchived_count += 1

        conn.commit()
        return unarchived_count

    except Exception as e:
        conn.rollback()
        raise e
    finally:
        conn.close()


def preview_archive_range(start_date, end_date):
    """Preview what will be archived in date range"""
    conn = get_db_connection()
    shifts = conn.execute(
        'SELECT * FROM shifts WHERE shift_date >= ? AND shift_date <= ? ORDER BY shift_date',
        (start_date, end_date)
    ).fetchall()
    conn.close()
    
    if not shifts:
        return None
    
    return {
        'count': len(shifts),
        'oldest_date': shifts[0]['shift_date'],
        'newest_date': shifts[-1]['shift_date'],
        'employees': list(set([s['employee_name'] for s in shifts]))
    }


# ============================================
# API ROUTES - ACTIVE SHIFT SYSTEM
# ============================================

@app.route('/api/shift/active', methods=['GET'])
def get_active_shift_api():
    """Get current active shift"""
    try:
        active_shift = ActiveShiftManager.get_active_shift()
        if active_shift:
            return jsonify({
                'success': True,
                'active_shift': dict(active_shift)
            })
        return jsonify({'success': True, 'active_shift': None})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/shift/sign-in', methods=['POST'])
def sign_in_api():
    """Sign in to start a new shift"""
    try:
        # Handle both JSON and form data
        if request.is_json:
            data = request.get_json()
            employee_name = normalize_name(data.get('employee_name', '').strip())
            password = data.get('password', '')
            shift_date = data.get('shift_date')
            starting_balances = data.get('starting_balances', {})
        else:
            # Form data from HTML
            employee_name = normalize_name(request.form.get('employee_name', '').strip())
            password = request.form.get('password', '')
            shift_date = request.form.get('shift_date', datetime.now().strftime('%Y-%m-%d'))
            
            # Always auto-fill starting balances from previous shift
            starting_balances = BalanceAutoFillService.get_starting_balances()
        
        if not employee_name or not shift_date:
            if request.is_json:
                return jsonify({'success': False, 'error': 'Employee name and shift date are required'}), 400
            else:
                flash('⚠️ Employee name and shift date are required', 'error')
                return redirect(url_for('sign_in_page'))
        
        # Verify employee password
        if not AuthenticationManager.authenticate_employee(employee_name, password):
            if request.is_json:
                return jsonify({'success': False, 'error': 'Invalid employee name or password'}), 401
            else:
                flash('❌ Invalid employee name or password', 'error')
                return redirect(url_for('sign_in_page'))
        
        # Auto-fill balances if not provided
        if not starting_balances:
            starting_balances = BalanceAutoFillService.get_starting_balances()
        
        active_shift_id = ActiveShiftManager.sign_in(employee_name, shift_date, starting_balances)
        
        # Create employee session
        AuthenticationManager.create_employee_session(employee_name)
        
        if request.is_json:
            return jsonify({
                'success': True,
                'active_shift_id': active_shift_id,
                'message': f'Shift started for {employee_name}'
            })
        else:
            flash(f'✅ {employee_name} signed in successfully!', 'success')
            return redirect(url_for('index'))
        
    except ValueError as e:
        if request.is_json:
            return jsonify({'success': False, 'error': str(e)}), 409
        else:
            flash(f'❌ {str(e)}', 'error')
            return redirect(url_for('sign_in_page'))
    except Exception as e:
        if request.is_json:
            return jsonify({'success': False, 'error': str(e)}), 500
        else:
            flash(f'❌ Error: {str(e)}', 'error')
            return redirect(url_for('sign_in_page'))


@app.route('/api/shift/sign-out', methods=['POST'])
def sign_out_api():
    """Sign out to complete a shift"""
    try:
        # Handle both JSON and form data
        if request.is_json:
            data = request.get_json()
            active_shift_id = data.get('active_shift_id')
            ending_balances = data.get('ending_balances', {})
            vendor_additions = data.get('vendor_additions', {})
            total_refund = float(data.get('total_refund', 0))
            transaction_error = float(data.get('transaction_error', 0))
            notes = data.get('notes', '')
        else:
            # Form data from HTML
            active_shift_id = int(request.form.get('active_shift_id'))
            
            # Get ending balances
            ending_balances = {}
            vendor_additions = {}
            for i in range(1, NUM_ASSETS + 1):
                asset_key = f'asset_{i}'
                vendor_key = f'vendor_{i}'
                
                try:
                    ending_balances[asset_key] = float(request.form.get(asset_key, 0))
                    vendor_additions[vendor_key] = float(request.form.get(vendor_key, 0))
                except ValueError:
                    ending_balances[asset_key] = 0.0
                    vendor_additions[vendor_key] = 0.0
            
            # Get other shift data
            total_refund = float(request.form.get('total_refund', 0))
            transaction_error = float(request.form.get('transaction_error', 0))
            notes = request.form.get('notes', '')
        
        if not active_shift_id:
            if request.is_json:
                return jsonify({'success': False, 'error': 'Active shift ID is required'}), 400
            else:
                flash('⚠️ Active shift ID is required', 'error')
                return redirect(url_for('index'))
        
        # Call sign_out without customers parameter - it will fetch from database
        shift_id = ActiveShiftManager.sign_out(
            active_shift_id, ending_balances, vendor_additions,
            total_refund, transaction_error, notes
        )
        
        if request.is_json:
            return jsonify({
                'success': True,
                'shift_id': shift_id,
                'message': 'Shift completed successfully'
            })
        else:
            flash(f'✅ Shift completed successfully!', 'success')
            return redirect(url_for('shift_results', shift_id=shift_id))
        
    except ValueError as e:
        if request.is_json:
            return jsonify({'success': False, 'error': str(e)}), 404
        else:
            flash(f'❌ {str(e)}', 'error')
            return redirect(url_for('index'))
    except Exception as e:
        if request.is_json:
            return jsonify({'success': False, 'error': str(e)}), 500
        else:
            flash(f'❌ Error: {str(e)}', 'error')
            return redirect(url_for('index'))


@app.route('/api/shift/cancel', methods=['POST'])
def cancel_shift_api():
    """Cancel an active shift (requires authentication)"""
    try:
        # Check if user is authenticated
        if not AuthenticationManager.validate_session():
            if request.is_json:
                return jsonify({'success': False, 'error': 'Authentication required'}), 401
            else:
                flash('❌ Please log in to cancel shifts', 'error')
                return redirect(url_for('index'))
        
        # Get current user
        if AuthenticationManager.is_owner():
            user = 'owner'
        else:
            user = AuthenticationManager.get_current_employee()
            if not user:
                user = 'employee'
        
        # Handle both JSON and form data
        if request.is_json:
            data = request.get_json()
            active_shift_id = data.get('active_shift_id')
        else:
            # Form data from HTML
            active_shift_id = int(request.form.get('active_shift_id'))
        
        if not active_shift_id:
            if request.is_json:
                return jsonify({'success': False, 'error': 'Active shift ID is required'}), 400
            else:
                flash('⚠️ Active shift ID is required', 'error')
                return redirect(url_for('index'))
        
        success = ActiveShiftManager.cancel_shift(active_shift_id, user)
        
        if request.is_json:
            if success:
                return jsonify({'success': True, 'message': 'Shift cancelled successfully'})
            else:
                return jsonify({'success': False, 'error': 'Cannot cancel shift: customers have been added. Please sign out instead.'})
        else:
            if success:
                flash('✅ Shift cancelled successfully', 'success')
            else:
                flash('❌ Cannot cancel shift: customers have been added. Please sign out instead.', 'error')
            return redirect(url_for('index'))
        
    except ValueError as e:
        if request.is_json:
            return jsonify({'success': False, 'error': str(e)}), 404
        else:
            flash(f'❌ {str(e)}', 'error')
            return redirect(url_for('index'))
    except Exception as e:
        if request.is_json:
            return jsonify({'success': False, 'error': str(e)}), 500
        else:
            flash(f'❌ Error: {str(e)}', 'error')
            return redirect(url_for('index'))


@app.route('/api/shift/force-sign-out', methods=['POST'])
def force_sign_out_api():
    """Owner-only: Force sign out an active shift"""
    try:
        # Check owner authentication
        if not AuthenticationManager.is_owner():
            return jsonify({'success': False, 'error': 'Owner authentication required'}), 403
        
        data = request.get_json()
        active_shift_id = data.get('active_shift_id')
        ending_balances = data.get('ending_balances', {})
        vendor_additions = data.get('vendor_additions', {})
        total_refund = float(data.get('total_refund', 0))
        transaction_error = float(data.get('transaction_error', 0))
        notes = data.get('notes', '')
        
        if not active_shift_id:
            return jsonify({'success': False, 'error': 'Active shift ID is required'}), 400
        
        shift_id = ActiveShiftManager.force_sign_out(
            active_shift_id, ending_balances, vendor_additions,
            total_refund, transaction_error, notes, 'owner'
        )
        
        return jsonify({
            'success': True,
            'shift_id': shift_id,
            'message': 'Shift force-completed successfully'
        })
        
    except ValueError as e:
        return jsonify({'success': False, 'error': str(e)}), 404
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/balance/autofill', methods=['GET'])
def get_autofill_balances_api():
    """Get auto-filled starting balances from previous shift"""
    try:
        balances = BalanceAutoFillService.get_starting_balances()
        return jsonify({
            'success': True,
            'balances': balances
        })
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


# ============================================
# API ROUTES - CUSTOMER MANAGEMENT
# ============================================

@app.route('/api/shift/add-customer', methods=['POST'])
def add_customer_to_shift_api():
    """Add a customer to the active shift"""
    try:
        data = request.get_json()
        active_shift_id = data.get('active_shift_id')
        customer_name = data.get('customer_name', '').strip()
        amount = float(data.get('amount', 0))
        payment_method = data.get('payment_method', '')
        sale_date = data.get('sale_date', datetime.now().strftime('%Y-%m-%d'))
        
        if not active_shift_id:
            return jsonify({'success': False, 'error': 'Active shift ID required'}), 400
        
        if not customer_name:
            return jsonify({'success': False, 'error': 'Customer name required'}), 400
        
        # Calculate promo
        promo_amount = amount * PROMO_RATES.get(payment_method, 0)
        
        # Save to database
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute('''
            INSERT INTO active_shift_customers 
            (active_shift_id, customer_name, amount, payment_method, sale_date, promo_amount)
            VALUES (?, ?, ?, ?, ?, ?)
        ''', (active_shift_id, normalize_name(customer_name), amount, payment_method, sale_date, promo_amount))
        conn.commit()
        customer_id = cursor.lastrowid
        conn.close()
        
        # Log the customer addition
        current_user = 'owner' if AuthenticationManager.is_owner() else AuthenticationManager.get_current_employee()
        if not current_user:
            current_user = 'employee'
        
        log_activity(
            action_type='ADD_CUSTOMER',
            entity_type='active_shift',
            entity_name=str(active_shift_id),
            employee_name=current_user,
            reason='Customer added',
            details=f'Added customer {normalize_name(customer_name)} - ${amount} via {payment_method}'
        )
        
        return jsonify({
            'success': True,
            'customer_id': customer_id,
            'message': 'Customer added successfully'
        })
        
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/shift/customers', methods=['GET'])
def get_shift_customers_api():
    """Get all customers for the active shift"""
    try:
        active_shift_id = request.args.get('active_shift_id')
        
        if not active_shift_id:
            return jsonify({'success': False, 'error': 'Active shift ID required'}), 400
        
        conn = get_db_connection()
        customers = conn.execute('''
            SELECT * FROM active_shift_customers 
            WHERE active_shift_id = ?
            ORDER BY created_at ASC
        ''', (active_shift_id,)).fetchall()
        conn.close()
        
        customers_list = [dict(c) for c in customers]
        
        return jsonify({
            'success': True,
            'customers': customers_list
        })
        
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/shift/update-notes', methods=['POST'])
def update_shift_notes_api():
    """Update notes for the active shift"""
    try:
        data = request.get_json()
        active_shift_id = data.get('active_shift_id')
        notes = data.get('notes', '')
        
        if not active_shift_id:
            return jsonify({'success': False, 'error': 'Active shift ID required'}), 400
        
        conn = get_db_connection()
        conn.execute('''
            UPDATE active_shifts 
            SET notes = ?, last_updated = ?
            WHERE id = ?
        ''', (notes, datetime.now(), active_shift_id))
        conn.commit()
        conn.close()
        
        return jsonify({
            'success': True,
            'message': 'Notes updated successfully'
        })
        
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


# ============================================
# API ROUTES - AUTHENTICATION
# ============================================

@app.route('/api/auth/login', methods=['POST'])
def login_api():
    """Owner login"""
    try:
        data = request.get_json()
        password = data.get('password', '')
        
        if AuthenticationManager.authenticate(password):
            AuthenticationManager.create_session('owner')
            return jsonify({
                'success': True,
                'message': 'Authentication successful',
                'user_type': 'owner'
            })
        else:
            return jsonify({'success': False, 'error': 'Incorrect password'}), 401
            
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/auth/logout', methods=['POST'])
def logout_api():
    """Logout"""
    try:
        AuthenticationManager.logout()
        flash('✅ Logged out successfully', 'success')
        return redirect(url_for('index'))
    except Exception as e:
        flash(f'❌ Error: {str(e)}', 'error')
        return redirect(url_for('index'))


@app.route('/api/auth/status', methods=['GET'])
def auth_status_api():
    """Check authentication status"""
    try:
        is_authenticated = AuthenticationManager.validate_session()
        user_role = AccessControlManager.get_user_role()
        
        return jsonify({
            'success': True,
            'authenticated': is_authenticated,
            'user_role': user_role
        })
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/auth/change-password', methods=['POST'])
def change_password_api():
    """Change admin password"""
    try:
        if not AuthenticationManager.is_owner():
            return jsonify({'success': False, 'error': 'Owner authentication required'}), 403
        
        data = request.get_json()
        old_password = data.get('old_password', '')
        new_password = data.get('new_password', '')
        
        if not old_password or not new_password:
            return jsonify({'success': False, 'error': 'Both old and new passwords are required'}), 400
        
        if AuthenticationManager.change_password(old_password, new_password):
            return jsonify({
                'success': True,
                'message': 'Password changed successfully'
            })
        else:
            return jsonify({'success': False, 'error': 'Incorrect old password'}), 401
            
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


# ============================================
# ROUTES
# ============================================

@app.route('/')
def index():
    """Dashboard home page with date range filter (defaults to today)"""
    # Get user role
    user_role = AccessControlManager.get_user_role()
    
    # Get date range
    start_date = request.args.get('start_date', datetime.now().strftime('%Y-%m-%d'))
    end_date = request.args.get('end_date', datetime.now().strftime('%Y-%m-%d'))
    
    # Apply role-based date range limits
    max_days = AccessControlManager.get_max_date_range(user_role)
    if max_days is not None:
        # Employee: limit to max 7 days
        cutoff_date = (datetime.now() - timedelta(days=max_days)).strftime('%Y-%m-%d')
        if start_date < cutoff_date:
            start_date = cutoff_date
        if end_date < cutoff_date:
            end_date = cutoff_date
    
    stats = get_dashboard_stats_for_range(start_date, end_date)
    
    # Apply role-based financial data filtering
    stats = AccessControlManager.filter_financial_data(stats, user_role)
    
    # Get active shift information
    active_shift = ActiveShiftManager.get_active_shift()
    
    # Check for multiple active shifts (data corruption)
    has_multiple, count = ActiveShiftManager.check_multiple_active_shifts()
    if has_multiple:
        flash(f'⚠️ System error: Multiple active shifts detected ({count}). Contact administrator.', 'error')
    
    return render_template(
        'dashboard.html',
        business_name=BUSINESS_NAME,
        business_color=BUSINESS_COLOR,
        stats=stats,
        start_date=start_date,
        end_date=end_date,
        alerts=[],
        active_shift=active_shift,
        asset_names=ASSET_NAMES,
        user_role=user_role
    )


@app.route('/entry', methods=['GET', 'POST'])
def entry_form():
    """Main shift entry form"""
    latest_shift = get_latest_shift()

    if request.method == 'POST':
        try:
            employee_name = normalize_name(request.form.get('employee_name', '').strip())
            shift_date = request.form['shift_date']

            if not employee_name:
                flash('⚠️ Please enter employee name', 'error')
                return redirect(url_for('entry_form'))

            # Get all asset values and vendor additions
            asset_values = {}
            vendor_values = {}
            for i in range(1, NUM_ASSETS + 1):
                asset_val = request.form.get(f'asset_{i}', '').strip()
                asset_values[f'asset_{i}'] = float(asset_val) if asset_val else 0

                vendor_val = request.form.get(f'vendor_{i}', '').strip()
                vendor_values[f'vendor_{i}'] = float(vendor_val) if vendor_val else 0

            transaction_error = request.form.get('transaction_error', '').strip()
            transaction_error = float(transaction_error) if transaction_error else 0

            total_refund = request.form.get('total_refund', '').strip()
            total_refund = float(total_refund) if total_refund else 0

            notes = request.form.get('notes', '')

            conn = get_db_connection()
            cursor = conn.cursor()

            # Build SQL
            asset_cols = ', '.join([f'asset_{i}, vendor_{i}' for i in range(1, NUM_ASSETS + 1)])
            asset_placeholders = ', '.join(['?, ?' for _ in range(NUM_ASSETS)])

            # Interleave values
            all_vals = []
            for i in range(1, NUM_ASSETS + 1):
                all_vals.append(asset_values[f'asset_{i}'])
                all_vals.append(vendor_values[f'vendor_{i}'])

            cursor.execute(f'''
                INSERT INTO shifts (employee_name, shift_date, {asset_cols}, transaction_error, total_refund, notes)
                VALUES (?, ?, {asset_placeholders}, ?, ?, ?)
            ''', [employee_name, shift_date] + all_vals + [transaction_error, total_refund, notes])

            shift_id = cursor.lastrowid

            # Insert customers who purchased during this shift
            customer_count = int(request.form.get('customer_count', 0))
            for i in range(customer_count):
                customer_name = normalize_name(request.form.get(f'customer_name_{i}', '').strip())
                customer_amount = request.form.get(f'customer_amount_{i}', '').strip()
                customer_payment = request.form.get(f'customer_payment_{i}', 'Cash')

                if customer_name and customer_amount:
                    amount = float(customer_amount)
                    promo_amount = amount * PROMO_RATES.get(customer_payment, 0)

                    cursor.execute('''
                                        INSERT INTO shift_customers (shift_id, customer_name, amount, payment_method, sale_date, promo_amount)
                                        VALUES (?, ?, ?, ?, ?, ?)
                                    ''', (shift_id, customer_name, amount, customer_payment, shift_date, promo_amount))

            conn.commit()
            conn.close()

            flash(f'✅ Shift recorded for {employee_name}!', 'success')

            # Redirect to results page
            return redirect(url_for('shift_results', shift_id=shift_id))

        except Exception as e:
            flash(f'❌ Error: {str(e)}', 'error')

    return render_template(
        'entry_form.html',
        business_name=BUSINESS_NAME,
        business_color=BUSINESS_COLOR,
        asset_names=ASSET_NAMES,
        num_assets=NUM_ASSETS,
        payment_methods=PAYMENT_METHODS,
        promo_rates=PROMO_RATES,
        latest_shift=latest_shift,
        today=datetime.now().strftime('%Y-%m-%d')
    )


@app.route('/results/<int:shift_id>')
def shift_results(shift_id):
    """Display shift results - optimized for screenshots"""
    shift = get_shift_by_id(shift_id)

    if not shift:
        flash('❌ Shift not found', 'error')
        return redirect(url_for('entry_form'))

    # Get previous shift for comparison
    previous_shift = get_previous_shift_for_comparison(shift_id)

    # Calculate P/L
    calculation = calculate_shift_pl(shift, previous_shift) if previous_shift else None

    # Get customers for this shift
    customers = get_shift_customers(shift_id)

    return render_template(
        'shift_results.html',
        business_name=BUSINESS_NAME,
        business_color=BUSINESS_COLOR,
        shift=shift,
        calculation=calculation,
        asset_names=ASSET_NAMES,
        customers=customers
    )


@app.route('/edit/<int:shift_id>', methods=['GET', 'POST'])
def edit_shift(shift_id):
    """Edit an existing shift (only current or previous shift)"""
    shift = get_shift_by_id(shift_id)

    if not shift:
        flash('❌ Shift not found', 'error')
        return redirect(url_for('history'))

    # Get the two most recent shifts
    all_shifts = get_all_shifts(limit=2)
    allowed_shift_ids = [s['id'] for s in all_shifts]

    # Check if this shift is editable (only latest 2 shifts)
    if shift_id not in allowed_shift_ids:
        flash('⚠️ Cannot edit shifts older than the last 2 entries', 'error')
        return redirect(url_for('history'))

    if request.method == 'POST':
        try:
            employee_name = normalize_name(request.form.get('employee_name', '').strip())
            shift_date = request.form['shift_date']

            if not employee_name:
                flash('⚠️ Please enter employee name', 'error')
                return redirect(url_for('edit_shift', shift_id=shift_id))

            # Get all asset values and vendor additions
            asset_values = {}
            vendor_values = {}
            for i in range(1, NUM_ASSETS + 1):
                asset_val = request.form.get(f'asset_{i}', '').strip()
                asset_values[f'asset_{i}'] = float(asset_val) if asset_val else 0

                vendor_val = request.form.get(f'vendor_{i}', '').strip()
                vendor_values[f'vendor_{i}'] = float(vendor_val) if vendor_val else 0

            transaction_error = request.form.get('transaction_error', '').strip()
            transaction_error = float(transaction_error) if transaction_error else 0

            notes = request.form.get('notes', '')

            conn = get_db_connection()
            cursor = conn.cursor()

            # Build UPDATE SQL
            set_clauses = []
            values = []

            set_clauses.append('employee_name = ?')
            values.append(employee_name)

            set_clauses.append('shift_date = ?')
            values.append(shift_date)

            for i in range(1, NUM_ASSETS + 1):
                set_clauses.append(f'asset_{i} = ?')
                values.append(asset_values[f'asset_{i}'])
                set_clauses.append(f'vendor_{i} = ?')
                values.append(vendor_values[f'vendor_{i}'])

            set_clauses.append('transaction_error = ?')
            values.append(transaction_error)

            total_refund = request.form.get('total_refund', '').strip()
            total_refund = float(total_refund) if total_refund else 0

            set_clauses.append('total_refund = ?')
            values.append(total_refund)

            set_clauses.append('notes = ?')
            values.append(notes)

            values.append(shift_id)

            cursor.execute(f'''
                UPDATE shifts 
                SET {', '.join(set_clauses)}
                WHERE id = ?
            ''', values)

            # Update customers - delete old ones and insert new ones
            cursor.execute('DELETE FROM shift_customers WHERE shift_id = ?', (shift_id,))

            customer_count = int(request.form.get('customer_count', 0))
            for i in range(customer_count):
                customer_name = normalize_name(request.form.get(f'customer_name_{i}', '').strip())
                customer_amount = request.form.get(f'customer_amount_{i}', '').strip()
                customer_payment = request.form.get(f'customer_payment_{i}', 'Cash')

                if customer_name and customer_amount:
                    amount = float(customer_amount)
                    promo_amount = amount * PROMO_RATES.get(customer_payment, 0)

                    cursor.execute('''
                                        INSERT INTO shift_customers (shift_id, customer_name, amount, payment_method, sale_date, promo_amount)
                                        VALUES (?, ?, ?, ?, ?, ?)
                                    ''', (shift_id, customer_name, amount, customer_payment, shift_date, promo_amount))

            conn.commit()
            conn.close()
            
            # Log the edit action
            current_user = 'owner' if AuthenticationManager.is_owner() else AuthenticationManager.get_current_employee()
            if not current_user:
                current_user = 'unknown'
            
            log_activity(
                action_type='EDIT',
                entity_type='shift',
                entity_name=str(shift_id),
                employee_name=current_user,
                reason='Shift edited',
                details=f'Edited shift for {employee_name} on {shift_date}'
            )

            flash(f'✅ Shift updated successfully!', 'success')
            return redirect(url_for('shift_results', shift_id=shift_id))

        except Exception as e:
            flash(f'❌ Error: {str(e)}', 'error')

    # GET request - show edit form
    previous_shift = get_previous_shift_for_comparison(shift_id)
    customers = get_shift_customers(shift_id)

    return render_template(
        'edit_form.html',
        business_name=BUSINESS_NAME,
        business_color=BUSINESS_COLOR,
        asset_names=ASSET_NAMES,
        num_assets=NUM_ASSETS,
        payment_methods=PAYMENT_METHODS,
        shift=shift,
        previous_shift=previous_shift,
        customers=customers
    )


@app.route('/history')
def history():
    """View all past shifts"""
    # Get user role
    user_role = AccessControlManager.get_user_role()
    
    # Get all shifts
    shifts = get_all_shifts(limit=100)
    
    # Apply role-based filtering (7-day limit for employees)
    shifts = AccessControlManager.filter_shifts(shifts, user_role)

    # Calculate P/L for each shift
    # Skip the very first shift (last in list) - it's the baseline

    # Batch-fetch all customer data in one query to avoid N+1 DB connections
    shift_ids = [s['id'] for s in shifts]
    shifts_with_calc = []

    if shift_ids:
        conn = get_db_connection()
        placeholders = ','.join('?' * len(shift_ids))

        # Aggregate customer stats per shift
        customer_stats_rows = conn.execute(f'''
            SELECT 
                shift_id,
                COUNT(*) as customer_count,
                COALESCE(SUM(amount), 0) as total_sales,
                COALESCE(SUM(promo_amount), 0) as total_promos
            FROM shift_customers 
            WHERE shift_id IN ({placeholders})
            GROUP BY shift_id
        ''', shift_ids).fetchall()

        # Customer list per shift
        customer_list_rows = conn.execute(f'''
            SELECT shift_id, customer_name, amount, payment_method, promo_amount
            FROM shift_customers
            WHERE shift_id IN ({placeholders})
            ORDER BY shift_id, created_at
        ''', shift_ids).fetchall()
        conn.close()
    else:
        customer_stats_rows = []
        customer_list_rows = []

    # Build lookup dicts
    customer_stats = {}
    for row in customer_stats_rows:
        customer_stats[row['shift_id']] = row

    customer_lists = {}
    for row in customer_list_rows:
        sid = row['shift_id']
        if sid not in customer_lists:
            customer_lists[sid] = []
        customer_lists[sid].append(dict(row))

    for i, shift in enumerate(shifts):
        if i < len(shifts) - 1 and i + 1 < len(shifts) - 1:
            previous = shifts[i + 1]
            calc = calculate_shift_pl(shift, previous)
        else:
            calc = None

        sid = shift['id']
        stats = customer_stats.get(sid)
        customer_count = stats['customer_count'] if stats else 0
        total_sales = stats['total_sales'] if stats else 0
        total_promos = stats['total_promos'] if stats else 0
        customers_for_shift = customer_lists.get(sid, [])
        total_refund = shift['total_refund'] if shift['total_refund'] else 0

        # TWO-PHASE VALIDATION for this shift
        validation = None
        if i < len(shifts) - 1:
            previous = shifts[i + 1]
            validation = validate_shift_sales(
                shift,
                previous,
                total_sales,
                total_promos,
                total_refund
            )

        shifts_with_calc.append({
            'shift': dict(shift),
            'calc': calc,
            'customer_count': customer_count,
            'total_sales': total_sales,
            'total_promos': total_promos,
            'total_refund': total_refund,
            'customers': customers_for_shift,
            'validation': validation
        })

    # Group shifts by day
    grouped_by_day = group_shifts_by_day(shifts_with_calc)

    return render_template(
        'history.html',
        business_name=BUSINESS_NAME,
        business_color=BUSINESS_COLOR,
        grouped_by_day=grouped_by_day,
        asset_names=ASSET_NAMES,
        user_role=user_role
    )


@app.route('/customers')
def customers():
    """Customer management with filtering and follow-up system"""
    # Check if user is authenticated (employee or owner)
    if not AuthenticationManager.validate_session():
        flash('❌ Please log in to view customers', 'error')
        return redirect(url_for('index'))
    
    # Get user role for template
    user_role = AccessControlManager.get_user_role()
    
    filter_type = request.args.get('filter', '')  # '', 'vip', 'regular', 'at-risk', 'inactive', 'followup'
    days_filter = request.args.get('days', '30')
    custom_start = request.args.get('start_date')
    custom_end = request.args.get('end_date')
    
    from datetime import date
    today = date.today()
    
    # Calculate date range (only for All Customers view)
    if not filter_type:
        if custom_start and custom_end:
            start_date = custom_start
            end_date = custom_end
        elif days_filter == 'today':
            start_date = end_date = today.isoformat()
        elif days_filter == '7':
            start_date = (today - timedelta(days=6)).isoformat()
            end_date = today.isoformat()
        elif days_filter == '14':
            start_date = (today - timedelta(days=13)).isoformat()
            end_date = today.isoformat()
        elif days_filter == 'all':
            start_date = '2000-01-01'
            end_date = today.isoformat()
        else:  # 30 days default
            start_date = (today - timedelta(days=29)).isoformat()
            end_date = today.isoformat()
    else:
        # For filtered views, show all time
        start_date = '2000-01-01'
        end_date = today.isoformat()
    
    conn = get_db_connection()
    
    # Get all customers with comprehensive stats
    customers = conn.execute('''
        SELECT 
            customer_name,
            COUNT(*) as total_sales,
            SUM(amount) as total_amount,
            AVG(amount) as avg_amount,
            MIN(sale_date) as first_sale,
            MAX(sale_date) as last_sale,
            COUNT(DISTINCT sale_date) as unique_days_played
        FROM shift_customers
        GROUP BY customer_name
        ORDER BY total_amount DESC
    ''').fetchall()
    
    # Get follow-up history
    followup_history = conn.execute('''
        SELECT customer_name, followup_date, followup_note, created_at
        FROM customer_followups
        ORDER BY created_at DESC
    ''').fetchall()
    
    # Organize follow-ups by customer
    followups_by_customer = {}
    for f in followup_history:
        if f['customer_name'] not in followups_by_customer:
            followups_by_customer[f['customer_name']] = []
        followups_by_customer[f['customer_name']].append(dict(f))
    
    # Calculate customer segments with NEW RULES
    customer_data = []
    for customer in customers:
        last_sale = datetime.strptime(customer['last_sale'], '%Y-%m-%d')
        first_sale = datetime.strptime(customer['first_sale'], '%Y-%m-%d')
        days_since_last = (datetime.now() - last_sale).days
        days_active = (last_sale - first_sale).days + 1
        
        # Calculate weekly purchase frequency
        weeks_active = max(days_active / 7, 1)
        days_per_week = customer['unique_days_played'] / weeks_active
        avg_per_day = customer['total_amount'] / customer['unique_days_played']
        
        # SEGMENTATION RULES
        # VIP: Total sales >= VIP_MIN_SALES AND last activity within 14 days
        if customer['total_amount'] >= VIP_MIN_SALES and days_since_last <= 14:
            segment = 'VIP'
        # Inactive: Last activity > 60 days ago
        elif days_since_last > 60:
            segment = 'Inactive'
        # At-Risk: Last activity 30-60 days ago
        elif days_since_last > 30:
            segment = 'At-Risk'
        # Regular: Last activity within 30 days (and not VIP)
        else:
            segment = 'Regular'
        
        # Check if needs follow-up (At-Risk or Inactive)
        needs_followup = segment in ['At-Risk', 'Inactive']
        
        # Check if already followed up recently
        customer_followups = followups_by_customer.get(customer['customer_name'], [])
        followup_repeat = False
        if customer_followups:
            last_followup = datetime.strptime(customer_followups[0]['followup_date'], '%Y-%m-%d')
            days_since_followup = (datetime.now() - last_followup).days
            # If still inactive 2 days after follow-up, mark as repeat
            if days_since_followup >= 2 and segment == 'Inactive':
                followup_repeat = True
                needs_followup = True
            elif days_since_followup < 2:
                needs_followup = False  # Recently followed up, don't show again yet
        
        customer_info = {
            'name': customer['customer_name'],
            'total_sales': customer['total_sales'],
            'total_amount': customer['total_amount'],
            'avg_amount': customer['avg_amount'],
            'avg_per_day': avg_per_day,
            'first_sale': customer['first_sale'],
            'last_sale': customer['last_sale'],
            'days_since_last': days_since_last,
            'unique_days_played': customer['unique_days_played'],
            'days_per_week': days_per_week,
            'segment': segment,
            'needs_followup': needs_followup,
            'followup_repeat': followup_repeat,
            'followup_history': customer_followups
        }
        
        # Apply filter
        if filter_type == 'vip' and segment != 'VIP':
            continue
        elif filter_type == 'regular' and segment != 'Regular':
            continue
        elif filter_type == 'at-risk' and segment != 'At-Risk':
            continue
        elif filter_type == 'inactive' and segment != 'Inactive':
            continue
        elif filter_type == 'followup' and not needs_followup:
            continue
        
        customer_data.append(customer_info)
    
    conn.close()
    
    # Convert to JSON for JavaScript
    import json
    customers_json = json.dumps(customer_data)
    
    return render_template(
        'customers_new.html',
        business_name=BUSINESS_NAME,
        business_color=BUSINESS_COLOR,
        customers=customer_data,
        customers_json=customers_json,
        filter_type=filter_type,
        days_filter=days_filter,
        start_date=start_date if not filter_type else '',
        end_date=end_date if not filter_type else '',
        user_role=user_role
    )


@app.route('/mark-followup', methods=['POST'])
def mark_followup():
    """Mark a customer as followed up"""
    customer_name = request.form.get('customer_name')
    note = request.form.get('note', '')
    followup_date = datetime.now().strftime('%Y-%m-%d')
    
    conn = get_db_connection()
    cursor = conn.cursor()
    
    cursor.execute('''
        INSERT INTO customer_followups (customer_name, followup_date, followup_note)
        VALUES (?, ?, ?)
    ''', (customer_name, followup_date, note))
    
    conn.commit()
    conn.close()
    
    flash(f'✅ Marked {customer_name} as followed up', 'success')
    return redirect(url_for('customers', filter='followup'))


@app.route('/delete-customer', methods=['POST'])
def delete_customer():
    """Delete a customer with reason logging"""
    customer_name = request.form.get('customer_name')
    reason = request.form.get('reason', '')
    employee_name = request.form.get('employee_name', 'Unknown')
    
    if not reason:
        flash('⚠️ Please provide a reason for deletion', 'error')
        return redirect(url_for('customers'))
    
    conn = get_db_connection()
    cursor = conn.cursor()
    
    # Get customer stats before deletion for logging
    customer_stats = cursor.execute('''
        SELECT COUNT(*) as sales, SUM(amount) as total_amount
        FROM shift_customers
        WHERE customer_name = ?
    ''', (customer_name,)).fetchone()
    
    # Delete customer sales
    cursor.execute('DELETE FROM shift_customers WHERE customer_name = ?', (customer_name,))
    
    # Delete follow-up records
    cursor.execute('DELETE FROM customer_followups WHERE customer_name = ?', (customer_name,))
    
    # Log the deletion
    details = f"Deleted {customer_stats['sales']} sales totaling ${customer_stats['total_amount']:.2f}"
    cursor.execute('''
        INSERT INTO activity_logs (action_type, entity_type, entity_name, employee_name, reason, details)
        VALUES (?, ?, ?, ?, ?, ?)
    ''', ('DELETE', 'CUSTOMER', customer_name, employee_name, reason, details))
    
    conn.commit()
    conn.close()
    
    flash(f'✅ Deleted customer {customer_name}', 'success')
    return redirect(url_for('customers'))


@app.route('/admin/activity-logs', methods=['GET', 'POST'])
def activity_logs():
    """View activity logs (accessible to all authenticated users)"""
    # Check if user is authenticated (employee or owner)
    if not AuthenticationManager.validate_session():
        flash('❌ Please log in to view activity logs', 'error')
        return redirect(url_for('index'))
    
    # Get user role for template
    user_role = AccessControlManager.get_user_role()
    
    conn = get_db_connection()
    logs = conn.execute('''
        SELECT * FROM activity_logs
        ORDER BY action_date DESC
        LIMIT 500
    ''').fetchall()
    conn.close()
    
    return render_template(
        'activity_logs.html',
        business_name=BUSINESS_NAME,
        business_color=BUSINESS_COLOR,
        logs=logs,
        user_role=user_role
    )


@app.route('/admin/activity-logs/clear', methods=['POST'])
def clear_activity_logs():
    """Clear all activity logs (owner only)"""
    # Check if owner is authenticated
    if not AuthenticationManager.is_owner():
        flash('❌ Access denied. Owner authentication required.', 'error')
        return redirect(url_for('activity_logs'))
    
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        
        # Count logs before deletion
        count = cursor.execute('SELECT COUNT(*) as count FROM activity_logs').fetchone()['count']
        
        # Delete all activity logs
        cursor.execute('DELETE FROM activity_logs')
        conn.commit()
        conn.close()
        
        # Log the deletion action (this creates a new entry in the fresh log)
        log_activity(
            action_type='DELETE_ALL',
            entity_type='activity_logs',
            entity_name='all',
            employee_name='owner',
            reason='Manual deletion',
            details=f'Cleared {count} activity log entries'
        )
        
        flash(f'✅ Cleared {count} activity log entries', 'success')
        return redirect(url_for('activity_logs'))
        
    except Exception as e:
        flash(f'❌ Error clearing activity logs: {str(e)}', 'error')
        return redirect(url_for('activity_logs'))


# ============================================
# EMPLOYEE MANAGEMENT ROUTES (OWNER ONLY)
# ============================================

@app.route('/admin/employees', methods=['GET'])
def employee_management():
    """Employee management page (owner only)"""
    # Check if owner is authenticated
    if not AuthenticationManager.is_owner():
        flash('❌ Access denied. Owner authentication required.', 'error')
        return redirect(url_for('index'))
    
    # Get all employees
    conn = get_db_connection()
    employees = conn.execute('''
        SELECT employee_name, is_active, created_at, updated_at
        FROM employee_credentials
        ORDER BY employee_name
    ''').fetchall()
    conn.close()
    
    return render_template(
        'employee_management.html',
        business_name=BUSINESS_NAME,
        business_color=BUSINESS_COLOR,
        employees=employees
    )


@app.route('/api/employees/add', methods=['POST'])
def add_employee_api():
    """Add new employee (owner only)"""
    # Check if owner is authenticated
    if not AuthenticationManager.is_owner():
        flash('❌ Access denied. Owner authentication required.', 'error')
        return redirect(url_for('index'))
    
    try:
        employee_name = normalize_name(request.form.get('employee_name', '').strip())
        password = request.form.get('password', '')
        confirm_password = request.form.get('confirm_password', '')
        
        # Validation
        if not employee_name:
            flash('❌ Employee name is required', 'error')
            return redirect(url_for('employee_management'))
        
        if not password:
            flash('❌ Password is required', 'error')
            return redirect(url_for('employee_management'))
        
        if password != confirm_password:
            flash('❌ Passwords do not match', 'error')
            return redirect(url_for('employee_management'))
        
        if len(password) < 6:
            flash('❌ Password must be at least 6 characters', 'error')
            return redirect(url_for('employee_management'))
        
        # Check if employee already exists
        conn = get_db_connection()
        existing = conn.execute('''
            SELECT employee_name FROM employee_credentials WHERE employee_name = ?
        ''', (employee_name,)).fetchone()
        
        if existing:
            conn.close()
            flash(f'❌ Employee "{employee_name}" already exists', 'error')
            return redirect(url_for('employee_management'))
        
        # Hash password and create employee
        password_hash = AuthenticationManager.hash_password(password)
        conn.execute('''
            INSERT INTO employee_credentials (employee_name, password_hash, is_active)
            VALUES (?, ?, 1)
        ''', (employee_name, password_hash))
        conn.commit()
        conn.close()
        
        # Log the action
        AuditLogger.log_action('create_employee', 'employee_credentials', employee_name, 'owner',
                               f'Created employee account for {employee_name}')
        
        flash(f'✅ Employee "{employee_name}" added successfully', 'success')
        return redirect(url_for('employee_management'))
        
    except Exception as e:
        flash(f'❌ Error adding employee: {str(e)}', 'error')
        return redirect(url_for('employee_management'))


@app.route('/api/employees/reset-password', methods=['POST'])
def reset_employee_password_api():
    """Reset employee password (owner only)"""
    # Check if owner is authenticated
    if not AuthenticationManager.is_owner():
        flash('❌ Access denied. Owner authentication required.', 'error')
        return redirect(url_for('index'))
    
    try:
        employee_name = request.form.get('employee_name', '').strip()
        new_password = request.form.get('new_password', '')
        confirm_new_password = request.form.get('confirm_new_password', '')
        
        # Validation
        if not employee_name:
            flash('❌ Employee name is required', 'error')
            return redirect(url_for('employee_management'))
        
        if not new_password:
            flash('❌ New password is required', 'error')
            return redirect(url_for('employee_management'))
        
        if new_password != confirm_new_password:
            flash('❌ Passwords do not match', 'error')
            return redirect(url_for('employee_management'))
        
        if len(new_password) < 6:
            flash('❌ Password must be at least 6 characters', 'error')
            return redirect(url_for('employee_management'))
        
        # Check if employee exists
        conn = get_db_connection()
        existing = conn.execute('''
            SELECT employee_name FROM employee_credentials WHERE employee_name = ?
        ''', (employee_name,)).fetchone()
        
        if not existing:
            conn.close()
            flash(f'❌ Employee "{employee_name}" not found', 'error')
            return redirect(url_for('employee_management'))
        
        # Hash new password and update
        password_hash = AuthenticationManager.hash_password(new_password)
        conn.execute('''
            UPDATE employee_credentials 
            SET password_hash = ?, updated_at = ?
            WHERE employee_name = ?
        ''', (password_hash, datetime.now(), employee_name))
        conn.commit()
        conn.close()
        
        # Log the action
        AuditLogger.log_action('reset_password', 'employee_credentials', employee_name, 'owner',
                               f'Reset password for {employee_name}')
        
        flash(f'✅ Password reset successfully for "{employee_name}"', 'success')
        return redirect(url_for('employee_management'))
        
    except Exception as e:
        flash(f'❌ Error resetting password: {str(e)}', 'error')
        return redirect(url_for('employee_management'))


@app.route('/api/employees/deactivate', methods=['POST'])
def deactivate_employee_api():
    """Deactivate employee (owner only)"""
    # Check if owner is authenticated
    if not AuthenticationManager.is_owner():
        flash('❌ Access denied. Owner authentication required.', 'error')
        return redirect(url_for('index'))
    
    try:
        employee_name = request.form.get('employee_name', '').strip()
        
        if not employee_name:
            flash('❌ Employee name is required', 'error')
            return redirect(url_for('employee_management'))
        
        # Check if employee has active shift
        active_shift = ActiveShiftManager.get_active_shift()
        if active_shift and active_shift['employee_name'] == employee_name:
            flash(f'❌ Cannot deactivate {employee_name} - they have an active shift', 'error')
            return redirect(url_for('employee_management'))
        
        # Deactivate employee
        conn = get_db_connection()
        conn.execute('''
            UPDATE employee_credentials 
            SET is_active = 0, updated_at = ?
            WHERE employee_name = ?
        ''', (datetime.now(), employee_name))
        conn.commit()
        conn.close()
        
        # Log the action
        AuditLogger.log_action('deactivate_employee', 'employee_credentials', employee_name, 'owner',
                               f'Deactivated employee {employee_name}')
        
        flash(f'✅ Employee "{employee_name}" deactivated', 'success')
        return redirect(url_for('employee_management'))
        
    except Exception as e:
        flash(f'❌ Error deactivating employee: {str(e)}', 'error')
        return redirect(url_for('employee_management'))


@app.route('/api/employees/activate', methods=['POST'])
def activate_employee_api():
    """Activate employee (owner only)"""
    # Check if owner is authenticated
    if not AuthenticationManager.is_owner():
        flash('❌ Access denied. Owner authentication required.', 'error')
        return redirect(url_for('index'))
    
    try:
        employee_name = request.form.get('employee_name', '').strip()
        
        if not employee_name:
            flash('❌ Employee name is required', 'error')
            return redirect(url_for('employee_management'))
        
        # Activate employee
        conn = get_db_connection()
        conn.execute('''
            UPDATE employee_credentials 
            SET is_active = 1, updated_at = ?
            WHERE employee_name = ?
        ''', (datetime.now(), employee_name))
        conn.commit()
        conn.close()
        
        # Log the action
        AuditLogger.log_action('activate_employee', 'employee_credentials', employee_name, 'owner',
                               f'Activated employee {employee_name}')
        
        flash(f'✅ Employee "{employee_name}" activated', 'success')
        return redirect(url_for('employee_management'))
        
    except Exception as e:
        flash(f'❌ Error activating employee: {str(e)}', 'error')
        return redirect(url_for('employee_management'))


@app.route('/api/employees/<employee_name>/details', methods=['GET'])
def get_employee_details(employee_name):
    """Get detailed employee information including shift history and performance (owner only)"""
    # Check if owner is authenticated
    if not AuthenticationManager.is_owner():
        return jsonify({'success': False, 'error': 'Access denied'}), 403
    
    try:
        conn = get_db_connection()
        
        # Get employee credentials info
        employee = conn.execute('''
            SELECT employee_name, is_active, created_at, updated_at
            FROM employee_credentials
            WHERE employee_name = ?
        ''', (employee_name,)).fetchone()
        
        if not employee:
            conn.close()
            return jsonify({'success': False, 'error': 'Employee not found'}), 404
        
        # Get all shifts for this employee
        shifts = conn.execute('''
            SELECT * FROM shifts
            WHERE employee_name = ?
            ORDER BY shift_time DESC
        ''', (employee_name,)).fetchall()
        
        # Calculate shift details with P/L
        shift_details = []
        total_pl = 0
        total_shifts = len(shifts)
        
        for i, shift in enumerate(shifts):
            # Get previous shift for P/L calculation
            if i < len(shifts) - 1:
                previous_shift = shifts[i + 1]
                calc = calculate_shift_pl(shift, previous_shift)
                
                if calc:
                    shift_pl = calc['total_pl']
                    total_pl += shift_pl
                    
                    # Get customers for this shift
                    customers = conn.execute('''
                        SELECT customer_name, amount, payment_method, sale_date, promo_amount
                        FROM shift_customers
                        WHERE shift_id = ?
                    ''', (shift['id'],)).fetchall()
                    
                    total_sales = sum([c['amount'] for c in customers])
                    total_promos = sum([c['promo_amount'] for c in customers])
                    
                    shift_details.append({
                        'id': shift['id'],
                        'shift_date': shift['shift_date'],
                        'shift_time': shift['shift_time'],
                        'pl': shift_pl,
                        'transaction_error': shift['transaction_error'] or 0,
                        'total_refund': shift['total_refund'] or 0,
                        'customer_count': len(customers),
                        'total_sales': total_sales,
                        'total_promos': total_promos,
                        'notes': shift['notes'] or '',
                        'completed_by': shift['completed_by'] or employee_name,
                        'force_completed': shift['force_completed'] or 0
                    })
        
        # Calculate statistics
        avg_pl = total_pl / total_shifts if total_shifts > 0 else 0
        profitable_shifts = len([s for s in shift_details if s['pl'] > 0])
        loss_shifts = len([s for s in shift_details if s['pl'] < 0])
        
        # Get best and worst shifts
        best_shift = max(shift_details, key=lambda x: x['pl']) if shift_details else None
        worst_shift = min(shift_details, key=lambda x: x['pl']) if shift_details else None
        
        # Get total customers served
        total_customers = conn.execute('''
            SELECT COUNT(DISTINCT sc.customer_name) as count
            FROM shift_customers sc
            JOIN shifts s ON sc.shift_id = s.id
            WHERE s.employee_name = ?
        ''', (employee_name,)).fetchone()['count']
        
        # Get recent activity from audit log
        recent_activity = conn.execute('''
            SELECT action_type, entity_type, details, timestamp
            FROM audit_log
            WHERE user_identifier = ? OR details LIKE ?
            ORDER BY timestamp DESC
            LIMIT 10
        ''', (employee_name, f'%{employee_name}%')).fetchall()
        
        conn.close()
        
        return jsonify({
            'success': True,
            'employee': {
                'name': employee['employee_name'],
                'is_active': bool(employee['is_active']),
                'created_at': employee['created_at'],
                'updated_at': employee['updated_at']
            },
            'statistics': {
                'total_shifts': total_shifts,
                'total_pl': total_pl,
                'avg_pl': avg_pl,
                'profitable_shifts': profitable_shifts,
                'loss_shifts': loss_shifts,
                'total_customers': total_customers
            },
            'shifts': shift_details,
            'best_shift': best_shift,
            'worst_shift': worst_shift,
            'recent_activity': [dict(a) for a in recent_activity]
        })
        
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/archive', methods=['POST'])
def archive():
    """Archive shifts within a date range"""
    try:
        start_date = request.form.get('start_date')
        end_date = request.form.get('end_date')

        if not start_date or not end_date:
            flash('⚠️ Please select both start and end dates', 'error')
            return redirect(url_for('index'))

        archived_count = archive_shifts_date_range(start_date, end_date)

        if archived_count > 0:
            flash(f'✅ Archived {archived_count} shifts from {start_date} to {end_date}', 'success')
        else:
            flash(f'ℹ️ No shifts found between {start_date} and {end_date}', 'info')

    except Exception as e:
        flash(f'❌ Error archiving: {str(e)}', 'error')

    return redirect(url_for('index'))


@app.route('/archive-view', methods=['GET', 'POST'])
def archive_view():
    """View archived shifts grouped by week (owner only)"""
    if not AuthenticationManager.is_owner():
        return render_template(
            'password_prompt.html',
            business_name=BUSINESS_NAME,
            title='Archive Access',
            message='Enter admin password to view archives',
            action_url=url_for('archive_view')
        )
    
    # Handle POST password prompt submission (redirect back after login)
    if request.method == 'POST':
        return redirect(url_for('archive_view'))
    
    conn = get_db_connection()
    archived_shifts = conn.execute(
        'SELECT * FROM shifts_archive ORDER BY shift_date DESC'
    ).fetchall()
    conn.close()

    # Group by week
    grouped_by_week = group_archived_shifts_by_week(archived_shifts)
    
    # Group weeks by month
    grouped_by_month = group_weeks_by_month(grouped_by_week)

    return render_template(
        'archive.html',
        business_name=BUSINESS_NAME,
        business_color=BUSINESS_COLOR,
        grouped_by_month=grouped_by_month,
        asset_names=ASSET_NAMES,
        num_assets=NUM_ASSETS
    )
    


@app.route('/static/<path:filename>')
def serve_static(filename):
    """Serve static files (stylesheets)"""
    static_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'static')
    return send_from_directory(static_dir, filename)


@app.route('/api/customer/<customer_name>/history')
def customer_history(customer_name):
    """Get sale history for a specific customer"""
    conn = get_db_connection()
    history = conn.execute('''
        SELECT 
            sc.sale_date,
            sc.amount,
            sc.payment_method,
            s.employee_name
        FROM shift_customers sc
        LEFT JOIN shifts s ON sc.shift_id = s.id
        WHERE sc.customer_name = ?
        ORDER BY sc.sale_date DESC
    ''', (customer_name,)).fetchall()
    
    # Calculate stats
    total_amount = sum([row['amount'] for row in history])
    avg_amount = total_amount / len(history) if history else 0
    
    conn.close()
    
    return {
        'customer_name': customer_name,
        'history': [dict(row) for row in history],
        'stats': {
            'total_sales': len(history),
            'total_amount': total_amount,
            'avg_amount': avg_amount
        }
    }


@app.route('/api/employee/<employee_name>/shifts')
def employee_shifts(employee_name):
    """Get all shifts for a specific employee"""
    conn = get_db_connection()
    shifts = conn.execute('''
        SELECT *
        FROM shifts
        WHERE employee_name = ?
        ORDER BY shift_date DESC
    ''', (employee_name,)).fetchall()
    conn.close()
    
    # Calculate P/L for each shift
    # Skip the very first shift (last in list) - it's the baseline
    shifts_data = []
    all_shifts = list(shifts)
    
    for i, shift in enumerate(all_shifts):
        if i < len(all_shifts) - 1 and i + 1 < len(all_shifts) - 1:
            previous = all_shifts[i + 1]
            calc = calculate_shift_pl(shift, previous)
            net_pl = calc['total_pl'] if calc else 0
        else:
            net_pl = 0
        
        shifts_data.append({
            'shift_date': shift['shift_date'],
            'shift_time': shift['shift_time'],
            'net_pl': net_pl
        })
    
    return {
        'employee_name': employee_name,
        'shifts': shifts_data
    }


@app.route('/analytics')
def analytics():
    """Analytics dashboard with date filters (owner only)"""
    # Check if user has access to analytics
    user_role = AccessControlManager.get_user_role()
    if not AccessControlManager.can_access_feature('analytics', user_role):
        flash('⚠️ Access denied. Analytics is only available to the owner.', 'error')
        return redirect(url_for('index'))
    
    # Get date filter parameters
    days_filter = request.args.get('days', '30')  # Default 30 days
    start_date = request.args.get('start_date', '')
    end_date = request.args.get('end_date', '')
    
    # Calculate date range
    if start_date and end_date:
        # Custom date range
        filter_type = 'custom'
    elif days_filter:
        # Quick filter (0=today, 7, 14, 30 days)
        filter_type = days_filter
        end_date = datetime.now().strftime('%Y-%m-%d')
        if days_filter == '0':
            # Today only
            start_date = end_date
        else:
            start_date = (datetime.now() - timedelta(days=int(days_filter))).strftime('%Y-%m-%d')
    else:
        # Default 30 days
        filter_type = '30'
        end_date = datetime.now().strftime('%Y-%m-%d')
        start_date = (datetime.now() - timedelta(days=30)).strftime('%Y-%m-%d')
    
    analytics_data = get_analytics_data_filtered(start_date, end_date)
    stats = get_dashboard_stats()
    
    return render_template(
        'analytics.html',
        business_name=BUSINESS_NAME,
        business_color=BUSINESS_COLOR,
        analytics=analytics_data,
        stats=stats,
        filter_type=filter_type,
        start_date=start_date,
        end_date=end_date,
        user_role=user_role
    )


@app.route('/customer-analytics', methods=['GET', 'POST'])
def customer_analytics():
    """Customer analytics dashboard (accessible to authenticated users)"""
    # Check if user is authenticated (employee or owner)
    if not AuthenticationManager.validate_session():
        flash('❌ Please log in to view customer analytics', 'error')
        return redirect(url_for('index'))
    
    # Get user role for template
    user_role = AccessControlManager.get_user_role()
    
    # Get date range from query params
    days_filter = request.args.get('days', '30')
    custom_start = request.args.get('start_date')
    custom_end = request.args.get('end_date')
    
    from datetime import date
    today = date.today()
    
    if custom_start and custom_end:
        start_date = custom_start
        end_date = custom_end
        filter_label = f"{start_date} to {end_date}"
    elif days_filter == 'today':
        start_date = end_date = today.isoformat()
        filter_label = "Today"
    elif days_filter == '7':
        start_date = (today - timedelta(days=6)).isoformat()
        end_date = today.isoformat()
        filter_label = "Last 7 Days"
    elif days_filter == '14':
        start_date = (today - timedelta(days=13)).isoformat()
        end_date = today.isoformat()
        filter_label = "Last 14 Days"
    else:  # 30 days default
        start_date = (today - timedelta(days=29)).isoformat()
        end_date = today.isoformat()
        filter_label = "Last 30 Days"
    
    conn = get_db_connection()
    
    # Get all customers with comprehensive stats
    customers = conn.execute('''
        SELECT 
            customer_name,
            COUNT(*) as total_sales,
            SUM(amount) as total_amount,
            AVG(amount) as avg_amount,
            MIN(sale_date) as first_sale,
            MAX(sale_date) as last_sale,
            MIN(amount) as min_sale,
            MAX(amount) as max_sale,
            COUNT(DISTINCT sale_date) as unique_days_played
        FROM shift_customers
        GROUP BY customer_name
        ORDER BY total_amount DESC
    ''').fetchall()
    
    # Calculate customer segments with NEW RULES
    customer_data = []
    for customer in customers:
        last_sale = datetime.strptime(customer['last_sale'], '%Y-%m-%d')
        first_sale = datetime.strptime(customer['first_sale'], '%Y-%m-%d')
        days_since_last = (datetime.now() - last_sale).days
        days_active = (last_sale - first_sale).days + 1
        
        # Calculate weekly purchase frequency
        weeks_active = max(days_active / 7, 1)
        days_per_week = customer['unique_days_played'] / weeks_active
        avg_per_day = customer['total_amount'] / customer['unique_days_played']
        
        # SEGMENTATION RULES
        # VIP: Total sales >= VIP_MIN_SALES AND last activity within 14 days
        if customer['total_amount'] >= VIP_MIN_SALES and days_since_last <= 14:
            segment = 'VIP'
            segment_color = '#10b981'
        # Inactive: Last activity > 60 days ago
        elif days_since_last > 60:
            segment = 'Inactive'
            segment_color = '#64748b'
        # At-Risk: Last activity 30-60 days ago
        elif days_since_last > 30:
            segment = 'At-Risk'
            segment_color = '#f59e0b'
        # Regular: Last activity within 30 days (and not VIP)
        else:
            segment = 'Regular'
            segment_color = '#06b6d4'
        
        customer_data.append({
            'name': customer['customer_name'],
            'total_sales': customer['total_sales'],
            'total_amount': customer['total_amount'],
            'avg_amount': customer['avg_amount'],
            'avg_per_day': avg_per_day,
            'first_sale': customer['first_sale'],
            'last_sale': customer['last_sale'],
            'days_since_last': days_since_last,
            'unique_days_played': customer['unique_days_played'],
            'days_per_week': days_per_week,
            'min_sale': customer['min_sale'],
            'max_sale': customer['max_sale'],
            'segment': segment,
            'segment_color': segment_color
        })
    
    # Get unique customers per day timeline (for chart)
    timeline_data = conn.execute('''
        SELECT 
            sale_date,
            COUNT(DISTINCT customer_name) as unique_customers,
            SUM(amount) as total_amount
        FROM shift_customers
        WHERE sale_date BETWEEN ? AND ?
        GROUP BY sale_date
        ORDER BY sale_date
    ''', (start_date, end_date)).fetchall()
    
    # Get top buyers FOR THE SELECTED DATE RANGE
    top_buyers_query = conn.execute('''
        SELECT 
            customer_name,
            COUNT(*) as total_sales,
            SUM(amount) as total_amount,
            AVG(amount) as avg_amount,
            MAX(sale_date) as last_sale
        FROM shift_customers
        WHERE sale_date BETWEEN ? AND ?
        GROUP BY customer_name
        ORDER BY total_amount DESC
        LIMIT 10
    ''', (start_date, end_date)).fetchall()
    
    # Add segment info to top buyers
    top_buyers = []
    for buyer in top_buyers_query:
        # Find this customer in customer_data to get segment
        customer_info = next((c for c in customer_data if c['name'] == buyer['customer_name']), None)
        top_buyers.append({
            'name': buyer['customer_name'],
            'total_sales': buyer['total_sales'],
            'total_amount': buyer['total_amount'],
            'avg_amount': buyer['avg_amount'],
            'last_sale': buyer['last_sale'],
            'segment': customer_info['segment'] if customer_info else 'Regular',
            'segment_color': customer_info['segment_color'] if customer_info else '#06b6d4'
        })
    
    # Calculate metrics
    total_customers = len(customer_data)
    active_customers = len([c for c in customer_data if c['days_since_last'] < 7])
    vip_customers = len([c for c in customer_data if c['segment'] == 'VIP'])
    at_risk_customers = len([c for c in customer_data if c['segment'] == 'At-Risk'])
    inactive_customers = len([c for c in customer_data if c['segment'] == 'Inactive'])
    
    retention_rate = (active_customers / total_customers * 100) if total_customers > 0 else 0
    
    # Segment distribution
    segment_counts = {
        'VIP': vip_customers,
        'Regular': len([c for c in customer_data if c['segment'] == 'Regular']),
        'At-Risk': at_risk_customers,
        'Inactive': inactive_customers
    }
    
    # Payment method preferences for the selected date range
    payment_methods = conn.execute('''
        SELECT 
            payment_method,
            COUNT(*) as count,
            SUM(amount) as total_amount
        FROM shift_customers
        WHERE sale_date BETWEEN ? AND ?
        GROUP BY payment_method
        ORDER BY count DESC
    ''', (start_date, end_date)).fetchall()
    
    payment_method_data = [{'method': row['payment_method'], 'count': row['count'], 'total_amount': row['total_amount']} for row in payment_methods]
    
    # Calculate average sale by segment
    segment_avg_sales = {}
    for segment in ['VIP', 'Regular', 'At-Risk', 'Inactive']:
        segment_customers = [c for c in customer_data if c['segment'] == segment]
        if segment_customers:
            avg_sale = sum(c['avg_amount'] for c in segment_customers) / len(segment_customers)
            segment_avg_sales[segment] = avg_sale
        else:
            segment_avg_sales[segment] = 0
    
    conn.close()
    
    return render_template(
        'customer_analytics.html',
        business_name=BUSINESS_NAME,
        business_color=BUSINESS_COLOR,
        customers=customer_data,
        top_buyers=top_buyers,
        timeline_data=[dict(d) for d in timeline_data],
        retention_rate=retention_rate,
        total_customers=total_customers,
        active_customers=active_customers,
        vip_customers=vip_customers,
        at_risk_customers=at_risk_customers,
        inactive_customers=inactive_customers,
        segment_counts=segment_counts,
        payment_method_data=payment_method_data,
        segment_avg_sales=segment_avg_sales,
        filter_label=filter_label,
        days_filter=days_filter,
        start_date=start_date,
        end_date=end_date,
        today=today.isoformat(),
        user_role=user_role
    )


@app.route('/api/archive/preview')
def archive_preview():
    """Preview archive operation"""
    start_date = request.args.get('start_date')
    end_date = request.args.get('end_date')
    
    # Support old single-date format for backward compatibility
    if not start_date and not end_date:
        date_str = request.args.get('date')
        if not date_str:
            return {'error': 'Date required'}, 400
        preview = preview_archive(date_str)
    else:
        if not start_date or not end_date:
            return {'error': 'Both start_date and end_date required'}, 400
        preview = preview_archive_range(start_date, end_date)
    
    return preview if preview else {'count': 0}


@app.route('/archive/last-week', methods=['POST'])
def archive_last_week():
    """Archive last week's shifts"""
    try:
        # Calculate last Sunday
        today = datetime.now()
        days_since_sunday = (today.weekday() + 1) % 7
        last_sunday = today - timedelta(days=days_since_sunday)
        archive_date = last_sunday.strftime('%Y-%m-%d')
        
        archived_count = archive_shifts_before_date(archive_date)
        
        if archived_count > 0:
            flash(f'✅ Archived {archived_count} shifts from last week (before {archive_date})', 'success')
        else:
            flash(f'ℹ️ No shifts found before {archive_date}', 'info')
    except Exception as e:
        flash(f'❌ Error archiving: {str(e)}', 'error')
    
    return redirect(url_for('index'))


@app.route('/export/all')
def export_all():
    """Export all data as JSON"""
    from flask import jsonify
    
    conn = get_db_connection()
    
    # Get all data
    shifts = conn.execute('SELECT * FROM shifts ORDER BY shift_date DESC').fetchall()
    customers = conn.execute('SELECT * FROM shift_customers ORDER BY sale_date DESC').fetchall()
    archived_shifts = conn.execute('SELECT * FROM shifts_archive ORDER BY shift_date DESC').fetchall()
    
    conn.close()
    
    export_data = {
        'export_date': datetime.now().isoformat(),
        'business_name': BUSINESS_NAME,
        'shifts': [dict(row) for row in shifts],
        'customers': [dict(row) for row in customers],
        'archived_shifts': [dict(row) for row in archived_shifts]
    }
    
    return jsonify(export_data)


@app.route('/export/csv')
def export_csv():
    """Export all shifts as CSV"""
    import csv
    from io import StringIO
    from flask import Response
    
    conn = get_db_connection()
    shifts = conn.execute('SELECT * FROM shifts ORDER BY shift_date DESC').fetchall()
    conn.close()
    
    # Create CSV
    output = StringIO()
    writer = csv.writer(output)
    
    # Header
    headers = ['Date', 'Employee', 'Time']
    for i in range(1, NUM_ASSETS + 1):
        headers.extend([f'{ASSET_NAMES[i]} Current', f'{ASSET_NAMES[i]} Vendor'])
    headers.extend(['Transaction Error', 'Notes'])
    writer.writerow(headers)
    
    # Data
    for shift in shifts:
        row = [shift['shift_date'], shift['employee_name'], shift['shift_time']]
        for i in range(1, NUM_ASSETS + 1):
            row.append(shift[f'asset_{i}'] or 0)
            row.append(shift[f'vendor_{i}'] or 0)
        row.extend([shift['transaction_error'] or 0, shift['notes'] or ''])
        writer.writerow(row)
    
    output.seek(0)
    return Response(
        output.getvalue(),
        mimetype='text/csv',
        headers={'Content-Disposition': f'attachment; filename=tallypoint_shifts_{datetime.now().strftime("%Y%m%d")}.csv'}
    )


@app.route('/export/archive-csv')
def export_archive_csv():
    """Export archived shifts as CSV"""
    import csv
    from io import StringIO
    from flask import Response
    
    conn = get_db_connection()
    archived_shifts = conn.execute('SELECT * FROM shifts_archive ORDER BY shift_date DESC').fetchall()
    conn.close()
    
    # Create CSV
    output = StringIO()
    writer = csv.writer(output)
    
    # Header
    headers = ['Date', 'Employee', 'Time']
    for i in range(1, NUM_ASSETS + 1):
        headers.extend([f'{ASSET_NAMES[i]} Current', f'{ASSET_NAMES[i]} Vendor'])
    headers.extend(['Transaction Error', 'Notes', 'Archived At'])
    writer.writerow(headers)
    
    # Data
    for shift in archived_shifts:
        row = [shift['shift_date'], shift['employee_name'], shift['shift_time']]
        for i in range(1, NUM_ASSETS + 1):
            row.append(shift[f'asset_{i}'] or 0)
            row.append(shift[f'vendor_{i}'] or 0)
        row.extend([shift['transaction_error'] or 0, shift['notes'] or '', shift['archived_at']])
        writer.writerow(row)
    
    output.seek(0)
    return Response(
        output.getvalue(),
        mimetype='text/csv',
        headers={'Content-Disposition': f'attachment; filename=tallypoint_archive_{datetime.now().strftime("%Y%m%d")}.csv'}
    )


@app.route('/history/search')
def history_search():
    """Search and filter history"""
    search_query = request.args.get('q', '')
    start_date = request.args.get('start_date', '')
    end_date = request.args.get('end_date', '')
    employee = request.args.get('employee', '')
    
    conn = get_db_connection()
    
    # Build query
    query = 'SELECT * FROM shifts WHERE 1=1'
    params = []
    
    if search_query:
        query += ' AND (employee_name LIKE ? OR notes LIKE ?)'
        params.extend([f'%{search_query}%', f'%{search_query}%'])
    
    if start_date:
        query += ' AND shift_date >= ?'
        params.append(start_date)
    
    if end_date:
        query += ' AND shift_date <= ?'
        params.append(end_date)
    
    if employee:
        query += ' AND employee_name = ?'
        params.append(employee)
    
    query += ' ORDER BY shift_date DESC, shift_time DESC LIMIT 100'
    
    shifts_raw = conn.execute(query, params).fetchall()
    
    # Get customer counts in a single query
    if shifts_raw:
        shift_ids_list = [s['id'] for s in shifts_raw]
        placeholders = ','.join(['?' for _ in shift_ids_list])
        customer_counts_raw = conn.execute(
            f'SELECT shift_id, COUNT(*) as cnt FROM shift_customers WHERE shift_id IN ({placeholders}) GROUP BY shift_id',
            shift_ids_list
        ).fetchall()
        customer_counts = {row['shift_id']: row['cnt'] for row in customer_counts_raw}
    else:
        customer_counts = {}
    
    conn.close()
    
    # Convert Row objects to dicts
    shifts = [dict(shift) for shift in shifts_raw]
    
    # Calculate P/L for each shift
    shifts_with_calc = []
    for i, shift in enumerate(shifts):
        # Get previous shift for comparison
        if i < len(shifts) - 1:
            previous = shifts[i + 1]
            calc = calculate_shift_pl(shift, previous)
        else:
            calc = None
        
        shifts_with_calc.append({
            'shift': shift,
            'calc': calc,
            'customer_count': customer_counts.get(shift['id'], 0)
        })
    
    # Group shifts by day
    grouped_by_day = group_shifts_by_day(shifts_with_calc)
    
    return render_template(
        'history.html',
        business_name=BUSINESS_NAME,
        business_color=BUSINESS_COLOR,
        grouped_by_day=grouped_by_day,
        asset_names=ASSET_NAMES,
        search_query=search_query,
        start_date=start_date,
        end_date=end_date,
        employee=employee
    )


@app.route('/bulk/delete', methods=['POST'])
def bulk_delete():
    """Bulk delete shifts (password protected)"""
    # Check password first
    password = request.form.get('admin_password', '')
    if not AuthenticationManager.authenticate(password):
        flash('❌ Incorrect admin password. Delete operation cancelled.', 'error')
        return redirect(url_for('history'))
    
    shift_ids = request.form.getlist('shift_ids[]')
    
    if not shift_ids:
        flash('⚠️ No shifts selected', 'error')
        return redirect(url_for('history'))
    
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        
        for shift_id in shift_ids:
            # Delete customers first
            cursor.execute('DELETE FROM shift_customers WHERE shift_id = ?', (shift_id,))
            # Delete shift
            cursor.execute('DELETE FROM shifts WHERE id = ?', (shift_id,))
        
        conn.commit()
        conn.close()
        
        flash(f'✅ Deleted {len(shift_ids)} shifts', 'success')
    except Exception as e:
        flash(f'❌ Error deleting: {str(e)}', 'error')
    
    return redirect(url_for('history'))


@app.route('/delete-shift', methods=['POST'])
def delete_shift():
    """Delete a single shift (password protected)"""
    # Check password first
    password = request.form.get('admin_password', '')
    if not AuthenticationManager.authenticate(password):
        flash('❌ Incorrect admin password. Delete operation cancelled.', 'error')
        return redirect(url_for('history'))
    
    shift_id = request.form.get('shift_id')
    
    if not shift_id:
        flash('⚠️ No shift specified', 'error')
        return redirect(url_for('history'))
    
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        
        # Get shift info for confirmation message
        shift = cursor.execute('SELECT shift_date, employee_name FROM shifts WHERE id = ?', (shift_id,)).fetchone()
        
        if shift:
            # Delete customers first
            cursor.execute('DELETE FROM shift_customers WHERE shift_id = ?', (shift_id,))
            # Delete shift
            cursor.execute('DELETE FROM shifts WHERE id = ?', (shift_id,))
            
            conn.commit()
            conn.close()
            
            # Log the deletion
            log_activity(
                action_type='DELETE',
                entity_type='shift',
                entity_name=str(shift_id),
                employee_name='owner',
                reason='Manual deletion',
                details=f'Deleted shift from {shift["shift_date"]} by {shift["employee_name"]}'
            )
            
            flash(f'✅ Deleted shift from {shift["shift_date"]} by {shift["employee_name"]}', 'success')
        else:
            flash('⚠️ Shift not found', 'error')
            conn.close()
    except Exception as e:
        flash(f'❌ Error deleting: {str(e)}', 'error')
    
    return redirect(url_for('history'))


@app.route('/delete-archive-shift', methods=['POST'])
def delete_archive_shift():
    """Delete a single archived shift (password protected)"""
    # Check password first
    password = request.form.get('admin_password', '')
    if not AuthenticationManager.authenticate(password):
        flash('❌ Incorrect admin password. Delete operation cancelled.', 'error')
        return redirect(url_for('archive_view'))
    
    shift_id = request.form.get('shift_id')
    
    if not shift_id:
        flash('⚠️ No shift specified', 'error')
        return redirect(url_for('archive_view'))
    
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        
        # Get shift info for confirmation message
        shift = cursor.execute('SELECT shift_date, employee_name FROM shifts_archive WHERE id = ?', (shift_id,)).fetchone()
        
        if shift:
            # Delete customers first
            cursor.execute('DELETE FROM shift_customers_archive WHERE shift_id = ?', (shift_id,))
            # Delete shift
            cursor.execute('DELETE FROM shifts_archive WHERE id = ?', (shift_id,))
            
            conn.commit()
            flash(f'✅ Deleted archived shift from {shift["shift_date"]} by {shift["employee_name"]}', 'success')
        else:
            flash('⚠️ Archived shift not found', 'error')
        
        conn.close()
    except Exception as e:
        flash(f'❌ Error deleting: {str(e)}', 'error')
    
    return redirect(url_for('archive_view'))


@app.route('/delete-archive-week', methods=['POST'])
def delete_archive_week():
    """Delete all shifts from a week in archive (password protected)"""
    # Check password first
    password = request.form.get('admin_password', '')
    if not AuthenticationManager.authenticate(password):
        flash('❌ Incorrect admin password. Delete operation cancelled.', 'error')
        return redirect(url_for('archive_view'))
    
    import json
    shift_ids_json = request.form.get('shift_ids', '[]')
    shift_ids = json.loads(shift_ids_json)
    
    if not shift_ids:
        flash('⚠️ No shifts specified', 'error')
        return redirect(url_for('archive_view'))
    
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        
        for shift_id in shift_ids:
            # Delete customers first
            cursor.execute('DELETE FROM shift_customers_archive WHERE shift_id = ?', (shift_id,))
            # Delete shift
            cursor.execute('DELETE FROM shifts_archive WHERE id = ?', (shift_id,))
        
        conn.commit()
        conn.close()
        
        flash(f'✅ Deleted {len(shift_ids)} archived shifts from the week', 'success')
    except Exception as e:
        flash(f'❌ Error deleting: {str(e)}', 'error')
    
    return redirect(url_for('archive_view'))


@app.route('/unarchive-shift', methods=['POST'])
def unarchive_shift():
    """Restore a single archived shift back to active shifts (password protected)"""
    # Check password first
    password = request.form.get('admin_password', '')
    if not AuthenticationManager.authenticate(password):
        flash('❌ Incorrect admin password. Restore operation cancelled.', 'error')
        return redirect(url_for('archive_view'))
    
    shift_id = request.form.get('shift_id')
    
    if not shift_id:
        flash('⚠️ No shift specified', 'error')
        return redirect(url_for('archive_view'))
    
    try:
        unarchived_count = unarchive_shifts([shift_id])
        
        if unarchived_count > 0:
            flash(f'✅ Restored 1 shift back to active shifts', 'success')
        else:
            flash('⚠️ Shift not found in archive', 'error')
    except Exception as e:
        flash(f'❌ Error restoring: {str(e)}', 'error')
    
    return redirect(url_for('archive_view'))


@app.route('/unarchive-week', methods=['POST'])
def unarchive_week():
    """Restore all shifts from a week back to active shifts (password protected)"""
    # Check password first
    password = request.form.get('admin_password', '')
    if not AuthenticationManager.authenticate(password):
        flash('❌ Incorrect admin password. Restore operation cancelled.', 'error')
        return redirect(url_for('archive_view'))
    
    import json
    shift_ids_json = request.form.get('shift_ids', '[]')
    shift_ids = json.loads(shift_ids_json)
    
    if not shift_ids:
        flash('⚠️ No shifts specified', 'error')
        return redirect(url_for('archive_view'))
    
    try:
        unarchived_count = unarchive_shifts(shift_ids)
        
        if unarchived_count > 0:
            flash(f'✅ Restored {unarchived_count} shifts back to active shifts', 'success')
        else:
            flash('⚠️ No shifts found in archive', 'error')
    except Exception as e:
        flash(f'❌ Error restoring: {str(e)}', 'error')
    
    return redirect(url_for('archive_view'))


# ============================================
# RUN APPLICATION
# ============================================

@app.route('/archive/week-report/<int:week_index>', methods=['GET', 'POST'])
def week_report(week_index):
    """Generate a professional weekly report for a specific week (owner only)"""
    if not AuthenticationManager.is_owner():
        return render_template(
            'password_prompt.html',
            business_name=BUSINESS_NAME,
            title='Weekly Report Access',
            message='Enter admin password to view detailed weekly report',
            action_url=url_for('week_report', week_index=week_index)
        )
    
    # Handle POST password prompt submission (redirect back after login)
    if request.method == 'POST':
        return redirect(url_for('week_report', week_index=week_index))
    
    conn = get_db_connection()
    archived_shifts = conn.execute(
        'SELECT * FROM shifts_archive ORDER BY shift_date DESC'
    ).fetchall()
    conn.close()
    
    # Group by week with enhanced metrics
    grouped_by_week = group_archived_shifts_by_week(archived_shifts)
    
    # Check if week_index is valid
    if week_index < 0 or week_index >= len(grouped_by_week):
        flash('⚠️ Week not found', 'error')
        return redirect(url_for('archive_view'))
    
    week_data = grouped_by_week[week_index]
    
    return render_template(
        'week_report.html',
        business_name=BUSINESS_NAME,
        business_color=BUSINESS_COLOR,
        week_data=week_data,
        asset_names=ASSET_NAMES,
        num_assets=NUM_ASSETS
    )


@app.route('/admin/delete-all-data', methods=['POST'])
def delete_all_data():
    """Delete ALL data from database (password protected) - USE WITH CAUTION"""
    password = request.form.get('admin_password', '')
    confirm = request.form.get('confirm_delete', '')
    
    if not AuthenticationManager.authenticate(password):
        flash('❌ Incorrect admin password', 'error')
        return redirect(url_for('index'))
    
    if confirm != 'DELETE ALL DATA':
        flash('❌ Confirmation text incorrect. Type exactly: DELETE ALL DATA', 'error')
        return redirect(url_for('index'))
    
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        
        # Delete all data from all tables
        cursor.execute('DELETE FROM shift_customers')
        cursor.execute('DELETE FROM shifts')
        cursor.execute('DELETE FROM shift_customers_archive')
        cursor.execute('DELETE FROM shifts_archive')
        
        # Reset auto-increment counters
        cursor.execute('DELETE FROM sqlite_sequence WHERE name="shifts"')
        cursor.execute('DELETE FROM sqlite_sequence WHERE name="shift_customers"')
        cursor.execute('DELETE FROM sqlite_sequence WHERE name="shifts_archive"')
        cursor.execute('DELETE FROM sqlite_sequence WHERE name="shift_customers_archive"')
        
        conn.commit()
        conn.close()
        
        flash('✅ All data deleted successfully. Database is now empty.', 'success')
    except Exception as e:
        flash(f'❌ Error deleting data: {str(e)}', 'error')
    
    return redirect(url_for('index'))


@app.route('/admin/delete-money-data', methods=['POST'])
def delete_money_data():
    """Delete only reconciliation data (password protected)"""
    password = request.form.get('admin_password', '')
    confirm = request.form.get('confirm_delete', '')
    
    if not AuthenticationManager.authenticate(password):
        flash('❌ Incorrect admin password', 'error')
        return redirect(url_for('money_view'))
    
    if confirm != 'DELETE MONEY DATA':
        flash('❌ Confirmation text incorrect. Type exactly: DELETE MONEY DATA', 'error')
        return redirect(url_for('money_view'))
    
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        
        # Delete only reconciliation data
        cursor.execute('DELETE FROM reconciliations')
        
        # Reset auto-increment counter
        cursor.execute('DELETE FROM sqlite_sequence WHERE name="reconciliations"')
        
        conn.commit()
        conn.close()
        
        flash('✅ All money/reconciliation data deleted successfully. Shifts and customers preserved.', 'success')
    except Exception as e:
        flash(f'❌ Error deleting money data: {str(e)}', 'error')
    
    return redirect(url_for('money_view'))


# ============================================
# RUN APPLICATION
# ============================================
# ============================================
# MONEY TAB - PASSWORD PROTECTED ADMIN ROUTE
# ============================================

@app.route('/money', methods=['GET', 'POST'])
def money_view():
    """Admin Money Tab - Owner Only"""
    from flask import session, request, redirect, url_for
    from datetime import datetime

    # Check if user has access to money tab
    user_role = AccessControlManager.get_user_role()
    if not AccessControlManager.can_access_feature('money', user_role):
        flash('⚠️ Access denied. Money tab is only available to the owner.', 'error')
        return redirect(url_for('index'))

    today = datetime.now()

    # Get reconciliation history
    conn = get_db_connection()
    reconciliation_history = conn.execute('''
        SELECT * FROM reconciliations
        ORDER BY created_at DESC
        LIMIT 50
    ''').fetchall()
    conn.close()

    return render_template(
        'money_redesigned.html',
        business_name=BUSINESS_NAME,
        business_color=BUSINESS_COLOR,
        today=today.isoformat(),
        reconciliation_history=reconciliation_history,
        user_role=user_role
    )


@app.route('/error-log')
def error_log():
    """Error log page to display all errors"""
    import os
    import json
    
    errors = []
    
    # Read error log file if it exists
    if os.path.exists('error_log.json'):
        try:
            with open('error_log.json', 'r') as f:
                errors = json.load(f)
        except:
            pass
    
    return render_template('error_log.html',
                         business_name=BUSINESS_NAME,
                         errors=errors)


@app.route('/log-error', methods=['POST'])
def log_error():
    """Log JavaScript errors from frontend"""
    import json
    import os
    from datetime import datetime
    
    try:
        error_data = request.json
        error_data['timestamp'] = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        error_data['type'] = 'JavaScript Error'
        
        # Read existing errors
        errors = []
        if os.path.exists('error_log.json'):
            try:
                with open('error_log.json', 'r') as f:
                    errors = json.load(f)
            except:
                pass
        
        # Add new error
        errors.insert(0, error_data)
        
        # Keep only last 100 errors
        errors = errors[:100]
        
        # Save errors
        with open('error_log.json', 'w') as f:
            json.dump(errors, f, indent=2)
        
        return jsonify({'success': True})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)})


@app.route('/clear-errors', methods=['POST'])
def clear_errors():
    """Clear all logged errors"""
    import os
    
    try:
        if os.path.exists('error_log.json'):
            os.remove('error_log.json')
        return jsonify({'success': True})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)})




@app.route('/money/calculate-pl', methods=['POST'])
def calculate_pl():
    """Calculate P/L and sales for date range"""
    from flask import jsonify
    
    data = request.json
    start_date = data['start_date']
    end_date = data['end_date']
    
    conn = get_db_connection()
    
    # Shifts in the range, oldest first
    all_shifts = conn.execute('''
        SELECT * FROM shifts
        WHERE shift_date >= ? AND shift_date <= ?
        ORDER BY shift_time ASC
    ''', (start_date, end_date)).fetchall()

    stock_total = lambda shift: sum(shift[f'asset_{i}'] or 0 for i in range(1, NUM_ASSETS + 1))

    # Initialize totals
    starting_total = 0
    ending_total = 0
    total_vendor_additions = 0
    excluded_shift_id = None  # a shift whose activity is outside the reconciled window

    if all_shifts:
        # Opening stock is the closing count of the shift just before the range,
        # so the first shift's own movement is reconciled along with the rest.
        baseline = conn.execute('''
            SELECT * FROM shifts WHERE shift_time < ? ORDER BY shift_time DESC LIMIT 1
        ''', (all_shifts[0]['shift_time'],)).fetchone()
        counted = all_shifts
        if baseline is None:
            # No earlier count exists (the range starts at the very first shift):
            # that shift's closing count becomes the baseline and its activity is left out.
            baseline = all_shifts[0]
            excluded_shift_id = baseline['id']
            counted = all_shifts[1:]

        starting_total = stock_total(baseline)
        ending_total = stock_total(all_shifts[-1])
        total_vendor_additions = sum(
            shift[f'vendor_{i}'] or 0 for shift in counted for i in range(1, NUM_ASSETS + 1)
        )

    # ============================================
    # TRANSACTION RECONCILIATION SYSTEM
    # Two-Phase Validation: Completeness → Cash Flow
    # ============================================
    
    # Count shifts in range
    shifts_count = conn.execute('''
        SELECT COUNT(*) as count FROM shifts
        WHERE shift_date >= ? AND shift_date <= ?
    ''', (start_date, end_date)).fetchone()['count']
    
    # Get total refunds in date range (AUTHORITATIVE - represents real money out)
    refund_data = conn.execute('''
        SELECT SUM(total_refund) as total_refunds
        FROM shifts
        WHERE shift_date >= ? AND shift_date <= ? AND id IS NOT ?
    ''', (start_date, end_date, excluded_shift_id)).fetchone()
    
    total_refunds = refund_data['total_refunds'] if refund_data['total_refunds'] else 0
    
    # Get customer sales and promos from employee data
    sale_data = conn.execute('''
        SELECT 
            SUM(sc.amount) as total_sales,
            SUM(sc.promo_amount) as total_promos
        FROM shift_customers sc
        JOIN shifts s ON sc.shift_id = s.id
        WHERE sc.sale_date >= ? AND sc.sale_date <= ? AND sc.shift_id IS NOT ?
    ''', (start_date, end_date, excluded_shift_id)).fetchone()
    
    total_sales = sale_data['total_sales'] if sale_data['total_sales'] else 0
    total_promos = sale_data['total_promos'] if sale_data['total_promos'] else 0

    # Get total adjustments (transaction errors) in date range
    adjustment_data = conn.execute('''
        SELECT SUM(transaction_error) as total_adjustments
        FROM shifts
        WHERE shift_date >= ? AND shift_date <= ? AND id IS NOT ?
    ''', (start_date, end_date, excluded_shift_id)).fetchone()
    total_adjustments = adjustment_data['total_adjustments'] if adjustment_data['total_adjustments'] else 0
    
    # ============================================
    # PHASE 1: SALE COMPLETENESS CHECK
    # Validates that all sales were reported
    # ============================================
    
    # IMPLIED_STOCK_OUT: What MUST have left stock, based on the counts
    # Formula: Starting + Received + Returned - Ending
    implied_stock_out = (starting_total + total_vendor_additions + total_refunds) - ending_total
    
    # REPORTED_STOCK_OUT: What staff recorded as sold or given as promotions
    # Formula: Reported Sales + Reported Promotions
    reported_stock_out = total_sales + total_promos
    
    # STOCK_DELTA: The discrepancy between reality and reports
    # = 0: All sales accounted for ✓
    # > 0: Sales were missed (fraud/error)
    # < 0: Over-reporting or data error
    stock_delta = implied_stock_out - reported_stock_out
    
    # Validation status
    phase1_passed = abs(stock_delta) < 0.01  # Allow for floating point rounding
    
    # ============================================
    # PHASE 2: EXPECTED CASH P/L
    # Only valid if Phase 1 passed
    # ============================================
    
    if phase1_passed:
        # Expected Cash P/L: What you should have after all transactions
        # Formula: Reported Sales - Refunds
        expected_cash_pl = total_sales - total_refunds
        validation_status = "complete"
        validation_message = "✓ All sales accounted for"
    else:
        # Phase 1 failed - Phase 2 results are INVALID
        expected_cash_pl = None
        validation_status = "incomplete"
        if stock_delta > 0:
            validation_message = f"⚠️ Missing sales: ${stock_delta:.2f} in stock unaccounted for"
        else:
            validation_message = f"⚠️ Over-reported: ${abs(stock_delta):.2f} in excess stock reported"
    
    # ============================================
    # ASSET P/L (Independent Cross-Check)
    # Used to detect delivery/count issues
    # ============================================
    
    # Stock P/L: Net stock movement from the counts alone
    # Formula: (Starting + Vendor) - Ending
    asset_pl = (starting_total + total_vendor_additions) - ending_total

    # Expected Cash: What should be in the payment accounts
    # Formula: Asset P/L - Promotions (stock given away) - Adjustments (transaction errors, stock with no cash)
    expected_cash = asset_pl - total_promos - total_adjustments

    # Legacy compatibility values
    sale_value = implied_stock_out  # Same as IMPLIED_STOCK_OUT
    sales_cash = implied_stock_out - total_promos  # Theoretical cash if all sales reported
    expected_pl = expected_cash  # For backward compatibility
    
    conn.close()
    
    # Calculate days
    from datetime import datetime
    start = datetime.strptime(start_date, '%Y-%m-%d')
    end = datetime.strptime(end_date, '%Y-%m-%d')
    days_count = (end - start).days + 1
    
    return jsonify({
        'start_date': start_date,
        'end_date': end_date,
        'days_count': days_count,
        'shifts_count': shifts_count,
        'starting_total': starting_total,
        'ending_total': ending_total,
        'total_vendor_additions': total_vendor_additions,
        
        # Phase 1: Sale Completeness
        'implied_stock_out': implied_stock_out,
        'reported_stock_out': reported_stock_out,
        'stock_delta': stock_delta,
        'phase1_passed': phase1_passed,
        'validation_status': validation_status,
        'validation_message': validation_message,
        
        # Stock P/L (ground truth from stock counts)
        'asset_pl': asset_pl,
        'actual_pl': asset_pl,

        # Employee-reported data
        'total_sales': total_sales,
        'total_promos': total_promos,
        'total_refunds': total_refunds,
        'total_adjustments': total_adjustments,

        # Expected Cash = Asset P/L - Promotions - Adjustments
        'expected_cash': expected_cash,
        'expected_pl': expected_cash,

        # Legacy
        'sale_value': sale_value,
        'sales_cash': sales_cash,
        'expected_cash_pl': expected_cash,
    })


@app.route('/money/save-reconciliation', methods=['POST'])
def save_reconciliation():
    """Save reconciliation to database"""
    from flask import jsonify
    
    data = request.json
    
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        
        cursor.execute('''
            INSERT INTO reconciliations (
                start_date, end_date, days_count, shifts_count,
                asset_pl, transaction_error, net_pl,
                total_sales, total_promos, total_refunds, net_sales,
                card_amount, cash_amount, bank_amount, wallet_amount,
                your_total, discrepancy, expense_amount, expense_comment
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ''', (
            data['start_date'],
            data['end_date'],
            data['days_count'],
            data['shifts_count'],
            data.get('actual_pl', 0),  # Changed from asset_pl to actual_pl
            0,  # transaction_error (not used in new calculation)
            data.get('expected_pl', 0),  # net_pl is now expected_pl
            data['total_sales'],
            data['total_promos'],
            data.get('total_refunds', 0),
            data.get('expected_cash', 0),  # net_sales is now expected_cash
            data['card'],
            data['cash'],
            data['bank'],
            data['wallet'],
            data['your_total'],
            data['discrepancy'],
            data.get('expense_amount', 0),
            data.get('expense_comment', '')
        ))
        
        conn.commit()
        conn.close()
        
        return jsonify({'success': True})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)})


@app.route('/money/delete-reconciliation', methods=['POST'])
def delete_reconciliation():
    """Delete reconciliation with password protection"""
    from flask import jsonify
    
    data = request.json
    recon_id = data['id']
    password = data['password']
    
    # Use proper authentication instead of hardcoded password
    if not AuthenticationManager.authenticate(password):
        return jsonify({'success': False, 'error': 'Incorrect password'})
    
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute('DELETE FROM reconciliations WHERE id = ?', (recon_id,))
        conn.commit()
        conn.close()
        return jsonify({'success': True})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)})


@app.route('/money/reconciliation-details/<int:recon_id>', methods=['GET'])
def get_reconciliation_details(recon_id):
    """Fetch detailed data for a specific reconciliation"""
    from flask import jsonify
    
    try:
        conn = get_db_connection()
        
        # Get reconciliation data
        recon = conn.execute(
            'SELECT * FROM reconciliations WHERE id = ?',
            (recon_id,)
        ).fetchone()
        
        if not recon:
            conn.close()
            return jsonify({'success': False, 'error': 'Reconciliation not found'})
        
        # Get employee data for the period (just shift counts, no P/L since it's not stored)
        employees = conn.execute('''
            SELECT 
                employee_name,
                COUNT(*) as shift_count
            FROM shifts
            WHERE shift_date >= ? AND shift_date <= ?
            GROUP BY employee_name
        ''', (recon['start_date'], recon['end_date'])).fetchall()
        
        conn.close()
        
        # Format response
        return jsonify({
            'success': True,
            'id': recon['id'],
            'start_date': recon['start_date'],
            'end_date': recon['end_date'],
            'days_count': recon['days_count'],
            'shifts_count': recon['shifts_count'],
            'asset_pl': recon['asset_pl'],
            'transaction_error': recon['transaction_error'],
            'net_pl': recon['net_pl'],
            'total_sales': recon['total_sales'],
            'total_promos': recon['total_promos'],
            'total_refunds': recon['total_refunds'],
            'net_sales': recon['net_sales'],
            'card_amount': recon['card_amount'],
            'cash_amount': recon['cash_amount'],
            'bank_amount': recon['bank_amount'],
            'wallet_amount': recon['wallet_amount'],
            'your_total': recon['your_total'],
            'discrepancy': recon['discrepancy'],
            'expense_amount': recon['expense_amount'] if 'expense_amount' in recon.keys() else 0,
            'expense_comment': recon['expense_comment'] if 'expense_comment' in recon.keys() else '',
            'created_at': recon['created_at'],
            'employees': [{'name': emp['employee_name'], 'shift_count': emp['shift_count']} for emp in employees]
        })
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)})


@app.route('/money/update-reconciliation', methods=['POST'])
def update_reconciliation():
    """Update reconciliation account balances and notes"""
    from flask import jsonify
    
    try:
        data = request.json
        recon_id = data['recon_id']
        
        # Get current reconciliation to get net_sales
        conn = get_db_connection()
        current = conn.execute(
            'SELECT net_sales FROM reconciliations WHERE id = ?',
            (recon_id,)
        ).fetchone()
        
        if not current:
            conn.close()
            return jsonify({'success': False, 'error': 'Reconciliation not found'})
        
        # Calculate new values
        your_total = (
            data['card'] + 
            data['cash'] + 
            data['bank'] + 
            data['wallet']
        )
        discrepancy = your_total - current['net_sales']
        
        # Update database
        conn.execute('''
            UPDATE reconciliations
            SET card_amount = ?,
                cash_amount = ?,
                bank_amount = ?,
                wallet_amount = ?,
                your_total = ?,
                discrepancy = ?,
                expense_amount = ?,
                expense_comment = ?
            WHERE id = ?
        ''', (
            data['card'],
            data['cash'],
            data['bank'],
            data['wallet'],
            your_total,
            discrepancy,
            data.get('expense_amount', 0),
            data.get('expense_comment', ''),
            recon_id
        ))
        
        conn.commit()
        conn.close()
        
        # Log activity
        log_activity(
            action_type='UPDATE',
            entity_type='reconciliation',
            entity_name=f'Reconciliation #{recon_id}',
            employee_name='Admin',
            reason='Updated account balances',
            details=f'Card: ${data["card"]:.2f}, Cash: ${data["cash"]:.2f}, Bank Transfer: ${data["bank"]:.2f}, Mobile Wallet: ${data["wallet"]:.2f}, New Total: ${your_total:.2f}, New Discrepancy: ${discrepancy:.2f}'
        )
        
        return jsonify({'success': True})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)})


@app.route('/money/chart-data', methods=['GET'])
def get_chart_data():
    """Get reconciliation data for chart visualization"""
    from flask import jsonify
    
    try:
        start_date = request.args.get('start_date', '')
        end_date = request.args.get('end_date', '')
        
        conn = get_db_connection()
        
        # Build query based on date range
        if start_date and end_date:
            reconciliations = conn.execute('''
                SELECT id, start_date, end_date, your_total, 
                       card_amount, cash_amount, bank_amount, wallet_amount,
                       created_at
                FROM reconciliations
                WHERE start_date >= ? AND end_date <= ?
                ORDER BY created_at ASC
            ''', (start_date, end_date)).fetchall()
        elif end_date:
            reconciliations = conn.execute('''
                SELECT id, start_date, end_date, your_total, 
                       card_amount, cash_amount, bank_amount, wallet_amount,
                       created_at
                FROM reconciliations
                WHERE end_date <= ?
                ORDER BY created_at ASC
            ''', (end_date,)).fetchall()
        else:
            # All time
            reconciliations = conn.execute('''
                SELECT id, start_date, end_date, your_total, 
                       card_amount, cash_amount, bank_amount, wallet_amount,
                       created_at
                FROM reconciliations
                ORDER BY created_at ASC
            ''').fetchall()
        
        conn.close()
        
        return jsonify({
            'success': True,
            'reconciliations': [dict(r) for r in reconciliations]
        })
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)})


@app.route('/confirm-balance', methods=['POST'])
def confirm_balance():
    """Save confirmed balance for a account"""
    if not AuthenticationManager.is_owner():
        return redirect(url_for('money_view'))
    
    try:
        account = request.form.get('account')
        confirmed_balance = float(request.form.get('confirmed_balance', 0))
        expected_balance = float(request.form.get('expected_balance', 0))
        difference = confirmed_balance - expected_balance
        confirmed_date = request.form.get('confirmed_date', datetime.now().strftime('%Y-%m-%d'))
        notes = request.form.get('notes', '')
        
        conn = get_db_connection()
        cursor = conn.cursor()
        
        cursor.execute('''
            INSERT INTO account_balances 
            (account, confirmed_balance, expected_balance, difference, confirmed_date, notes)
            VALUES (?, ?, ?, ?, ?, ?)
        ''', (account, confirmed_balance, expected_balance, difference, confirmed_date, notes))
        
        conn.commit()
        conn.close()
        
        flash(f'✅ Balance confirmed for {account}: ${confirmed_balance:.2f}', 'success')
    except Exception as e:
        flash(f'❌ Error confirming balance: {str(e)}', 'error')
    
    return redirect(url_for('money_view'))


@app.route('/add-expense', methods=['POST'])
def add_expense():
    """Add an expense/adjustment for a account"""
    if not AuthenticationManager.is_owner():
        return redirect(url_for('money_view'))
    
    try:
        account = request.form.get('account')
        amount = float(request.form.get('amount', 0))
        expense_type = request.form.get('expense_type', 'other')
        reason = request.form.get('reason', '')
        expense_date = request.form.get('expense_date', datetime.now().strftime('%Y-%m-%d'))
        
        conn = get_db_connection()
        cursor = conn.cursor()
        
        cursor.execute('''
            INSERT INTO account_expenses 
            (account, amount, expense_type, reason, expense_date)
            VALUES (?, ?, ?, ?, ?)
        ''', (account, amount, expense_type, reason, expense_date))
        
        conn.commit()
        conn.close()
        
        flash(f'✅ Expense added for {account}: ${amount:.2f} ({expense_type})', 'success')
    except Exception as e:
        flash(f'❌ Error adding expense: {str(e)}', 'error')
    
    return redirect(url_for('money_view'))


# ============================================
# AUTHENTICATION ROUTES
# ============================================

@app.route('/login', methods=['GET', 'POST'])
def login_page():
    """Owner login page"""
    if request.method == 'POST':
        password = request.form.get('password', '')
        
        if AuthenticationManager.authenticate(password):
            AuthenticationManager.create_session('owner')
            flash('✅ Successfully logged in as owner', 'success')
            return redirect(url_for('index'))
        else:
            flash('❌ Incorrect password', 'error')
            return redirect(url_for('login_page'))
    
    # Check if already authenticated
    if AuthenticationManager.is_owner():
        return redirect(url_for('index'))
    
    return render_template(
        'password_prompt.html',
        business_name=BUSINESS_NAME,
        business_color=BUSINESS_COLOR,
        title='Owner Login',
        message='Enter admin password to access owner features',
        action_url=url_for('login_page')
    )


# ============================================
# ACTIVE SHIFT API ROUTES
# ============================================

@app.route('/sign-in', methods=['GET'])
def sign_in_page():
    """Display sign-in page"""
    # Check if there's already an active shift
    active_shift = ActiveShiftManager.get_active_shift()
    if active_shift:
        flash(f'⚠️ {active_shift["employee_name"]} is currently signed in. They must sign out first.', 'error')
        return redirect(url_for('index'))
    
    # Get previous shift for auto-fill
    previous_shift = BalanceAutoFillService.get_previous_shift()
    starting_balances = BalanceAutoFillService.get_starting_balances()
    
    return render_template(
        'sign_in.html',
        business_name=BUSINESS_NAME,
        business_color=BUSINESS_COLOR,
        asset_names=ASSET_NAMES,
        num_assets=NUM_ASSETS,
        previous_shift=previous_shift,
        starting_balances=starting_balances
    )


@app.route('/sign-out', methods=['GET'])
def sign_out_page():
    """Display sign-out page"""
    # Check if there's an active shift
    active_shift = ActiveShiftManager.get_active_shift()
    if not active_shift:
        flash('⚠️ No active shift found. Please sign in first.', 'error')
        return redirect(url_for('index'))
    
    return render_template(
        'sign_out.html',
        business_name=BUSINESS_NAME,
        business_color=BUSINESS_COLOR,
        asset_names=ASSET_NAMES,
        num_assets=NUM_ASSETS,
        payment_methods=PAYMENT_METHODS,
        active_shift=active_shift
    )


@app.route('/open-shift', methods=['GET'])
def open_shift_page():
    """Display open shift page for viewing/editing active shift"""
    # Check if there's an active shift
    active_shift = ActiveShiftManager.get_active_shift()
    if not active_shift:
        flash('⚠️ No active shift found. Please sign in first.', 'error')
        return redirect(url_for('index'))
    
    return render_template(
        'open_shift.html',
        business_name=BUSINESS_NAME,
        business_color=BUSINESS_COLOR,
        asset_names=ASSET_NAMES,
        num_assets=NUM_ASSETS,
        payment_methods=PAYMENT_METHODS,
        promo_rates=PROMO_RATES,
        active_shift=active_shift
    )




if __name__ == '__main__':
    # Set UTF-8 encoding for console output
    import sys
    if sys.platform == 'win32':
        import codecs
        sys.stdout = codecs.getwriter('utf-8')(sys.stdout.buffer, 'strict')
        sys.stderr = codecs.getwriter('utf-8')(sys.stderr.buffer, 'strict')
    
    if not os.path.exists(DATABASE):
        print("Creating database...")
        init_db()
    else:
        print("Database found!")
        # Make sure new tables exist
        init_db()
    
    # Check for active shifts (crash recovery)
    print("\nChecking for active shifts...")
    active_shift = CrashRecoveryService.recover_active_shifts()
    if active_shift:
        if CrashRecoveryService.is_stale(active_shift):
            print(f"WARNING: Stale active shift detected for {active_shift['employee_name']}")
            print(f"   Started: {active_shift['start_time']}")
            print(f"   This shift is older than 24 hours and requires owner review.")
        else:
            print(f"Active shift restored for {active_shift['employee_name']}")
            print(f"   Started: {active_shift['start_time']}")
    else:
        print("No active shifts found")

    from config import HOST, PORT, DEBUG
    print("\n" + "=" * 60)
    print(f"{BUSINESS_NAME.upper()} - shift, stock and cash reconciliation")
    print("=" * 60)
    print(f"URL:          http://{'localhost' if HOST in ('127.0.0.1', '0.0.0.0') else HOST}:{PORT}")
    print(f"Database:     {DATABASE}")
    print("=" * 60 + "\n")

    app.run(debug=DEBUG, host=HOST, port=PORT)