"""Create the admin account (run once):  python create_admin.py"""
import getpass
import re
import sys

import main

u = input("Admin username (3-30 letters, numbers or _): ").strip()
if not re.fullmatch(r"[A-Za-z0-9_]{3,30}", u):
    sys.exit("Invalid username.")
if main.query("SELECT 1 FROM users WHERE LOWER(username) = ?", (u.lower(),)):
    sys.exit("That username already exists.")
p = getpass.getpass("Password (8+ characters): ")
if len(p) < 8 or p != getpass.getpass("Repeat password: "):
    sys.exit("Passwords must match and be at least 8 characters.")
main.execute("INSERT INTO users (username, password_hash, role, full_name, created_at) VALUES (?,?,?,?,?)",
             (u, main.hash_pw(p), "admin", "Unnati", main.now()))
print("Admin created. You can sign in at /login.")
