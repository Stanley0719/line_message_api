import base64
import datetime
import hashlib
import heapq
import hmac
import itertools
import json
import logging
import os
import re
import sqlite3
import smtplib
import ssl
import time
import threading
from collections import defaultdict, deque
from contextlib import contextmanager
from email.message import EmailMessage
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlparse
from urllib.request import Request, urlopen


DATABASE_PATH = os.environ.get(
    "DATABASE_PATH", os.path.join(os.path.dirname(__file__), "reservations.db")
)
LINE_CHANNEL_SECRET = os.environ.get("LINE_CHANNEL_SECRET", "")
LINE_CHANNEL_ACCESS_TOKEN = os.environ.get("LINE_CHANNEL_ACCESS_TOKEN", "")
ADMIN_USERNAME = os.environ.get("ADMIN_USERNAME", "")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")
MAX_REQUEST_BYTES = 1024 * 1024
DINING_MINUTES = 90
RESTAURANT_TIMEZONE = datetime.timezone(datetime.timedelta(hours=8))
LINE_REPLY_URL = "https://api.line.me/v2/bot/message/reply"
LINE_PUSH_URL = "https://api.line.me/v2/bot/message/push"
REMINDER_LEAD_SECONDS = 60 * 60
OFFER_HOLD_SECONDS = 10 * 60
SIMULATED_NOW = None
RUNTIME_STATE_LOCK = threading.RLock()
RUNTIME_DATABASE_PATH = None
RESERVATIONS_BY_ID = {}
RESERVATIONS_BY_CONTACT = defaultdict(list)
WAITLIST_QUEUES = {}
WAITLIST_QUEUE_BY_RESERVATION = {}
REMINDER_HEAP = []
TABLES = tuple(
    [f"4人桌-{number}" for number in range(1, 7)]
    + [f"2人桌-{number}" for number in range(1, 7)]
)
FIELD_PATTERNS = {
    "date": r"(?:日期)(?:\s*[：:]\s*|\s+)(.*?)(?=\s*(?:時間|人數|姓名|名字|訂位人|聯絡方式|電話|手機|備註|特殊需求)(?:\s*[：:]|\s+)|$)",
    "time": r"(?:時間)(?:\s*[：:]\s*|\s+)(.*?)(?=\s*(?:日期|人數|姓名|名字|訂位人|聯絡方式|電話|手機|備註|特殊需求)(?:\s*[：:]|\s+)|$)",
    "party_size": r"(?:人數)(?:\s*[：:]\s*|\s+)(.*?)(?=\s*(?:日期|時間|姓名|名字|訂位人|聯絡方式|電話|手機|備註|特殊需求)(?:\s*[：:]|\s+)|$)",
    "name": r"(?:姓名|名字|訂位人)(?:\s*[：:]\s*|\s+)(.*?)(?=\s*(?:日期|時間|人數|聯絡方式|電話|手機|備註|特殊需求)(?:\s*[：:]|\s+)|$)",
    "contact": r"(?:聯絡方式|電話|手機)(?:\s*[：:]\s*|\s+)(.*?)(?=\s*(?:日期|時間|人數|姓名|名字|訂位人|備註|特殊需求)(?:\s*[：:]|\s+)|$)",
    "note": r"(?:備註|特殊需求)(?:\s*[：:]\s*|\s+)(.*?)(?=\s*(?:日期|時間|人數|姓名|名字|訂位人|聯絡方式|電話|手機)(?:\s*[：:]|\s+)|$)",
}
logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))
logger = logging.getLogger("line-restaurant-bot")


def connect_database():
    connection = sqlite3.connect(DATABASE_PATH, timeout=10)
    connection.row_factory = sqlite3.Row
    return connection


@contextmanager
def database_session():
    connection = connect_database()
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def initialize_database():
    os.makedirs(os.path.dirname(os.path.abspath(DATABASE_PATH)), exist_ok=True)
    with database_session() as connection:
        connection.execute(
            """CREATE TABLE IF NOT EXISTS reservations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                line_user_id TEXT NOT NULL,
                reservation_date TEXT NOT NULL,
                reservation_time TEXT NOT NULL,
                party_size INTEGER NOT NULL,
                customer_name TEXT NOT NULL,
                contact TEXT NOT NULL,
                note TEXT NOT NULL DEFAULT '',
                assigned_tables TEXT NOT NULL,
                created_at INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'confirmed',
                estimated_wait_minutes INTEGER NOT NULL DEFAULT 0,
                reservation_number INTEGER,
                waitlist_number INTEGER
            )"""
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS reservation_conversations (
                line_user_id TEXT PRIMARY KEY,
                draft_date TEXT NOT NULL DEFAULT '',
                draft_time TEXT NOT NULL DEFAULT '',
                draft_party_size TEXT NOT NULL DEFAULT '',
                draft_name TEXT NOT NULL DEFAULT '',
                draft_contact TEXT NOT NULL DEFAULT '',
                draft_note TEXT NOT NULL DEFAULT '',
                draft_waitlist_accepted INTEGER NOT NULL DEFAULT 0,
                draft_estimated_wait_minutes INTEGER NOT NULL DEFAULT 0,
                stage TEXT NOT NULL DEFAULT ''
            )"""
        )
        migrations = {
            "reservations": (
                ("status", "TEXT NOT NULL DEFAULT 'confirmed'"),
                ("estimated_wait_minutes", "INTEGER NOT NULL DEFAULT 0"),
                ("offer_expires_at", "INTEGER"),
                ("reservation_number", "INTEGER"),
                ("waitlist_number", "INTEGER"),
            ),
            "reservation_conversations": (
                ("draft_waitlist_accepted", "INTEGER NOT NULL DEFAULT 0"),
                ("draft_estimated_wait_minutes", "INTEGER NOT NULL DEFAULT 0"),
                ("draft_duplicate_accepted", "INTEGER NOT NULL DEFAULT 0"),
            ),
        }
        for table, columns in migrations.items():
            existing_columns = {
                row["name"] for row in connection.execute(f"PRAGMA table_info({table})")
            }
            for column, definition in columns:
                if column not in existing_columns:
                    connection.execute(
                        f"ALTER TABLE {table} ADD COLUMN {column} {definition}"
                    )
        connection.execute(
            """UPDATE reservations SET estimated_wait_minutes = 0
               WHERE status IN ('waiting', 'offered')"""
        )
        connection.execute(
            """UPDATE reservation_conversations
               SET draft_estimated_wait_minutes = 0"""
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS reservation_code_sequences (
                code_type TEXT PRIMARY KEY,
                next_number INTEGER NOT NULL
            )"""
        )
        code_rows = connection.execute(
            """SELECT id, status, reservation_number, waitlist_number
               FROM reservations ORDER BY id"""
        ).fetchall()
        next_numbers = {"reservation": 1, "waitlist": 1}
        for row in code_rows:
            reservation_number = row["reservation_number"]
            waitlist_number = row["waitlist_number"]
            if reservation_number is None and waitlist_number is None:
                is_waitlist = row["status"] in ("waiting", "offered", "expired")
                column = "waitlist_number" if is_waitlist else "reservation_number"
                number = next_numbers["waitlist" if is_waitlist else "reservation"]
                connection.execute(
                    f"UPDATE reservations SET {column} = ? WHERE id = ?",
                    (number, row["id"]),
                )
                if is_waitlist:
                    waitlist_number = number
                else:
                    reservation_number = number
            if reservation_number is not None:
                next_numbers["reservation"] = max(
                    next_numbers["reservation"], reservation_number + 1
                )
            if waitlist_number is not None:
                next_numbers["waitlist"] = max(
                    next_numbers["waitlist"], waitlist_number + 1
                )
        for code_type, next_number in next_numbers.items():
            connection.execute(
                """INSERT INTO reservation_code_sequences (code_type, next_number)
                   VALUES (?, ?)
                   ON CONFLICT(code_type) DO UPDATE SET
                   next_number = MAX(next_number, excluded.next_number)""",
                (code_type, next_number),
            )
        connection.execute(
            "CREATE TABLE IF NOT EXISTS processed_events (event_id TEXT PRIMARY KEY)"
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS reminder_jobs (
                reservation_id INTEGER PRIMARY KEY,
                due_at INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                FOREIGN KEY(reservation_id) REFERENCES reservations(id)
            )"""
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS notification_outbox (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                line_user_id TEXT NOT NULL,
                message TEXT NOT NULL,
                created_at INTEGER NOT NULL,
                sent_at INTEGER
            )"""
        )
        connection.execute("CREATE INDEX IF NOT EXISTS idx_reservations_contact ON reservations(contact)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_reservations_status_date ON reservations(status, reservation_date)")
        connection.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_reservations_reservation_number ON reservations(reservation_number) WHERE reservation_number IS NOT NULL"
        )
        connection.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_reservations_waitlist_number ON reservations(waitlist_number) WHERE waitlist_number IS NOT NULL"
        )
        connection.execute("CREATE INDEX IF NOT EXISTS idx_reminder_jobs_due ON reminder_jobs(status, due_at)")
        future_reservations = connection.execute(
            """SELECT id, reservation_date, reservation_time FROM reservations
               WHERE status = 'confirmed' AND id NOT IN
               (SELECT reservation_id FROM reminder_jobs)"""
        ).fetchall()
        for reservation in future_reservations:
            if reservation_timestamp(
                reservation["reservation_date"], reservation["reservation_time"]
            ) >= now_timestamp():
                schedule_reminder(
                    connection,
                    reservation["id"],
                    reservation["reservation_date"],
                    reservation["reservation_time"],
                )
        rebuild_runtime_structures(connection)


