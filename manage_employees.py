"""
User Management Script
Set the owner password and manage employee credentials
(add, change password, list, delete, activate/deactivate).
"""
import sqlite3
import bcrypt
import sys
from datetime import datetime

from config import DATABASE

def hash_password(password):
    """Hash password using bcrypt"""
    return bcrypt.hashpw(password.encode('utf-8'), bcrypt.gensalt()).decode('utf-8')

def get_db_connection():
    """Get database connection"""
    conn = sqlite3.connect(DATABASE)
    conn.row_factory = sqlite3.Row
    return conn

def add_employee(employee_name, password):
    """Add new employee with password"""
    conn = get_db_connection()
    try:
        password_hash = hash_password(password)
        conn.execute('''
            INSERT INTO employee_credentials (employee_name, password_hash)
            VALUES (?, ?)
        ''', (employee_name, password_hash))
        conn.commit()
        print(f"✓ Added employee: {employee_name}")
        print(f"  Password: {password}")
    except sqlite3.IntegrityError:
        print(f"❌ Employee '{employee_name}' already exists")
    except Exception as e:
        print(f"❌ Error: {e}")
    finally:
        conn.close()

def change_password(employee_name, new_password):
    """Change employee password"""
    conn = get_db_connection()
    try:
        password_hash = hash_password(new_password)
        cursor = conn.execute('''
            UPDATE employee_credentials 
            SET password_hash = ?, updated_at = ?
            WHERE employee_name = ?
        ''', (password_hash, datetime.now(), employee_name))
        
        if cursor.rowcount > 0:
            conn.commit()
            print(f"✓ Password changed for: {employee_name}")
            print(f"  New password: {new_password}")
        else:
            print(f"❌ Employee '{employee_name}' not found")
    except Exception as e:
        print(f"❌ Error: {e}")
    finally:
        conn.close()

def list_employees():
    """List all employees"""
    conn = get_db_connection()
    try:
        employees = conn.execute('''
            SELECT employee_name, is_active, created_at, updated_at
            FROM employee_credentials
            ORDER BY employee_name
        ''').fetchall()
        
        if employees:
            print("\n" + "="*60)
            print("EMPLOYEES")
            print("="*60)
            for emp in employees:
                status = "✓ Active" if emp['is_active'] else "✗ Inactive"
                print(f"\n{emp['employee_name']}")
                print(f"  Status: {status}")
                print(f"  Created: {emp['created_at']}")
                print(f"  Updated: {emp['updated_at']}")
            print("="*60 + "\n")
        else:
            print("No employees found")
    except Exception as e:
        print(f"❌ Error: {e}")
    finally:
        conn.close()

def delete_employee(employee_name):
    """Delete employee"""
    conn = get_db_connection()
    try:
        cursor = conn.execute('''
            DELETE FROM employee_credentials
            WHERE employee_name = ?
        ''', (employee_name,))
        
        if cursor.rowcount > 0:
            conn.commit()
            print(f"✓ Deleted employee: {employee_name}")
        else:
            print(f"❌ Employee '{employee_name}' not found")
    except Exception as e:
        print(f"❌ Error: {e}")
    finally:
        conn.close()

def deactivate_employee(employee_name):
    """Deactivate employee (soft delete)"""
    conn = get_db_connection()
    try:
        cursor = conn.execute('''
            UPDATE employee_credentials 
            SET is_active = 0, updated_at = ?
            WHERE employee_name = ?
        ''', (datetime.now(), employee_name))
        
        if cursor.rowcount > 0:
            conn.commit()
            print(f"✓ Deactivated employee: {employee_name}")
        else:
            print(f"❌ Employee '{employee_name}' not found")
    except Exception as e:
        print(f"❌ Error: {e}")
    finally:
        conn.close()

def activate_employee(employee_name):
    """Activate employee"""
    conn = get_db_connection()
    try:
        cursor = conn.execute('''
            UPDATE employee_credentials 
            SET is_active = 1, updated_at = ?
            WHERE employee_name = ?
        ''', (datetime.now(), employee_name))
        
        if cursor.rowcount > 0:
            conn.commit()
            print(f"✓ Activated employee: {employee_name}")
        else:
            print(f"❌ Employee '{employee_name}' not found")
    except Exception as e:
        print(f"❌ Error: {e}")
    finally:
        conn.close()

def set_owner_password(password):
    """Set (or reset) the owner password used for the owner login"""
    if len(password) < 8:
        print("❌ Owner password must be at least 8 characters")
        return
    conn = get_db_connection()
    try:
        conn.execute('''
            CREATE TABLE IF NOT EXISTS admin_credentials (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                password_hash TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')
        conn.execute('INSERT INTO admin_credentials (password_hash) VALUES (?)', (hash_password(password),))
        conn.commit()
        print("✓ Owner password set")
    except Exception as e:
        print(f"❌ Error: {e}")
    finally:
        conn.close()

def print_usage():
    """Print usage instructions"""
    print("\n" + "="*60)
    print("USER MANAGEMENT")
    print("="*60)
    print("\nUsage:")
    print("  python manage_employees.py owner-password <password>")
    print("  python manage_employees.py add <name> <password>")
    print("  python manage_employees.py change <name> <new_password>")
    print("  python manage_employees.py list")
    print("  python manage_employees.py delete <name>")
    print("  python manage_employees.py deactivate <name>")
    print("  python manage_employees.py activate <name>")
    print("\nExamples:")
    print('  python manage_employees.py add "John Smith" "mypassword123"')
    print('  python manage_employees.py change "John Smith" "newpass456"')
    print('  python manage_employees.py list')
    print('  python manage_employees.py delete "John Smith"')
    print("="*60 + "\n")

if __name__ == '__main__':
    if len(sys.argv) < 2:
        print_usage()
        sys.exit(1)
    
    command = sys.argv[1].lower()
    
    if command == 'owner-password':
        if len(sys.argv) != 3:
            print("❌ Usage: python manage_employees.py owner-password <password>")
            sys.exit(1)
        set_owner_password(sys.argv[2])

    elif command == 'add':
        if len(sys.argv) != 4:
            print("❌ Usage: python manage_employees.py add <name> <password>")
            sys.exit(1)
        add_employee(sys.argv[2], sys.argv[3])
    
    elif command == 'change':
        if len(sys.argv) != 4:
            print("❌ Usage: python manage_employees.py change <name> <new_password>")
            sys.exit(1)
        change_password(sys.argv[2], sys.argv[3])
    
    elif command == 'list':
        list_employees()
    
    elif command == 'delete':
        if len(sys.argv) != 3:
            print("❌ Usage: python manage_employees.py delete <name>")
            sys.exit(1)
        confirm = input(f"Are you sure you want to delete '{sys.argv[2]}'? (yes/no): ")
        if confirm.lower() == 'yes':
            delete_employee(sys.argv[2])
        else:
            print("Cancelled")
    
    elif command == 'deactivate':
        if len(sys.argv) != 3:
            print("❌ Usage: python manage_employees.py deactivate <name>")
            sys.exit(1)
        deactivate_employee(sys.argv[2])
    
    elif command == 'activate':
        if len(sys.argv) != 3:
            print("❌ Usage: python manage_employees.py activate <name>")
            sys.exit(1)
        activate_employee(sys.argv[2])
    
    else:
        print(f"❌ Unknown command: {command}")
        print_usage()
        sys.exit(1)
