#!/usr/bin/env python3
import imaplib
import email
import re
import subprocess
import smtplib
import time
import tempfile
import os
import json
from email.header import decode_header
from email.message import EmailMessage
from email.utils import parseaddr, getaddresses
import yaml

EMAIL = 'xyz'
PASSWORD = 'abc'
IMAP_SERVER = 'imap.gmail.com'
SMTP_SERVER = 'smtp.gmail.com'
SMTP_PORT = 465
IMAP_FOLDER = 'INBOX'
ALLOWED_SUBJECT = "Execute the Query"
APPROVERS_FILE = 'approvers.txt'
PENDING_FILE = 'pending_queries.json'

pending_production_queries = {}  # msg_id -> {"sender", "recipients", "subject", "queries": [(env, db, sql), ...]}

def load_approvers():
    if not os.path.exists(APPROVERS_FILE):
        return set()
    with open(APPROVERS_FILE) as f:
        return set(line.strip().lower() for line in f if line.strip())

def load_pending_queries():
    global pending_production_queries
    if os.path.exists(PENDING_FILE):
        try:
            with open(PENDING_FILE, 'r') as f:
                pending_production_queries.update(json.load(f))
            print(f"[+] Loaded {len(pending_production_queries)} pending queries from file.")
        except Exception as e:
            print(f"[!] Failed to load pending queries: {e}")

def save_pending_queries():
    try:
        with open(PENDING_FILE, 'w') as f:
            json.dump(pending_production_queries, f)
        print("[+] Pending queries saved.")
    except Exception as e:
        print(f"[!] Failed to save pending queries: {e}")

def decode_mime_words(s):
    decoded = decode_header(s)
    return ''.join([str(t[0], t[1] or 'utf-8') if isinstance(t[0], bytes) else t[0] for t in decoded])

def get_all_recipients(msg):
    addresses = []
    for field in ["From", "To", "Cc"]:
        raw = msg.get_all(field, [])
        addresses.extend(getaddresses(raw))
    return list(set(addr.lower() for name, addr in addresses if addr))

def extract_multiple_queries(body):
    print("[*] Extracting queries from email body...")

    # Regex: capture between Query: and next Environment:/end
    pattern = r'Environment:\s*(\w+)\s*Database:\s*(\w+)\s*Query:\s*\n+([\s\S]*?)(?=\nEnvironment:|\Z)'
    matches = re.findall(pattern, body, re.IGNORECASE | re.DOTALL)
    queries = []

    for env, db, sql in matches:
        # Strip junk after query
        sql = sql.strip()
        sql = sql.split("Thanks")[0]
        sql = sql.split("Regards")[0]
        sql = sql.split("--")[0]

        # Remove Gmail’s artifacts like <alice@example.com>
        sql = re.sub(r"<.*?>", "", sql)

        # Collapse whitespace
        sql = " ".join(sql.split())

        # Guarantee semicolon
        if not sql.endswith(";"):
            sql += ";"

        print(f"[+] Found query -> Env: {env}, DB: {db}, SQL: {sql[:80]}...")
        queries.append((env.strip().lower(), db.strip().lower(), sql))

    return queries

    return queries

def extract_clean_output(ansible_stdout):
    match = re.search(r'msg":\s*\"(.+?)\"\s*}', ansible_stdout, re.DOTALL)
    if not match:
        return "[!] No output or failed to parse."
    raw_output = match.group(1)
    cleaned = raw_output.encode().decode("unicode_escape").strip()
    cleaned = re.sub(r'(?i)^Environment:.*?\nDatabase:.*?\nQuery:\n.*?\n\nOutput:\n', '', cleaned, flags=re.DOTALL)
    cleaned = re.sub(r'\r\+', '', cleaned)
    return cleaned.strip()

#import yaml  # make sure this import exists at the top

def run_query_remotely(env, db, query, max_ssh_attempts=5, ssh_retry_delay=5):
    print(f"[*] Running query on {env}:{db} -> {query[:60]}...")
    try:
        dbmap_file = "db_mapping.yaml"
        if not os.path.exists(dbmap_file):
            return f"[ERROR] Missing db_mapping.yaml file at {dbmap_file}"

        # Load DB mapping
        with open(dbmap_file) as f:
            db_map = yaml.safe_load(f)

        if env not in db_map['mappings'] or db not in db_map['mappings'][env]:
            return f"[ERROR] No matching host for env='{env}' and db='{db}' in db_mapping.yaml"

        db_config = db_map['mappings'][env][db]
        ssh_host = db_config.get("host", "localhost")

        # SSH connectivity check
        for attempt in range(1, max_ssh_attempts + 1):
            print(f"[*] Testing SSH connectivity to {ssh_host} (Attempt {attempt}/{max_ssh_attempts})...")
            ssh_test = subprocess.run(
                ["ssh", "-o", "ConnectTimeout=15", "-o", "StrictHostKeyChecking=no", ssh_host, "echo OK"],
                capture_output=True, text=True, timeout=20
            )
            if ssh_test.returncode == 0:
                print("[+] SSH connectivity OK")
                break
            else:
                print(f"[!] SSH attempt {attempt} failed. Retrying in {ssh_retry_delay} seconds...")
                time.sleep(ssh_retry_delay)
        else:
            return f"[ERROR] Cannot reach SSH host ({ssh_host}) after {max_ssh_attempts} attempts.\nSTDERR:\n{ssh_test.stderr.strip()}\nSTDOUT:\n{ssh_test.stdout.strip()}"

        # Write query to a temporary file on controller
        with tempfile.NamedTemporaryFile(mode='w', delete=False, suffix='.sql') as tmp:
            tmp.write(query)
            tmp_path = tmp.name

        # Run Ansible against the correct remote host
        result = subprocess.run([
            "ansible-playbook", "playbooks/run_query.yml",
            "-i", "hosts.ini",
            "-l", ssh_host,  # run on the actual DB host
            "-e", f"env={env}",
            "-e", f"db={db}",
            "-e", f"sql_file={tmp_path}"
        ], capture_output=True, text=True, timeout=120)

        os.unlink(tmp_path)

        if result.returncode != 0:
            print(f"[!] Ansible stdout:\n{result.stdout}")
            print(f"[!] Ansible stderr:\n{result.stderr}")
            return f"[ERROR] Ansible failed (code {result.returncode})."

        print("[+] Query execution finished successfully.")
        return extract_clean_output(result.stdout + "\n" + result.stderr)

    except subprocess.TimeoutExpired as te:
        return f"[ERROR] Command timed out: {te.cmd}"
    except Exception as e:
        return f"[EXCEPTION] Failed in run_query_remotely: {e}"


