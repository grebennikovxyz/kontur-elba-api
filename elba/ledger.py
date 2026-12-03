"""Local request receipts. A committed reservation precedes every remote write."""
import hashlib
import hmac
import json
import os
from contextlib import closing
from pathlib import Path
import sqlite3

from api import ElbaError, HttpError


def state_dir():
    base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".local" / "state")
    root = base / "ElbaDocuments"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    return root


def connect():
    conn = sqlite3.connect(state_dir() / "receipts.sqlite3", timeout=12)
    conn.execute("""CREATE TABLE IF NOT EXISTS receipts (
        org TEXT, operation TEXT, key TEXT, digest TEXT NOT NULL, result TEXT,
        PRIMARY KEY (org,operation,key))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS bills (
        org TEXT, id TEXT, project TEXT, PRIMARY KEY(org,id))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS seller_policy (
        owner TEXT PRIMARY KEY, org TEXT)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS bank_labels (
        owner TEXT, org TEXT, bank TEXT, label TEXT NOT NULL, tags TEXT NOT NULL,
        PRIMARY KEY(owner,org,bank))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS request_sellers (
        operation TEXT, key TEXT, org TEXT NOT NULL, PRIMARY KEY(operation,key))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS invoice_entries (
        owner TEXT, org TEXT, id TEXT, number TEXT, day TEXT, seller TEXT, buyer_id TEXT, buyer TEXT,
        subject TEXT, work_context TEXT, status TEXT, checked_at TEXT, PRIMARY KEY(owner,org,id))""")
    conn.execute("CREATE INDEX IF NOT EXISTS invoice_numbers ON invoice_entries(owner,number,org)")
    return conn


def local_owner(client):
    return hmac.digest(client.key.encode(), b"elba-documents/local-registry", "sha256").hex()


def seller_policy(client):
    with closing(connect()) as conn:
        row = conn.execute("SELECT org FROM seller_policy WHERE owner=?", (local_owner(client),)).fetchone()
    if row is None:
        return {"mode": "unconfigured"}
    return {"mode": "default", "organizationId": row[0]} if row[0] else {"mode": "ask_each"}


def save_policy(client, org):
    with closing(connect()) as conn, conn:
        conn.execute("INSERT OR REPLACE INTO seller_policy(owner,org) VALUES (?,?)", (local_owner(client), org))


def request_seller(operation, key, org=None):
    """Resolve old receipts too. Reserve a seller before any dependent write."""
    with closing(connect()) as conn, conn:
        if org is not None:
            conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute("""SELECT org FROM request_sellers WHERE operation=? AND key=?
            UNION SELECT org FROM receipts WHERE operation=? AND key=?""", (operation,key,operation,key)).fetchall()
        if len(rows) > 1 or (rows and org is not None and org != rows[0][0]):
            raise ElbaError("Поручение уже связано с другим поставщиком. Проверьте исходный документ.")
        if rows:
            return rows[0][0]
        if org is not None:
            conn.execute("INSERT INTO request_sellers VALUES (?,?,?)", (operation,key,org))
        return org


def digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False,
                                     allow_nan=False).encode()).hexdigest()


def once(org, operation, key, data, write):
    fingerprint = digest(data)
    with closing(connect()) as conn:
        with conn:
            inserted = conn.execute("INSERT OR IGNORE INTO receipts VALUES (?,?,?,?,NULL)",
                                    (org, operation, key, fingerprint)).rowcount
            if not inserted:
                old, result = conn.execute("SELECT digest,result FROM receipts WHERE org=? AND operation=? AND key=?",
                                           (org, operation, key)).fetchone()
                if old != fingerprint:
                    raise ElbaError("Этот request_id уже использован с другими параметрами.")
                if result is None:
                    raise ElbaError("Запись уже начата, результат пока неизвестен. Сверьте с Эльбой до новой попытки.")
                return json.loads(result)
        try:
            response = write()
        except HttpError as error:
            if error.status in (400, 401, 402, 403, 404, 409, 422, 429):
                with conn:
                    conn.execute("DELETE FROM receipts WHERE org=? AND operation=? AND key=?", (org, operation, key))
            raise
        receipt = {k: v for k, v in response.items() if k in ("id", "status", "type")}
        with conn:
            conn.execute("UPDATE receipts SET result=? WHERE org=? AND operation=? AND key=?",
                         (json.dumps(receipt), org, operation, key))
            if operation == "create_bills" and receipt.get("id"):
                conn.execute("INSERT OR IGNORE INTO bills(org,id) VALUES (?,?)", (org, receipt["id"]))
        return receipt


def track(org, bill, project=None, *, owner=None, document=None, seller=None, buyer=None, work_context=None,
          verified=False, initial=False):
    with closing(connect()) as conn, conn:
        if initial:
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute("SELECT 1 FROM invoice_entries WHERE owner=? AND org=? AND id=?", (owner,org,bill)).fetchone():
                return
        conn.execute("""INSERT INTO bills(org,id,project) VALUES (?,?,?) ON CONFLICT(org,id)
            DO UPDATE SET project=COALESCE(excluded.project,bills.project)""", (org, bill, project))
        if owner is None:
            return
        doc = document or {}
        items = doc.get("warehouseItems") or []
        subject = ", ".join(str(row.get("productName") or "") for row in items[:3])[:300] or None
        conn.execute("""INSERT INTO invoice_entries
            (owner,org,id,number,day,seller,buyer_id,buyer,subject,work_context,status,checked_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,CASE WHEN ? THEN CURRENT_TIMESTAMP END)
            ON CONFLICT(owner,org,id) DO UPDATE SET
              number=COALESCE(excluded.number,invoice_entries.number),day=COALESCE(excluded.day,invoice_entries.day),
              seller=COALESCE(excluded.seller,invoice_entries.seller),buyer_id=COALESCE(excluded.buyer_id,invoice_entries.buyer_id),
              buyer=COALESCE(excluded.buyer,invoice_entries.buyer),subject=COALESCE(excluded.subject,invoice_entries.subject),
              work_context=COALESCE(excluded.work_context,invoice_entries.work_context),
              status=COALESCE(excluded.status,invoice_entries.status),checked_at=COALESCE(excluded.checked_at,invoice_entries.checked_at)""",
            (owner,org,bill,doc.get("number"),doc.get("date"),seller,doc.get("contractorId"),buyer,
             subject,work_context,doc.get("status"),verified))


def find_invoices(client, number, organizationId=None, limit=50, offset=0):
    with closing(connect()) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute("""SELECT e.org AS organizationId,e.id AS bill_id,e.number,e.day AS date,e.seller,
            e.buyer_id AS contractor_id,e.buyer,b.project,e.subject,e.work_context,e.status,e.checked_at
            FROM invoice_entries e JOIN bills b ON b.org=e.org AND b.id=e.id
            WHERE e.owner=? AND e.number=? AND (? IS NULL OR e.org=?)
            ORDER BY e.day DESC,e.org,e.id LIMIT ? OFFSET ?""",
            (local_owner(client), number, organizationId, organizationId, limit+1, offset)).fetchall()
    return {"bills":[dict(row) for row in rows[:limit]], "next_offset":offset+limit if len(rows)>limit else None}


def tracked(org, project=None):
    with closing(connect()) as conn:
        return conn.execute("SELECT id,project FROM bills WHERE org=? AND (? IS NULL OR project=?) ORDER BY rowid",
                            (org, project, project)).fetchall()