def now_timestamp():
    return int(SIMULATED_NOW if SIMULATED_NOW is not None else time.time())


def restaurant_datetime(timestamp=None):
    timestamp = now_timestamp() if timestamp is None else timestamp
    return datetime.datetime.fromtimestamp(timestamp, RESTAURANT_TIMEZONE)


def reservation_timestamp(reservation_date, reservation_time):
    start, _ = reservation_interval(reservation_date, reservation_time)
    return int(start.replace(tzinfo=RESTAURANT_TIMEZONE).timestamp())


def set_simulated_time(value):
    """Freeze server time at a datetime/string epoch for deterministic tests."""
    global SIMULATED_NOW
    if value is None:
        SIMULATED_NOW = None
    elif isinstance(value, datetime.datetime):
        localized = (
            value.replace(tzinfo=RESTAURANT_TIMEZONE)
            if value.tzinfo is None
            else value
        )
        SIMULATED_NOW = localized.timestamp()
    elif isinstance(value, (int, float)):
        SIMULATED_NOW = float(value)
    else:
        parsed = datetime.datetime.fromisoformat(value)
        localized = (
            parsed.replace(tzinfo=RESTAURANT_TIMEZONE)
            if parsed.tzinfo is None
            else parsed
        )
        SIMULATED_NOW = localized.timestamp()
    return now_timestamp()


def advance_simulated_time(seconds):
    global SIMULATED_NOW
    if SIMULATED_NOW is None:
        SIMULATED_NOW = time.time()
    SIMULATED_NOW += seconds.total_seconds() if isinstance(seconds, datetime.timedelta) else seconds
    return now_timestamp()


def build_reservation_hashes(connection):
    global RESERVATIONS_BY_ID, RESERVATIONS_BY_CONTACT, RUNTIME_DATABASE_PATH
    by_id = {}
    by_contact = defaultdict(list)
    for row in connection.execute("SELECT * FROM reservations"):
        reservation = dict(row)
        by_id[reservation["id"]] = reservation
        by_contact[reservation["contact"]].append(reservation)
    with RUNTIME_STATE_LOCK:
        RESERVATIONS_BY_ID = by_id
        RESERVATIONS_BY_CONTACT = by_contact
        RUNTIME_DATABASE_PATH = os.path.abspath(DATABASE_PATH)
    return RESERVATIONS_BY_ID, RESERVATIONS_BY_CONTACT


def build_waitlist_queues(connection):
    global WAITLIST_QUEUES, WAITLIST_QUEUE_BY_RESERVATION
    queues = defaultdict(deque)
    queue_by_reservation = {}
    rows = connection.execute(
        """SELECT id, reservation_date, reservation_time, party_size
           FROM reservations WHERE status = 'waiting' ORDER BY id"""
    )
    for row in rows:
        key = (row["reservation_date"], row["reservation_time"], waitlist_group(row["party_size"]))
        queues[key].append(row["id"])
        queue_by_reservation[row["id"]] = key
    with RUNTIME_STATE_LOCK:
        WAITLIST_QUEUES = dict(queues)
        WAITLIST_QUEUE_BY_RESERVATION = queue_by_reservation


def rebuild_reminder_heap(connection):
    reminders = [
        (row["due_at"], row["reservation_id"])
        for row in connection.execute(
            "SELECT due_at, reservation_id FROM reminder_jobs WHERE status = 'pending'"
        )
    ]
    heapq.heapify(reminders)
    with RUNTIME_STATE_LOCK:
        REMINDER_HEAP.clear()
        REMINDER_HEAP.extend(reminders)


def rebuild_runtime_structures(connection):
    build_reservation_hashes(connection)
    build_waitlist_queues(connection)
    rebuild_reminder_heap(connection)


def reservation_code(number, prefix="R"):
    return f"{prefix}{int(number):04d}"


def reservation_code_for(reservation):
    if reservation["status"] in ("waiting", "offered", "expired") or (
        reservation["reservation_number"] is None
        and reservation["waitlist_number"] is not None
    ):
        return reservation_code(
            reservation["waitlist_number"] or reservation["id"], "W"
        )
    return reservation_code(
        reservation["reservation_number"] or reservation["id"], "R"
    )


def allocate_code_number(connection, code_type):
    connection.execute(
        """UPDATE reservation_code_sequences
           SET next_number = next_number + 1 WHERE code_type = ?""",
        (code_type,),
    )
    row = connection.execute(
        "SELECT next_number FROM reservation_code_sequences WHERE code_type = ?",
        (code_type,),
    ).fetchone()
    if row is None:
        raise RuntimeError(f"Missing reservation code sequence: {code_type}")
    return row["next_number"] - 1


def add_reservation_to_hashes(reservation):
    with RUNTIME_STATE_LOCK:
        RESERVATIONS_BY_ID[reservation["id"]] = reservation
        contact_rows = RESERVATIONS_BY_CONTACT[reservation["contact"]]
        if not any(row["id"] == reservation["id"] for row in contact_rows):
            contact_rows.append(reservation)


def update_reservation_hash(reservation_id, **updates):
    with RUNTIME_STATE_LOCK:
        reservation = RESERVATIONS_BY_ID.get(reservation_id)
        if reservation:
            reservation.update(updates)


def enqueue_waitlist_reservation(reservation_id, reservation_date, reservation_time, party_size):
    key = (reservation_date, reservation_time, waitlist_group(party_size))
    with RUNTIME_STATE_LOCK:
        queue = WAITLIST_QUEUES.setdefault(key, deque())
        if reservation_id not in queue:
            queue.append(reservation_id)
        WAITLIST_QUEUE_BY_RESERVATION[reservation_id] = key


