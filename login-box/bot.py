"""
ClubGG Registration Bot — Email Automation Module
Runs on VPS. Reads emails via IMAP, extracts verification codes, reports to dashboard API.

Usage:
    python bot.py

The bot will:
1. Poll the API for animators needing registration
2. For each animator in "pending_email" or "pending_verification":
   - Connect to their email via IMAP
   - Search for ClubGG/GGPass verification emails
   - Extract the verification code
   - Submit it to the API
3. Loop every POLL_INTERVAL seconds
"""

import os
import re
import time
import email
import imaplib
import requests
from dotenv import load_dotenv

load_dotenv()

API_BASE = os.getenv("API_BASE_URL")
API_KEY = os.getenv("API_KEY")
IMAP_SERVER = os.getenv("IMAP_SERVER", "imap.gmail.com")
IMAP_PORT = int(os.getenv("IMAP_PORT", "993"))
POLL_INTERVAL = int(os.getenv("POLL_INTERVAL", "15"))

HEADERS = {
    "Content-Type": "application/json",
    "apikey": API_KEY,
}

# Regex patterns for ClubGG verification codes
CODE_PATTERNS = [
    r'verification\s*code\s*[:\-–]?\s*(\d{4,8})',
    r'your\s*code\s*[:\-–]?\s*(\d{4,8})',
    r'code\s*[:\-–]?\s*(\d{4,8})',
    r'\b(\d{4,6})\b',  # fallback
]


def api_get(action, params=None):
    """GET request to bot-api."""
    query = {"action": action}
    if params:
        query.update(params)
    resp = requests.get(API_BASE, params=query, headers=HEADERS, timeout=30)
    return resp.json()


def api_post(action, data):
    """POST request to bot-api."""
    url = f"{API_BASE}?action={action}"
    resp = requests.post(url, json=data, headers=HEADERS, timeout=30)
    return resp.json()


def extract_code(text):
    """Extract verification code from email body."""
    for pattern in CODE_PATTERNS:
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            return match.group(1)
    return None


def check_email_for_code(email_address, email_password):
    """
    Connect to email via IMAP and search for ClubGG verification code.
    Returns the code if found, None otherwise.
    """
    try:
        # Determine IMAP server based on email domain
        domain = email_address.split("@")[1].lower()
        imap_server = IMAP_SERVER
        if "outlook" in domain or "hotmail" in domain or "live" in domain:
            imap_server = "outlook.office365.com"
        elif "gmail" in domain or "google" in domain:
            imap_server = "imap.gmail.com"
        elif "yahoo" in domain:
            imap_server = "imap.mail.yahoo.com"

        print(f"  📧 Connecting to {imap_server} for {email_address}...")
        mail = imaplib.IMAP4_SSL(imap_server, IMAP_PORT)
        mail.login(email_address, email_password)
        mail.select("INBOX")

        # Search for recent emails from GGPass/ClubGG
        _, message_ids = mail.search(None, '(OR (FROM "ggpass") (FROM "clubgg") (SUBJECT "verification"))')
        
        if not message_ids[0]:
            print("  ℹ️  No ClubGG emails found")
            mail.logout()
            return None

        # Check the most recent matching email
        ids = message_ids[0].split()
        latest_id = ids[-1]
        
        _, msg_data = mail.fetch(latest_id, "(RFC822)")
        raw_email = msg_data[0][1]
        msg = email.message_from_bytes(raw_email)

        # Extract text body
        body = ""
        if msg.is_multipart():
            for part in msg.walk():
                if part.get_content_type() == "text/plain":
                    body = part.get_payload(decode=True).decode("utf-8", errors="ignore")
                    break
        else:
            body = msg.get_payload(decode=True).decode("utf-8", errors="ignore")

        code = extract_code(body)
        
        if code:
            print(f"  ✅ Found verification code: {code}")
            # Mark email as read
            mail.store(latest_id, "+FLAGS", "\\Seen")
        
        mail.logout()
        return code

    except imaplib.IMAP4.error as e:
        print(f"  ❌ IMAP error for {email_address}: {e}")
        return None
    except Exception as e:
        print(f"  ❌ Email check failed: {e}")
        return None


def process_pending_tasks():
    """Main loop: check for pending tasks and process them."""
    print("\n🔍 Checking for pending registration tasks...")
    
    result = api_get("pending")
    if not result.get("success"):
        print(f"  ❌ API error: {result.get('error')}")
        return

    tasks = result.get("tasks", [])
    if not tasks:
        print("  ✅ No pending tasks")
        return

    print(f"  📋 Found {len(tasks)} pending task(s)")

    for task in tasks:
        animator_id = task["id"]
        name = task["name"]
        status = task["registration_status"]
        email_addr = task.get("email")
        email_pass = task.get("email_password")

        print(f"\n  👤 {name} ({status})")

        # If we need to check email for verification code
        if status in ("pending_email", "pending_verification"):
            if not email_addr or not email_pass:
                print(f"    ⚠️  Missing email or password — skipping email check")
                continue

            code = check_email_for_code(email_addr, email_pass)
            if code:
                result = api_post("submit-code", {
                    "animator_id": animator_id,
                    "code": code,
                })
                print(f"    📤 Code submitted: {result.get('message', result.get('error'))}")
            else:
                print(f"    ⏳ No code found yet — will retry")

        elif status == "registered":
            print(f"    ℹ️  Registered, waiting for club join (manual or bot automation)")


def main():
    print("=" * 60)
    print("🤖 ClubGG Registration Bot — Email Automation")
    print(f"   API: {API_BASE}")
    print(f"   Poll interval: {POLL_INTERVAL}s")
    print("=" * 60)

    # Initial heartbeat
    api_post("heartbeat", {})
    print("💓 Heartbeat sent")

    while True:
        try:
            process_pending_tasks()
        except Exception as e:
            print(f"❌ Loop error: {e}")
        
        print(f"\n⏰ Sleeping {POLL_INTERVAL}s...")
        time.sleep(POLL_INTERVAL)


if __name__ == "__main__":
    main()