def send_combined_reply_email(sender_email, all_recipients, original_subject, results, original_msg_id=None):
    print(f"[*] Preparing reply email to {sender_email}...")
    msg = EmailMessage()
    msg["From"] = EMAIL
    msg["To"] = sender_email
    cc_list = [e for e in all_recipients if e.lower() not in {sender_email.lower(), EMAIL.lower()}]
    if cc_list:
        msg["Cc"] = ', '.join(cc_list)
    msg["Subject"] = f"Re: {original_subject}"
    if original_msg_id:
        msg["In-Reply-To"] = original_msg_id
        msg["References"] = original_msg_id

    body = ""
    for result in results:
        output = result['output'].encode('latin1').decode('utf-8', errors='replace')
        body += f"""Environment: {result['env']}
Database: {result['db']}
Query:
{result['sql']}

Output:
{output}

{'='*60}\n\n"""

    msg.set_content(body)
    with smtplib.SMTP_SSL(SMTP_SERVER, SMTP_PORT) as smtp:
        smtp.login(EMAIL, PASSWORD)
        smtp.send_message(msg)
        print(f"[+] Sent reply to {sender_email}, cc: {', '.join(cc_list)}")

def is_dangerous_sql(sql):
    return any(kw in sql.lower() for kw in ['insert', 'update', 'delete', 'drop', 'truncate', 'alter'])

def process_email(msg):
    subject = decode_mime_words(msg["Subject"])
    sender = parseaddr(msg["From"])[1].lower()
    msg_id = msg["Message-ID"]
    in_reply_to = msg.get("In-Reply-To")
    approvers = load_approvers()

    print(f"\n[!] Processing new email from {sender} with subject '{subject}'")

    body = ""
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == "text/plain" and "attachment" not in str(part.get("Content-Disposition")):
                body += part.get_payload(decode=True).decode(errors="ignore")
    else:
        body = msg.get_payload(decode=True).decode(errors="ignore")

    recipients = get_all_recipients(msg)

    # Handle approval
    if 'approved' in subject.lower() or 'approved' in body.lower():
        if sender in approvers:
            print(f"[+] Approval received from {sender}.")
            for pending_id, data in list(pending_production_queries.items()):
                if in_reply_to and in_reply_to.strip() == pending_id.strip():
                    print(f"[+] Matching pending query found. Executing production queries.")
                    origin = data["sender"]
                    recips = data["recipients"]
                    sub = data["subject"]
                    query_list = data["queries"]
                    results = []
                    for env, db, sql in query_list:
                        output = run_query_remotely(env, db, sql)
                        results.append({'env': env, 'db': db, 'sql': sql, 'output': output})
                    send_combined_reply_email(origin, recips, sub, results, pending_id)
                    del pending_production_queries[pending_id]
                    save_pending_queries()
        else:
            print(f"[-] Approval ignored from {sender} (not in approvers list).")
        return

    # Handle query emails
    if subject.strip() == ALLOWED_SUBJECT:
        queries = extract_multiple_queries(body)
        results = []
        if not queries:
            print("[-] No queries found in this email.")
        for env, db, sql in queries:
            if env == 'production' and is_dangerous_sql(sql):
                print(f"[!] WRITE query for PRODUCTION detected -> queued for approval.")
                if msg_id not in pending_production_queries:
                    pending_production_queries[msg_id] = {
                        "sender": sender,
                        "recipients": recipients,
                        "subject": subject,
                        "queries": []
                    }
                pending_production_queries[msg_id]["queries"].append((env, db, sql))
                save_pending_queries()
            else:
                print(f"[+] Executing query immediately: {sql[:50]}...")
                output = run_query_remotely(env, db, sql)
                results.append({'env': env, 'db': db, 'sql': sql, 'output': output})
        if results:
            send_combined_reply_email(sender, recipients, subject, results, original_msg_id=msg_id)

def main_loop():
    print("[*] Monitoring email inbox...")
    load_pending_queries()
    while True:
        try:
            mail = imaplib.IMAP4_SSL(IMAP_SERVER)
            mail.login(EMAIL, PASSWORD)
            mail.select(IMAP_FOLDER)
            typ, data = mail.search(None, f'(UNSEEN SUBJECT "{ALLOWED_SUBJECT}")')
            for num in data[0].split():
                print(f"[+] New email detected (ID: {num.decode()})")
                typ, msg_data = mail.fetch(num, "(RFC822)")
                for response_part in msg_data:
                    if isinstance(response_part, tuple):
                        msg = email.message_from_bytes(response_part[1])
                        process_email(msg)
            time.sleep(30)
        except Exception as e:
            print(f"[!] Error in main loop: {e}")
            time.sleep(60)

if __name__ == "__main__":
    main_loop()