def remove_waitlist_reservation(reservation_id):
    with RUNTIME_STATE_LOCK:
        key = WAITLIST_QUEUE_BY_RESERVATION.pop(reservation_id, None)
        if key is None:
            return
        queue = WAITLIST_QUEUES.get(key)
        if queue:
            try:
                queue.remove(reservation_id)
            except ValueError:
                return
            if not queue:
                WAITLIST_QUEUES.pop(key, None)


def waitlist_position(reservation_id):
    with RUNTIME_STATE_LOCK:
        key = WAITLIST_QUEUE_BY_RESERVATION.get(reservation_id)
        queue = WAITLIST_QUEUES.get(key, ())
        try:
            return queue.index(reservation_id) + 1
        except ValueError:
            return None


def lookup_reservation(connection, key):
    if RUNTIME_DATABASE_PATH != os.path.abspath(DATABASE_PATH):
        rebuild_runtime_structures(connection)
    normalized_key = str(key).strip()
    code_match = re.fullmatch(r"([RW])(\d+)", normalized_key, flags=re.IGNORECASE)
    if code_match:
        prefix, number = code_match.groups()
        column = "waitlist_number" if prefix.upper() == "W" else "reservation_number"
        return [
            row
            for row in RESERVATIONS_BY_ID.values()
            if row[column] == int(number)
        ]
    id_match = re.fullmatch(r"\d+", normalized_key)
    if id_match:
        reservation = RESERVATIONS_BY_ID.get(int(normalized_key))
        if reservation is not None:
            return [reservation]
    return list(RESERVATIONS_BY_CONTACT.get(normalized_key, ()))


def ensure_runtime_structures(connection):
    if RUNTIME_DATABASE_PATH != os.path.abspath(DATABASE_PATH):
        rebuild_runtime_structures(connection)
    return RESERVATIONS_BY_ID, RESERVATIONS_BY_CONTACT


def enqueue_notification(connection, line_user_id, message):
    connection.execute(
        "INSERT INTO notification_outbox (line_user_id, message, created_at) VALUES (?, ?, ?)",
        (line_user_id, message, now_timestamp()),
    )


def push_to_line(line_user_id, text):
    if not LINE_CHANNEL_ACCESS_TOKEN:
        raise RuntimeError("LINE_CHANNEL_ACCESS_TOKEN is not configured")
    payload = json.dumps(
        {"to": line_user_id, "messages": [{"type": "text", "text": text}]},
        ensure_ascii=False,
    ).encode("utf-8")
    request = Request(
        LINE_PUSH_URL,
        data=payload,
        headers={
            "Authorization": f"Bearer {LINE_CHANNEL_ACCESS_TOKEN}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urlopen(request, timeout=10) as response:
        if response.status >= 300:
            raise RuntimeError(f"LINE push API returned HTTP {response.status}")


def deliver_notifications(connection):
    pending = connection.execute(
        "SELECT id, line_user_id, message FROM notification_outbox WHERE sent_at IS NULL ORDER BY id"
    ).fetchall()
    for row in pending:
        try:
            push_to_line(row["line_user_id"], row["message"])
        except (RuntimeError, HTTPError, URLError):
            logger.exception("Could not deliver LINE push notification %s", row["id"])
            continue
        connection.execute(
            "UPDATE notification_outbox SET sent_at = ? WHERE id = ?",
            (now_timestamp(), row["id"]),
        )


def schedule_reminder(connection, reservation_id, reservation_date, reservation_time):
    due_at = reservation_timestamp(reservation_date, reservation_time) - REMINDER_LEAD_SECONDS
    connection.execute(
        "INSERT OR REPLACE INTO reminder_jobs (reservation_id, due_at, status) VALUES (?, ?, 'pending')",
        (reservation_id, due_at),
    )
    with RUNTIME_STATE_LOCK:
        heapq.heappush(REMINDER_HEAP, (due_at, reservation_id))


def process_due_reminders(connection, current_time=None):
    current_time = now_timestamp() if current_time is None else current_time
    processed = []
    while True:
        with RUNTIME_STATE_LOCK:
            if not REMINDER_HEAP or REMINDER_HEAP[0][0] > current_time:
                break
            due_at, reservation_id = heapq.heappop(REMINDER_HEAP)
        row = connection.execute(
            """SELECT r.* FROM reservations r JOIN reminder_jobs j ON j.reservation_id = r.id
               WHERE r.id = ? AND r.status = 'confirmed' AND j.status = 'pending'
                 AND j.due_at = ?""",
            (reservation_id, due_at),
        ).fetchone()
        if not row:
            continue
        connection.execute(
            "UPDATE reminder_jobs SET status = 'processed' WHERE reservation_id = ? AND status = 'pending'",
            (reservation_id,),
        )
        enqueue_notification(
            connection,
            row["line_user_id"],
            f"用餐提醒：您於 {row['reservation_date']} {row['reservation_time']} 有 {row['party_size']} 人訂位。",
        )
        processed.append(reservation_id)
    return processed


def waitlist_group(party_size):
    return 2 if int(party_size) <= 2 else 4


def promote_waitlist(connection, released_slots=None):
    promoted = []
    with RUNTIME_STATE_LOCK:
        queue_keys = list(WAITLIST_QUEUES)
    if released_slots is not None:
        eligible_keys = set()
        for reservation_date, reservation_time, released_groups in released_slots:
            if not released_groups:
                continue
            released_start, released_end = reservation_interval(
                reservation_date, reservation_time
            )
            for key in queue_keys:
                queue_date, queue_time, group_size = key
                if queue_date != reservation_date or group_size not in released_groups:
                    continue
                queue_start, queue_end = reservation_interval(queue_date, queue_time)
                if queue_start < released_end and queue_end > released_start:
                    eligible_keys.add(key)
        queue_keys = list(eligible_keys)
    queue_keys.sort()
    for queue_key in queue_keys:
        reservation_date, reservation_time, group_size = queue_key
        queue = WAITLIST_QUEUES.get(queue_key)
        while queue:
            reservation_id = queue[0]
            candidate = RESERVATIONS_BY_ID.get(reservation_id)
            if not candidate or candidate["status"] != "waiting":
                remove_waitlist_reservation(reservation_id)
                queue = WAITLIST_QUEUES.get(queue_key)
                continue

            free_tables, _ = available_tables(
                connection, reservation_date, reservation_time
            )
            table_prefix = f"{group_size}人桌-"
            eligible_tables = [
                table for table in (free_tables or ())
                if table.startswith(table_prefix)
            ]
            assigned = choose_tables(eligible_tables, candidate["party_size"])
            if not assigned:
                break

            remove_waitlist_reservation(reservation_id)
            expires_at = now_timestamp() + OFFER_HOLD_SECONDS
            connection.execute(
                """UPDATE reservations SET status = 'offered', assigned_tables = ?,
                   offer_expires_at = ? WHERE id = ? AND status = 'waiting'""",
                (",".join(assigned), expires_at, reservation_id),
            )
            update_reservation_hash(
                reservation_id,
                status="offered",
                assigned_tables=",".join(assigned),
                offer_expires_at=expires_at,
            )
            enqueue_notification(
                connection,
                candidate["line_user_id"],
                f"候補遞補成功！{reservation_date} {reservation_time}，"
                f"{candidate['party_size']} 人已為您保留 10 分鐘。"
                "請回覆「確認」接受，逾時將讓給下一位。",
            )
            promoted.append(reservation_id)
            queue = WAITLIST_QUEUES.get(queue_key)
    return promoted


def expire_waitlist_offers(connection, current_time=None):
    current_time = now_timestamp() if current_time is None else current_time
    expired = connection.execute(
        """SELECT id, line_user_id, reservation_date, reservation_time, assigned_tables
           FROM reservations WHERE status = 'offered' AND offer_expires_at <= ?""",
        (current_time,),
    ).fetchall()
    released_slots = []
    if expired:
        connection.executemany(
            """UPDATE reservations SET status = 'expired', assigned_tables = '',
               offer_expires_at = NULL WHERE id = ?""",
            [(row["id"],) for row in expired],
        )
        for row in expired:
            tables = row["assigned_tables"].split(",") if row["assigned_tables"] else []
            released_groups = {
                2 if table.startswith("2人桌-") else 4
                for table in tables
            }
            update_reservation_hash(
                row["id"],
                status="expired",
                assigned_tables="",
                offer_expires_at=None,
            )
            enqueue_notification(
                connection,
                row["line_user_id"],
                "候補保留已逾時，系統已將機會讓給下一位。",
            )
            released_slots.append(
                (row["reservation_date"], row["reservation_time"], released_groups)
            )
        promote_waitlist(connection, released_slots)
    return [row["id"] for row in expired]


def cancel_reservation(connection, reservation):
    released_tables = (
        reservation.get("assigned_tables", "").split(",")
        if reservation.get("assigned_tables")
        else []
    )
    released_groups = {
        2 if table.startswith("2人桌-") else 4
        for table in released_tables
    }
    connection.execute(
        "UPDATE reservations SET status = 'cancelled', assigned_tables = '', offer_expires_at = NULL WHERE id = ?",
        (reservation["id"],),
    )
    connection.execute(
        "UPDATE reminder_jobs SET status = 'cancelled' WHERE reservation_id = ?",
        (reservation["id"],),
    )
    remove_waitlist_reservation(reservation["id"])
    update_reservation_hash(
        reservation["id"],
        status="cancelled",
        assigned_tables="",
        offer_expires_at=None,
    )
    promoted = promote_waitlist(
        connection,
        [
            (
                reservation["reservation_date"],
                reservation["reservation_time"],
                released_groups,
            )
        ],
    )
    return promoted


def process_scheduled_jobs(connection, current_time=None):
    current_time = now_timestamp() if current_time is None else current_time
    due = process_due_reminders(connection, current_time)
    expired = expire_waitlist_offers(connection, current_time)
    deliver_notifications(connection)
    return {"reminders": due, "expired_offers": expired}


def scheduler_loop(stop_event):
    while not stop_event.wait(5):
        try:
            with database_session() as connection:
                process_scheduled_jobs(connection)
        except Exception:
            logger.exception("Scheduled reservation job failed")


def parse_labeled_fields(text):
    fields = {}
    for field, pattern in FIELD_PATTERNS.items():
        match = re.search(pattern, text, flags=re.IGNORECASE | re.DOTALL)
        if match:
            value = match.group(1).strip(" \t，,。；;、")
            if field == "party_size":
                party_size = re.fullmatch(r"(\d+)\s*(?:人|位)?", value)
                if party_size:
                    value = party_size.group(1)
            elif field == "date":
                value = normalize_reservation_date(value)
            fields[field] = value

    if "date" not in fields:
        date_match = re.search(
            r"(?<![\d/])(\d{1,2})/(\d{1,2})(?!\d)", text
        )
        if date_match:
            fields["date"] = normalize_reservation_date(
                f"{date_match.group(1)}/{date_match.group(2)}"
            )
    if "time" not in fields:
        time_match = re.search(
            r"(?<!\d)(?:[01]?\d|2[0-3]):[0-5]\d(?!\d)", text
        )
        if time_match:
            fields["time"] = time_match.group(0)
    if "party_size" not in fields:
        party_match = re.search(r"(?<!\d)(\d+)\s*(?:人|位)", text)
        if party_match:
            fields["party_size"] = party_match.group(1)
    return fields


def normalize_reservation_date(value):
    value = value.strip()
    full_date = re.fullmatch(
        r"(\d{4})[/-](\d{1,2})[/-](\d{1,2})", value
    )
    if full_date:
        year, month, day = map(int, full_date.groups())
    else:
        short_date = re.fullmatch(r"(\d{1,2})/(\d{1,2})", value)
        if not short_date:
            return value
        year = restaurant_datetime().year
        month, day = map(int, short_date.groups())
    try:
        return datetime.date(year, month, day).isoformat()
    except ValueError:
        return value


def get_conversation(connection, line_user_id):
    row = connection.execute(
        "SELECT * FROM reservation_conversations WHERE line_user_id = ?",
        (line_user_id,),
    ).fetchone()
    if row:
        return dict(row)
    conversation = {"line_user_id": line_user_id, "stage": ""}
    for field in ("date", "time", "party_size", "name", "contact", "note"):
        conversation[f"draft_{field}"] = ""
    conversation["draft_waitlist_accepted"] = 0
    conversation["draft_estimated_wait_minutes"] = 0
    conversation["draft_duplicate_accepted"] = 0
    return conversation


def save_conversation(connection, conversation):
    fields = (
        "date",
        "time",
        "party_size",
        "name",
        "contact",
        "note",
        "waitlist_accepted",
        "estimated_wait_minutes",
        "duplicate_accepted",
    )
    columns = ", ".join(f"draft_{field}" for field in fields)
    values = ", ".join("?" for _ in fields)
    updates = ", ".join(
        f"draft_{field} = excluded.draft_{field}" for field in fields
    )
    connection.execute(
        f"""INSERT INTO reservation_conversations
            (line_user_id, {columns}, stage) VALUES (?, {values}, ?)
            ON CONFLICT(line_user_id) DO UPDATE SET {updates}, stage = excluded.stage""",
        (
            conversation["line_user_id"],
            *(conversation[f"draft_{field}"] for field in fields),
            conversation["stage"],
        ),
    )


def reset_draft(conversation):
    for field in ("date", "time", "party_size", "name", "contact", "note"):
        conversation[f"draft_{field}"] = ""
    conversation["draft_waitlist_accepted"] = 0
    conversation["draft_estimated_wait_minutes"] = 0
    conversation["draft_duplicate_accepted"] = 0
    conversation["stage"] = ""


def validate_field(field, value):
    if field == "date":
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            return "日期格式請使用 YYYY-MM-DD，例如 2026-12-08。"
        try:
            parsed = datetime.date.fromisoformat(value)
        except ValueError:
            return "日期格式請使用 YYYY-MM-DD，例如 2026-12-08。"
        if parsed < restaurant_datetime().date():
            return "不能預訂已過去的日期，請重新輸入日期。"
    elif field == "time":
        if not re.fullmatch(r"(?:[01]?\d|2[0-3]):[0-5]\d", value):
            return "時間格式請使用 24 小時制 HH:MM，例如 12:30。"
    elif field == "party_size":
        if not value.isdigit() or not 1 <= int(value) <= 24:
            return "人數請輸入 1 到 24 的整數。"
    elif field == "name" and not value:
        return "請提供訂位人姓名。"
    elif field == "contact" and not value:
        return "請提供電話或其他聯絡方式。"
    elif field == "contact" and "@" in value and not is_email_address(value):
        return "Email 格式不正確，請重新輸入；若使用電話則不需包含 @。"
    return ""


def is_email_address(value):
    return bool(re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", value))


def send_confirmation_email(
    email_address, customer_name, reservation_date, reservation_time, party_size
):
    smtp_host = os.environ.get("SMTP_HOST", "")
    sender = os.environ.get("SMTP_FROM_EMAIL", "")
    if not smtp_host or not sender:
        raise RuntimeError("SMTP_HOST and SMTP_FROM_EMAIL must be configured")

    username = os.environ.get("SMTP_USERNAME", "")
    password = os.environ.get("SMTP_PASSWORD", "")
    if bool(username) != bool(password):
        raise RuntimeError(
            "SMTP_USERNAME and SMTP_PASSWORD must be configured together"
        )

    message = EmailMessage()
    message["Subject"] = "餐廳訂位確認"
    message["From"] = sender
    message["To"] = email_address
    message.set_content(
        f"{customer_name} 您好：\n\n"
        f"您的訂位已確認：{reservation_date} {reservation_time}，"
        f"{party_size} 人。\n期待您的光臨！"
    )

    port = int(os.environ.get("SMTP_PORT", "587"))
    use_ssl = os.environ.get("SMTP_USE_SSL", "").lower() in ("1", "true", "yes")
    smtp_factory = smtplib.SMTP_SSL if use_ssl else smtplib.SMTP
    options = {"timeout": 10}
    if use_ssl:
        options["context"] = ssl.create_default_context()

    with smtp_factory(smtp_host, port, **options) as smtp:
        if not use_ssl:
            smtp.starttls(context=ssl.create_default_context())
        if username:
            smtp.login(username, password)
        smtp.send_message(message)


def next_prompt(conversation):
    fields = ("date", "time", "party_size", "name", "contact", "note")
    missing = [field for field in fields if not conversation[f"draft_{field}"]]
    if missing:
        field = missing[0]
        conversation["stage"] = field
        prompts = {
            "date": (
                "請提供訂位日期（YYYY-MM-DD，例如 2026-12-08）。"
                "也可以一次傳完整資料，例如：日期 2026-12-08 時間 12:30 "
                "人數 2 位 姓名 王小明 電話 0912345678 特殊需求 無。"
            ),
            "time": "請提供訂位時間（24 小時制 HH:MM，例如 12:30）。營業時間為 11:30–14:30、17:00–20:00。",
            "party_size": "請問用餐人數？（1–24 人）",
            "name": "請提供訂位人姓名。",
            "contact": "請提供聯絡電話或 Email（提供 Email 才能收到訂位確認信）。",
            "note": "有特殊需求或備註嗎？若沒有請回覆「無」。",
        }
        return prompts[field]

    conversation["stage"] = "confirm"
    confirmation = (
        "請確認訂位資料：\n"
        f"日期：{conversation['draft_date']}\n"
        f"時間：{conversation['draft_time']}\n"
        f"人數：{conversation['draft_party_size']} 人\n"
        f"姓名：{conversation['draft_name']}\n"
        f"聯絡方式：{conversation['draft_contact']}\n"
        f"備註：{conversation['draft_note'] or '無'}\n\n"
        "回覆「確認」送出，或回覆「取消」放棄。"
    )
    if conversation["draft_waitlist_accepted"]:
        confirmation = (
            "目前該時段沒有空桌。請確認是否登記候補：\n"
            + confirmation.split("請確認訂位資料：\n", 1)[1]
        )
        confirmation = confirmation.replace(
            "回覆「確認」送出，或回覆「取消」放棄。",
            "回覆「確認」登記候補，或回覆「取消」放棄。",
        )
    return confirmation


def reservation_interval(reservation_date, reservation_time):
    start = datetime.datetime.combine(
        datetime.date.fromisoformat(reservation_date),
        datetime.time.fromisoformat(reservation_time),
    )
    return start, start + datetime.timedelta(minutes=DINING_MINUTES)


def opening_window(start, end):
    windows = (
        (datetime.time(11, 30), datetime.time(14, 30)),
        (datetime.time(17, 0), datetime.time(20, 0)),
    )
    return any(
        start.time() >= opening
        and end.time() <= closing
        and start.time()
        <= (
            datetime.datetime.combine(start.date(), closing)
            - datetime.timedelta(minutes=20)
        ).time()
        for opening, closing in windows
    )


def available_tables(connection, reservation_date, reservation_time):
    requested_start, requested_end = reservation_interval(
        reservation_date, reservation_time
    )
    if not opening_window(requested_start, requested_end):
        return None, 0

    occupied = set()
    overlapping_groups = 0
    rows = connection.execute(
        """SELECT reservation_time, assigned_tables FROM reservations
           WHERE reservation_date = ? AND status IN ('confirmed', 'offered')""",
        (reservation_date,),
    ).fetchall()
    for row in rows:
        existing_start, existing_end = reservation_interval(
            reservation_date, row["reservation_time"]
        )
        if existing_start < requested_end and existing_end > requested_start:
            occupied.update(row["assigned_tables"].split(","))
            overlapping_groups += 1

    free = [table for table in TABLES if table not in occupied]
    return free, overlapping_groups


def choose_tables(free_tables, party_size):
    candidates = []
    if party_size <= 2:
        eligible_tables = [
            table for table in free_tables if table.startswith("2人桌-")
        ]
    elif party_size <= 4:
        eligible_tables = [
            table for table in free_tables if table.startswith("4人桌-")
        ]
    else:
        eligible_tables = list(free_tables)
    for count in range(1, len(eligible_tables) + 1):
        for selection in itertools.combinations(eligible_tables, count):
            seats = sum(4 if table.startswith("4人桌") else 2 for table in selection)
            if seats >= party_size:
                candidates.append((count, seats - party_size, selection))
        if candidates:
            break
    if not candidates:
        return None
    return min(candidates, key=lambda candidate: (candidate[0], candidate[1]))[2]


def create_reservation(connection, line_user_id, conversation):
    reservation_date = conversation["draft_date"]
    reservation_time = conversation["draft_time"]
    free_tables, _ = available_tables(
        connection, reservation_date, reservation_time
    )
    if free_tables is None:
        conversation["draft_time"] = ""
        conversation["stage"] = "time"
        save_conversation(connection, conversation)
        return (
            "這個時間不在營業時段，或無法保留 90 分鐘用餐時間並距打烊至少 20 分鐘。"
            "請直接輸入其他時間；可選 11:30–13:00 或 17:00–18:30。"
        )

    assigned = choose_tables(free_tables, int(conversation["draft_party_size"]))
    if not assigned:
        if not conversation["draft_waitlist_accepted"]:
            conversation["draft_estimated_wait_minutes"] = 0
            conversation["stage"] = "waitlist"
            save_conversation(connection, conversation)
            return (
                f"目前 {reservation_time} 沒有適合的空桌。\n"
                "願意登記候補嗎？回覆「願意」登記，或回覆「取消」放棄訂位。"
            )
        status = "waiting"
        assigned = ()
        wait_minutes = 0
    else:
        status = "confirmed"
        wait_minutes = 0

    code_number = allocate_code_number(
        connection, "waitlist" if status == "waiting" else "reservation"
    )
    reservation_number = code_number if status == "confirmed" else None
    waitlist_number = code_number if status == "waiting" else None
    connection.execute(
        """INSERT INTO reservations
           (line_user_id, reservation_date, reservation_time, party_size,
            customer_name, contact, note, assigned_tables, created_at, status,
            estimated_wait_minutes, reservation_number, waitlist_number)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            line_user_id,
            reservation_date,
            reservation_time,
            int(conversation["draft_party_size"]),
            conversation["draft_name"],
            conversation["draft_contact"],
            conversation["draft_note"],
            ",".join(assigned),
            now_timestamp(),
            status,
            wait_minutes,
            reservation_number,
            waitlist_number,
        ),
    )
    reservation_id = connection.execute("SELECT last_insert_rowid()").fetchone()[0]
    stored_reservation = dict(
        connection.execute(
            "SELECT * FROM reservations WHERE id = ?", (reservation_id,)
        ).fetchone()
    )
    add_reservation_to_hashes(stored_reservation)
    if status == "confirmed":
        schedule_reminder(
            connection, reservation_id, reservation_date, reservation_time
        )
    else:
        enqueue_waitlist_reservation(
            reservation_id,
            reservation_date,
            reservation_time,
            party_size=int(conversation["draft_party_size"]),
        )
    party_size = int(conversation["draft_party_size"])
    customer_name = conversation["draft_name"]
    customer_contact = conversation["draft_contact"]
    reset_draft(conversation)
    save_conversation(connection, conversation)
    if status == "waiting":
        position = waitlist_position(reservation_id)
        return (
            f"已登記候補：{reservation_date} {reservation_time}，{party_size} 人。"
            f"候補編號 {reservation_code(code_number, 'W')}，目前第 {position} 位。"
            "餐廳會在有空桌時依序通知候補顧客。"
        )
    response = (
        f"訂位成功！編號 {reservation_code(code_number)}，"
        f"{reservation_date} {reservation_time}，{party_size} 人。"
    )
    if is_email_address(customer_contact):
        try:
            send_confirmation_email(
                customer_contact,
                customer_name,
                reservation_date,
                reservation_time,
                party_size,
            )
        except (OSError, RuntimeError, ValueError, smtplib.SMTPException):
            logger.exception("Could not send reservation confirmation email")
            response += " Email 確認信寄送失敗，但訂位已保留，請聯絡餐廳確認。"
        else:
            response += " 訂位確認信已寄至您提供的 Email。"
    return response


def process_text(connection, line_user_id, text):
    message = text.strip()
    conversation = get_conversation(connection, line_user_id)

    cancel_match = re.fullmatch(
        r"取消(?:編號|訂位編號)?\s*#?([RW]?\d+)", message, flags=re.IGNORECASE
    )
    if cancel_match:
        matches = lookup_reservation(connection, cancel_match.group(1))
        reservation = next(
            (
                row for row in matches
                if row["line_user_id"] == line_user_id
                and row["status"] in ("confirmed", "waiting", "offered")
            ),
            None,
        )
        if not reservation:
            return "找不到可取消的訂位，請確認訂位編號。"
        code = reservation_code_for(reservation)
        cancel_reservation(connection, reservation)
        return (
            f"訂位編號 {code} 已取消；"
            "如有候補，系統已通知下一位。"
        )

    lookup_match = re.fullmatch(r"(?:查詢|查訂位|訂位查詢)\s*#?([\w+\-]+)", message)
    if lookup_match:
        matches = lookup_reservation(connection, lookup_match.group(1))
        matches = [row for row in matches if row["line_user_id"] == line_user_id]
        if not matches:
            return "查無符合的訂位。可使用「查詢 訂位編號」或「查詢 電話」。"
        results = []
        for row in matches:
            if row["status"] == "waiting":
                code = reservation_code_for(row)
                position = waitlist_position(row["id"])
                status = f"候補第 {position} 位" if position else "候補資料待更新"
            elif row["status"] == "offered":
                code = reservation_code_for(row)
                status = "候補保留中，請回覆「確認」或「放棄」"
            else:
                code = reservation_code_for(row)
                status = row["status"]
            results.append(
                f"編號 {code}｜{row['reservation_date']} {row['reservation_time']}｜"
                f"{row['party_size']} 人｜{row['customer_name']}｜{status}"
            )
        return "查詢結果：\n" + "\n".join(results)

    if message in ("確認", "接受"):
        offered = connection.execute(
            "SELECT * FROM reservations WHERE line_user_id = ? AND status = 'offered' ORDER BY id LIMIT 1",
            (line_user_id,),
        ).fetchone()
        if offered:
            if offered["offer_expires_at"] <= now_timestamp():
                expire_waitlist_offers(connection)
                return "候補保留已逾時，系統已將機會讓給下一位。"
            reservation_number = allocate_code_number(connection, "reservation")
            connection.execute(
                """UPDATE reservations SET status = 'confirmed',
                   offer_expires_at = NULL, reservation_number = ?,
                   waitlist_number = NULL WHERE id = ?""",
                (reservation_number, offered["id"]),
            )
            update_reservation_hash(
                offered["id"],
                status="confirmed",
                offer_expires_at=None,
                reservation_number=reservation_number,
                waitlist_number=None,
            )
            schedule_reminder(
                connection, offered["id"], offered["reservation_date"], offered["reservation_time"]
            )
            response = (
                f"已確認遞補成功！訂位編號 {reservation_code(reservation_number)}，"
                f"{offered['reservation_date']} {offered['reservation_time']}。"
            )
            if is_email_address(offered["contact"]):
                try:
                    send_confirmation_email(
                        offered["contact"],
                        offered["customer_name"],
                        offered["reservation_date"],
                        offered["reservation_time"],
                        offered["party_size"],
                    )
                except (OSError, RuntimeError, ValueError, smtplib.SMTPException):
                    logger.exception("Could not send waitlist confirmation email")
                    response += " Email 確認信寄送失敗，請聯絡餐廳確認。"
                else:
                    response += " 訂位確認信已寄至您提供的 Email。"
            return response

    if message in ("放棄", "放棄候補"):
        offered = connection.execute(
            """SELECT * FROM reservations WHERE line_user_id = ?
               AND status = 'offered' ORDER BY id LIMIT 1""",
            (line_user_id,),
        ).fetchone()
        if offered:
            released_tables = offered["assigned_tables"].split(",")
            released_groups = {
                2 if table.startswith("2人桌-") else 4
                for table in released_tables
            }
            connection.execute(
                """UPDATE reservations SET status = 'expired', assigned_tables = '',
                   offer_expires_at = NULL WHERE id = ?""",
                (offered["id"],),
            )
            update_reservation_hash(
                offered["id"],
                status="expired",
                assigned_tables="",
                offer_expires_at=None,
            )
            enqueue_notification(
                connection,
                line_user_id,
                "已取消候補保留，系統將通知下一位候補。",
            )
            promote_waitlist(
                connection,
                [
                    (
                        offered["reservation_date"],
                        offered["reservation_time"],
                        released_groups,
                    )
                ],
            )
            return "已放棄這次候補保留，系統會通知下一位候補。"

    if message in ("取消", "取消訂位"):
        reset_draft(conversation)
        save_conversation(connection, conversation)
        return "已取消，沒有送出訂位。"

    if conversation["stage"] == "duplicate":
        if message in ("確認", "是", "繼續"):
            conversation["draft_duplicate_accepted"] = 1
            conversation["stage"] = ""
            if all(
                conversation[f"draft_{field}"]
                for field in ("date", "time", "party_size", "name", "contact", "note")
            ):
                return create_reservation(connection, line_user_id, conversation)
            response = next_prompt(conversation)
            save_conversation(connection, conversation)
            return response
        if message in ("否", "不是"):
            reset_draft(conversation)
            save_conversation(connection, conversation)
            return "已放棄這筆訂位，原有訂位不受影響。"
        return "您在同一天有時間重疊的訂位。若仍要繼續，請回覆「確認」；回覆「否」放棄。"

    if message in ("訂位", "我要訂位", "開始訂位"):
        reset_draft(conversation)
        conversation["stage"] = "date"
        save_conversation(connection, conversation)
        return next_prompt(conversation)

    if message == "我的訂位":
        rows = connection.execute(
            """SELECT id, reservation_date, reservation_time, party_size,
                      customer_name, status, estimated_wait_minutes,
                      reservation_number, waitlist_number
               FROM reservations WHERE line_user_id = ?
               ORDER BY reservation_date, reservation_time LIMIT 10""",
            (line_user_id,),
        ).fetchall()
        if not rows:
            return "目前沒有您的訂位紀錄。傳送「訂位」即可開始預約。"
        return "您的訂位：\n" + "\n".join(
            f"編號 {reservation_code_for(row)}｜"
            f"{row['reservation_date']} {row['reservation_time']}｜"
            f"{row['party_size']} 人｜{row['customer_name']}｜"
            + (
                f"候補第 {waitlist_position(row['id'])} 位"
                if row["status"] == "waiting"
                else "候補待確認"
                if row["status"] == "offered"
                else "已確認"
            )
            for row in rows
        )

    if conversation["stage"] == "waitlist":
        if message in ("願意", "願意等", "候補", "接受"):
            conversation["draft_waitlist_accepted"] = 1
            conversation["stage"] = ""
            response = next_prompt(conversation)
            save_conversation(connection, conversation)
            return response
        return "請回覆「願意」登記候補，或回覆「取消」放棄訂位。"

    start_command = re.match(r"^(?:訂位|我要訂位)\s+(.+)$", message)
    if start_command:
        reset_draft(conversation)
        conversation["stage"] = "date"
        details = start_command.group(1)
    else:
        details = message

    if message in ("確認", "送出") and conversation["stage"] == "confirm":
        error = validate_field("date", conversation["draft_date"])
        if not error:
            error = validate_field("time", conversation["draft_time"])
        if error:
            return error
        return create_reservation(connection, line_user_id, conversation)

    if conversation["stage"] not in (
        "date", "time", "party_size", "name", "contact", "note", "confirm"
    ):
        return (
            "歡迎使用餐廳訂位服務！傳送「訂位」開始預約、「我的訂位」查看紀錄，"
            "或輸入「查詢 編號/電話」查詢、「取消 編號」取消訂位。"
        )

    if not start_command and conversation["stage"] == "confirm":
        return "請回覆「確認」送出訂位，或回覆「取消」放棄。"

    fields = parse_labeled_fields(details)
    if fields:
        updates = fields
    else:
        updates = {conversation["stage"]: message}

    for field, value in updates.items():
        if field == "note" and value in ("無", "沒有", "不用"):
            conversation["draft_note"] = "無"
            continue
        error = validate_field(field, value)
        if error:
            save_conversation(connection, conversation)
            return error
        conversation[f"draft_{field}"] = value

    if (
        "time" in updates
        and conversation["draft_date"]
        and conversation["draft_time"]
    ):
        start, end = reservation_interval(
            conversation["draft_date"], conversation["draft_time"]
        )
        if not opening_window(start, end):
            conversation["draft_time"] = ""
            conversation["stage"] = "time"
            save_conversation(connection, conversation)
            return (
                "這個時間不在營業時段，或無法保留 90 分鐘用餐時間並距打烊至少 20 分鐘。"
                "請重新輸入時間；可選 11:30–13:00 或 17:00–18:30。"
            )

    if (
        ({"time", "party_size", "contact"} & set(updates))
        and conversation["draft_date"]
        and conversation["draft_time"]
        and conversation["draft_party_size"]
    ):
        free_tables, _ = available_tables(
            connection,
            conversation["draft_date"],
            conversation["draft_time"],
        )
        if free_tables is None:
            conversation["draft_time"] = ""
            conversation["stage"] = "time"
            save_conversation(connection, conversation)
            return "這個時間不在營業時段，或無法保留 90 分鐘用餐時間並距打烊至少 20 分鐘，請重新輸入。"
        if (
            conversation["draft_contact"]
            and not conversation["draft_duplicate_accepted"]
        ):
            new_start, new_end = reservation_interval(
                conversation["draft_date"], conversation["draft_time"]
            )
            _, contacts = ensure_runtime_structures(connection)
            for existing in contacts.get(conversation["draft_contact"], []):
                if (
                    existing["reservation_date"] != conversation["draft_date"]
                    or existing["status"] not in ("confirmed", "offered", "waiting")
                ):
                    continue
                existing_start, existing_end = reservation_interval(
                    existing["reservation_date"], existing["reservation_time"]
                )
                if new_start < existing_end and existing_start < new_end:
                    conversation["stage"] = "duplicate"
                    save_conversation(connection, conversation)
                    return (
                        f"您已有訂位編號 {reservation_code_for(existing)}，"
                        "同一天時間重疊。"
                        "仍要建立另一筆訂位嗎？回覆「確認」繼續，或「否」放棄。"
                    )
        if not choose_tables(free_tables, int(conversation["draft_party_size"])):
            conversation["draft_waitlist_accepted"] = 0
            conversation["draft_estimated_wait_minutes"] = 0
            conversation["stage"] = "waitlist"
            save_conversation(connection, conversation)
            return (
                f"目前 {conversation['draft_time']} 沒有適合的空桌。\n"
                "願意登記候補嗎？回覆「願意」登記，或回覆「取消」放棄訂位。"
            )

    response = next_prompt(conversation)
    save_conversation(connection, conversation)
    return response


def verify_signature(body, signature):
    if not LINE_CHANNEL_SECRET or not signature:
        return False
    digest = hmac.new(
        LINE_CHANNEL_SECRET.encode("utf-8"), body, hashlib.sha256
    ).digest()
    expected = base64.b64encode(digest).decode("ascii")
    return hmac.compare_digest(expected, signature)


def reply_to_line(reply_token, text):
    if not LINE_CHANNEL_ACCESS_TOKEN:
        raise RuntimeError("LINE_CHANNEL_ACCESS_TOKEN is not configured")
    payload = json.dumps(
        {"replyToken": reply_token, "messages": [{"type": "text", "text": text}]},
        ensure_ascii=False,
    ).encode("utf-8")
    request = Request(
        LINE_REPLY_URL,
        data=payload,
        headers={
            "Authorization": f"Bearer {LINE_CHANNEL_ACCESS_TOKEN}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urlopen(request, timeout=10) as response:
            if response.status >= 300:
                raise RuntimeError(f"LINE reply API returned HTTP {response.status}")
    except HTTPError as error:
        raise RuntimeError(f"LINE reply API returned HTTP {error.code}") from error
    except URLError as error:
        raise RuntimeError("Could not reach the LINE reply API") from error


def admin_authorized(headers):
    if not ADMIN_USERNAME or not ADMIN_PASSWORD:
        return False
    value = headers.get("Authorization", "")
    if not value.startswith("Basic "):
        return False
    try:
        username, password = base64.b64decode(value[6:], validate=True).decode(
            "utf-8"
        ).split(":", 1)
    except (ValueError, UnicodeDecodeError):
        return False
    return hmac.compare_digest(username, ADMIN_USERNAME) and hmac.compare_digest(
        password, ADMIN_PASSWORD
    )


def get_admin_data(reservation_date):
    with database_session() as connection:
        rows = connection.execute(
            """SELECT id, reservation_date, reservation_time, party_size,
                      customer_name, contact, note, assigned_tables, status,
                      estimated_wait_minutes, offer_expires_at
               FROM reservations WHERE reservation_date = ?
               ORDER BY reservation_time, id""",
            (reservation_date,),
        ).fetchall()
        notification_rows = connection.execute(
            """SELECT message, created_at, sent_at FROM notification_outbox
               ORDER BY id DESC LIMIT 100"""
        ).fetchall()
        reservation_times = {
            "11:30", "12:00", "13:00", "17:00", "18:00", "18:30"
        }
        reservation_times.update(row["reservation_time"] for row in rows)
        table_usage = []
        for reservation_time in sorted(reservation_times):
            free_tables, _ = available_tables(
                connection, reservation_date, reservation_time
            )
            if free_tables is None:
                continue
            table_usage.append(
                {
                    "time": reservation_time,
                    "two_person_tables_used": 6
                    - sum(table.startswith("2人桌-") for table in free_tables),
                    "two_person_tables_total": 6,
                    "four_person_tables_used": 6
                    - sum(table.startswith("4人桌-") for table in free_tables),
                    "four_person_tables_total": 6,
                }
            )
    reservations = [dict(row) for row in rows]
    waitlists = []
    with RUNTIME_STATE_LOCK:
        queue_items = sorted(
            (key, tuple(queue))
            for key, queue in WAITLIST_QUEUES.items()
            if key[0] == reservation_date
        )
    for (_, queue_time, group_size), reservation_ids in queue_items:
        for position, reservation_id in enumerate(reservation_ids, start=1):
            candidate = RESERVATIONS_BY_ID.get(reservation_id)
            if candidate and candidate["status"] == "waiting":
                waitlists.append(
                    {
                        "code": reservation_code_for(candidate),
                        "time": queue_time,
                        "table_size": group_size,
                        "position": position,
                        "customer_name": candidate["customer_name"],
                        "party_size": candidate["party_size"],
                    }
                )
    current_time = restaurant_datetime()
    return {
        "date": reservation_date,
        "simulated_time": current_time.isoformat(timespec="minutes"),
        "simulation_enabled": SIMULATED_NOW is not None,
        "total_people": sum(
            row["party_size"] for row in reservations if row["status"] == "confirmed"
        ),
        "reservation_count": sum(
            1 for row in reservations if row["status"] == "confirmed"
        ),
        "waiting_people": sum(
            row["party_size"] for row in reservations if row["status"] == "waiting"
        ),
        "waiting_count": sum(
            1 for row in reservations if row["status"] == "waiting"
        ),
        "offered_count": sum(
            1 for row in reservations if row["status"] == "offered"
        ),
        "reservations": reservations,
        "waitlists": waitlists,
        "table_usage": table_usage,
        "notifications": [dict(row) for row in notification_rows],
    }


def admin_origin_allowed(origin):
    allowed_origins = {
        value.strip().rstrip("/")
        for value in os.environ.get("ADMIN_ALLOWED_ORIGINS", "").split(",")
        if value.strip()
    }
    return origin.rstrip("/") in allowed_origins if origin else False


class WebhookHandler(BaseHTTPRequestHandler):
    def add_admin_cors_headers(self):
        origin = self.headers.get("Origin", "")
        if not admin_origin_allowed(origin):
            return False
        self.send_header("Access-Control-Allow-Origin", origin)
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
        self.send_header("Access-Control-Max-Age", "600")
        self.send_header("Vary", "Origin")
        return True

    def do_OPTIONS(self):
        if urlparse(self.path).path not in (
            "/api/reservations",
            "/api/simulated-time",
        ):
            self.send_error(404)
            return
        origin = self.headers.get("Origin", "")
        if not admin_origin_allowed(origin):
            self.send_error(403)
            return
        self.send_response(204)
        self.add_admin_cors_headers()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/health":
            self.respond(200, b"ok", "text/plain; charset=utf-8")
            return
        if parsed.path in ("/", "/index.html"):
            self.serve_file("index.html")
            return
        if parsed.path in (
            "/admin",
            "/admin.html",
            "/api/reservations",
            "/api/simulated-time",
        ):
            if not admin_authorized(self.headers):
                self.send_response(401)
                self.send_header("WWW-Authenticate", 'Basic realm="Restaurant admin"')
                if parsed.path.startswith("/api/"):
                    self.add_admin_cors_headers()
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if parsed.path == "/api/simulated-time":
                self.respond_json(
                    200,
                    {
                        "simulated_time": restaurant_datetime().isoformat(
                            timespec="minutes"
                        ),
                        "simulation_enabled": SIMULATED_NOW is not None,
                    },
                )
                return
            if parsed.path == "/api/reservations":
                date_value = parse_qs(parsed.query).get(
                    "date", [restaurant_datetime().date().isoformat()]
                )[0]
                try:
                    datetime.date.fromisoformat(date_value)
                except ValueError:
                    self.respond_json(400, {"error": "date must use YYYY-MM-DD"})
                    return
                self.respond_json(200, get_admin_data(date_value))
                return
            self.serve_file("admin.html")
            return
        self.send_error(404)

    def do_POST(self):
        if self.path == "/api/simulated-time":
            if not admin_authorized(self.headers):
                self.send_response(401)
                self.send_header("WWW-Authenticate", 'Basic realm="Restaurant admin"')
                self.add_admin_cors_headers()
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self.send_error(400)
                return
            if length <= 0 or length > MAX_REQUEST_BYTES:
                self.send_error(413 if length > MAX_REQUEST_BYTES else 400)
                return
            try:
                payload = json.loads(self.rfile.read(length))
                simulated_time = payload.get("datetime")
                if simulated_time is not None:
                    datetime.datetime.fromisoformat(simulated_time)
            except (json.JSONDecodeError, AttributeError, TypeError, ValueError):
                self.respond_json(
                    400,
                    {"error": "datetime must be an ISO datetime or null"},
                )
                return
            set_simulated_time(simulated_time)
            with database_session() as connection:
                process_scheduled_jobs(connection)
            self.respond_json(
                200,
                {
                    "simulated_time": restaurant_datetime().isoformat(
                        timespec="minutes"
                    ),
                    "simulation_enabled": SIMULATED_NOW is not None,
                },
            )
            return

        if self.path != "/callback":
            self.send_error(404)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self.send_error(400)
            return
        if length <= 0 or length > MAX_REQUEST_BYTES:
            self.send_error(413 if length > MAX_REQUEST_BYTES else 400)
            return

        body = self.rfile.read(length)
        if not verify_signature(body, self.headers.get("x-line-signature", "")):
            self.send_error(401)
            return

        try:
            payload = json.loads(body)
            for event in payload.get("events", []):
                self.handle_event(event)
        except (json.JSONDecodeError, KeyError, TypeError, ValueError):
            logger.exception("Invalid LINE webhook payload")
            self.send_error(400)
            return
        except Exception:
            logger.exception("Failed to process LINE webhook event")
            self.send_error(500)
            return
        self.respond(200, b"ok", "text/plain; charset=utf-8")

    def handle_event(self, event):
        if event.get("type") != "message" or event.get("message", {}).get("type") != "text":
            return
        reply_token = event.get("replyToken")
        line_user_id = event.get("source", {}).get("userId")
        if not reply_token:
            return
        if not line_user_id:
            reply_to_line(reply_token, "請先將我加入好友，再使用餐廳訂位服務。")
            return

        event_id = event.get("webhookEventId")
        with database_session() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if event_id:
                try:
                    connection.execute(
                        "INSERT INTO processed_events (event_id) VALUES (?)",
                        (event_id,),
                    )
                except sqlite3.IntegrityError:
                    return
            response_text = process_text(
                connection, line_user_id, event["message"]["text"]
            )
        reply_to_line(reply_token, response_text)

    def serve_file(self, filename):
        path = os.path.join(os.path.dirname(__file__), filename)
        try:
            with open(path, "rb") as file:
                content = file.read()
        except OSError:
            logger.exception("Could not read web file %s", filename)
            self.send_error(500)
            return
        self.respond(200, content, "text/html; charset=utf-8")

    def respond_json(self, status, data):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.respond(status, body, "application/json; charset=utf-8")

    def respond(self, status, body, content_type):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        if urlparse(self.path).path in (
            "/api/reservations",
            "/api/simulated-time",
        ):
            self.add_admin_cors_headers()
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format_string, *args):
        logger.info("%s - %s", self.address_string(), format_string % args)


def main():
    initialize_database()
    scheduler_stop = threading.Event()
    scheduler = threading.Thread(
        target=scheduler_loop, args=(scheduler_stop,), name="reservation-scheduler", daemon=True
    )
    scheduler.start()
    port = int(os.environ.get("PORT", "8080"))
    server = ThreadingHTTPServer(("0.0.0.0", port), WebhookHandler)
    logger.info("LINE restaurant bot listening on port %s", port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logger.info("Shutting down")
    finally:
        scheduler_stop.set()
        server.server_close()


if __name__ == "__main__":
    main()