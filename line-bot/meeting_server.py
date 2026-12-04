import base64
import datetime
import hashlib
import hmac
import json
import logging
import os
import re
import sqlite3
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen


DATABASE_PATH = os.environ.get(
    "DATABASE_PATH", os.path.join(os.path.dirname(__file__), "meetings.db")
)
LINE_CHANNEL_SECRET = os.environ.get("LINE_CHANNEL_SECRET", "")
LINE_CHANNEL_ACCESS_TOKEN = os.environ.get("LINE_CHANNEL_ACCESS_TOKEN", "")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")
GEMINI_API_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
MAX_REQUEST_BYTES = 1024 * 1024
LINE_REPLY_URL = "https://api.line.me/v2/bot/message/reply"
TAIPEI = datetime.timezone(datetime.timedelta(hours=8), "Asia/Taipei")
AI_RESPONSE_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "intent": {
            "type": "STRING",
            "enum": ["create", "query", "cancel", "confirm", "other"],
        },
        "name": {"type": "STRING"},
        "date_expression": {"type": "STRING"},
        "time": {"type": "STRING"},
        "location": {"type": "STRING"},
        "weekday_missing": {"type": "BOOLEAN"},
        "reply": {"type": "STRING"},
    },
    "required": [
        "intent",
        "name",
        "date_expression",
        "time",
        "location",
        "weekday_missing",
        "reply",
    ],
}

logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))
logger = logging.getLogger("line-meeting-bot")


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
            """CREATE TABLE IF NOT EXISTS meetings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                owner_id TEXT NOT NULL,
                name TEXT NOT NULL,
                meeting_time TEXT NOT NULL,
                location TEXT NOT NULL,
                created_at INTEGER NOT NULL
            )"""
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS conversations (
                owner_id TEXT PRIMARY KEY,
                draft_name TEXT NOT NULL DEFAULT '',
                draft_time TEXT NOT NULL DEFAULT '',
                draft_location TEXT NOT NULL DEFAULT '',
                draft_date_expression TEXT NOT NULL DEFAULT '',
                draft_time_expression TEXT NOT NULL DEFAULT '',
                stage TEXT NOT NULL DEFAULT ''
            )"""
        )
        columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(conversations)")
        }
        for column in ("draft_date_expression", "draft_time_expression"):
            if column not in columns:
                connection.execute(
                    f"ALTER TABLE conversations ADD COLUMN {column} TEXT NOT NULL DEFAULT ''"
                )
        connection.execute(
            "CREATE TABLE IF NOT EXISTS processed_events (event_id TEXT PRIMARY KEY)"
        )

class GeminiAPIError(RuntimeError):
    pass


def local_today():
    return datetime.datetime.now(TAIPEI).date()


def analyze_message(text, conversation, today):
    if not GEMINI_API_KEY:
        raise GeminiAPIError("GEMINI_API_KEY is not configured")

    system_instruction = (
        "你是 LINE 會議助理的資訊解析器，必須將使用者訊息轉成指定 JSON，不要輸出 JSON 以外內容。"
        "用繁體中文。只抽取或合理整理使用者明確表達的資訊，不要捏造日期、時間、地點或會議內容。"
        "intent：create 表示新增會議；query 表示查詢行程；cancel 表示取消目前草稿；"
        "confirm 表示確認儲存；other 表示一般訊息。若目前有未完成草稿，使用者的簡短回覆通常是在補充草稿，intent 設為 create。"
        "會議名稱若未直接命名，可依討論目的整理成簡短名稱，例如「跟教授討論專題」整理為「專題討論」。"
        "date_expression 請保留日期語意，例如「明天」、「下週二」、「2026年12月8日」；"
        "若使用者說「下週下午三點」但沒有星期幾，date_expression 設為「下週」且 weekday_missing=true，"
        "不可自行猜星期。只說星期幾時，結合草稿的日期範圍補完整。"
        "時間請轉成 24 小時 HH:MM；無法判斷或沒有提到就留空。"
        "查詢時，date_expression 表示查詢範圍，例如「下週」、「明天」；"
        "「下週有什麼會議」是整週查詢，不需要追問星期幾。"
        "其他訊息請在 reply 中用簡短、自然的繁體中文回答，並引導使用者可記錄或查詢會議。"
    )
    context = {
        "today_taipei": today.isoformat(),
        "current_draft": {
            "name": conversation.get("draft_name", ""),
            "date_expression": conversation.get("draft_date_expression", ""),
            "time_expression": conversation.get("draft_time_expression", ""),
            "location": conversation.get("draft_location", ""),
            "stage": conversation.get("stage", ""),
        },
        "user_message": text,
    }
    payload = {
        "systemInstruction": {"parts": [{"text": system_instruction}]},
        "contents": [{"role": "user", "parts": [{"text": json.dumps(context, ensure_ascii=False)}]}],
        "generationConfig": {
            "temperature": 0.1,
            "responseMimeType": "application/json",
            "responseSchema": AI_RESPONSE_SCHEMA,
        },
    }
    model = quote(GEMINI_MODEL, safe="")
    request = Request(
        GEMINI_API_URL.format(model=model),
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "x-goog-api-key": GEMINI_API_KEY,
        },
        method="POST",
    )
    try:
        with urlopen(request, timeout=20) as response:
            result = json.loads(response.read().decode("utf-8"))
    except HTTPError as error:
        raise GeminiAPIError(f"Gemini API returned HTTP {error.code}") from error
    except URLError as error:
        raise GeminiAPIError("Could not reach the Gemini API") from error
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise GeminiAPIError("Gemini API returned invalid JSON") from error

    try:
        response_text = result["candidates"][0]["content"]["parts"][0]["text"]
        extracted = json.loads(response_text)
    except (KeyError, IndexError, TypeError, json.JSONDecodeError) as error:
        raise GeminiAPIError("Gemini response did not contain valid structured fields") from error

    required = ("intent", "name", "date_expression", "time", "location", "weekday_missing", "reply")
    if any(key not in extracted for key in required):
        raise GeminiAPIError("Gemini response is missing required fields")
    if extracted["intent"] not in {"create", "query", "cancel", "confirm", "other"}:
        raise GeminiAPIError("Gemini returned an unsupported intent")
    for key in ("name", "date_expression", "time", "location", "reply"):
        if not isinstance(extracted[key], str):
            raise GeminiAPIError(f"Gemini returned an invalid {key} field")
    if not isinstance(extracted["weekday_missing"], bool):
        raise GeminiAPIError("Gemini returned an invalid weekday_missing field")
    return extracted


def get_conversation(connection, owner_id):
    row = connection.execute(
        "SELECT * FROM conversations WHERE owner_id = ?", (owner_id,)
    ).fetchone()
    if row:
        return dict(row)
    return {
        "owner_id": owner_id,
        "draft_name": "",
        "draft_time": "",
        "draft_location": "",
        "draft_date_expression": "",
        "draft_time_expression": "",
        "stage": "",
    }


def save_conversation(connection, conversation):
    connection.execute(
        """INSERT INTO conversations
           (owner_id, draft_name, draft_time, draft_location,
            draft_date_expression, draft_time_expression, stage)
           VALUES (?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(owner_id) DO UPDATE SET
             draft_name = excluded.draft_name,
             draft_time = excluded.draft_time,
             draft_location = excluded.draft_location,
             draft_date_expression = excluded.draft_date_expression,
             draft_time_expression = excluded.draft_time_expression,
             stage = excluded.stage""",
        (
            conversation["owner_id"],
            conversation["draft_name"],
            conversation["draft_time"],
            conversation["draft_location"],
            conversation["draft_date_expression"],
            conversation["draft_time_expression"],
            conversation["stage"],
        ),
    )


def is_next_week_missing_weekday(expression):
    return bool(
        re.search(r"下(?:週|星期)", expression)
        and not re.search(r"(?:週|星期)[一二三四五六日天]", expression)
    )


def parse_weekday(expression):
    match = re.search(r"(?:週|星期)([一二三四五六日天])", expression)
    if not match:
        return None
    return {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6}[
        match.group(1)
    ]


def resolve_date_expression(expression, today):
    expression = expression.strip()
    if not expression or is_next_week_missing_weekday(expression):
        return None

    iso = re.search(r"(\d{4})[-/年](\d{1,2})[-/月](\d{1,2})日?", expression)
    if iso:
        try:
            return datetime.date(*(int(part) for part in iso.groups()))
        except ValueError:
            return None

    month_day = re.search(r"(?:(\d{1,2})月(\d{1,2})日?|(\d{1,2})/(\d{1,2}))", expression)
    if month_day:
        month = int(month_day.group(1) or month_day.group(3))
        day = int(month_day.group(2) or month_day.group(4))
        year = today.year
        try:
            result = datetime.date(year, month, day)
            if result < today:
                result = datetime.date(year + 1, month, day)
            return result
        except ValueError:
            return None

    if "大後天" in expression:
        return today + datetime.timedelta(days=3)
    if "後天" in expression:
        return today + datetime.timedelta(days=2)
    if "明天" in expression or "明日" in expression:
        return today + datetime.timedelta(days=1)
    if "今天" in expression or "今日" in expression:
        return today

    weekday = parse_weekday(expression)
    if weekday is not None:
        if re.search(r"下(?:週|星期)", expression):
            monday = today + datetime.timedelta(days=7 - today.weekday())
            return monday + datetime.timedelta(days=weekday)
        if re.search(r"(?:本|這)(?:週|星期)", expression):
            monday = today - datetime.timedelta(days=today.weekday())
            return monday + datetime.timedelta(days=weekday)
        days_ahead = (weekday - today.weekday()) % 7
        return today + datetime.timedelta(days=days_ahead)

    try:
        return datetime.date.fromisoformat(expression)
    except ValueError:
        return None


def merge_weekday_expression(previous, incoming):
    if is_next_week_missing_weekday(previous):
        weekday = parse_weekday(incoming)
        if weekday is not None:
            token = "一二三四五六日"[weekday]
            return re.sub(r"下(?:週|星期)", f"下週{token}", previous)
    return incoming or previous


def resolved_meeting_time(conversation, today):
    date_value = resolve_date_expression(
        conversation["draft_date_expression"], today
    )
    time_value = conversation["draft_time_expression"]
    if date_value is None or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", time_value):
        conversation["draft_time"] = ""
        return None
    conversation["draft_time"] = f"{date_value.isoformat()} {time_value}"
    return date_value


def next_prompt(conversation, today):
    if not conversation["draft_name"]:
        conversation["stage"] = "name"
        return "這場會議要叫什麼名稱？"

    if is_next_week_missing_weekday(conversation["draft_date_expression"]):
        conversation["stage"] = "weekday"
        return "你說的「下週」是星期幾？請告訴我星期一到星期日。"

    if not conversation["draft_date_expression"] or not resolve_date_expression(
        conversation["draft_date_expression"], today
    ):
        conversation["stage"] = "date"
        return "請問會議是哪一天？可以說「明天」、「下週二」或「2026-12-08」。"

    if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", conversation["draft_time_expression"]):
        conversation["stage"] = "time"
        return "請提供會議時間，例如「下午三點」或「15:00」。"

    resolved_meeting_time(conversation, today)
    if not conversation["draft_location"]:
        conversation["stage"] = "location"
        return "會議地點在哪裡？"

    conversation["stage"] = "confirm"
    return (
        "我整理到以下會議資訊，請確認：\n"
        f"名稱：{conversation['draft_name']}\n"
        f"時間：{conversation['draft_time']}\n"
        f"地點：{conversation['draft_location']}\n\n"
        "回覆「確認」儲存，或回覆「取消」放棄。"
    )


def reset_draft(conversation):
    conversation["draft_name"] = ""
    conversation["draft_time"] = ""
    conversation["draft_location"] = ""
    conversation["draft_date_expression"] = ""
    conversation["draft_time_expression"] = ""
    conversation["stage"] = ""


def date_range_for_query(expression, today):
    expression = expression.strip()
    if not expression:
        return None
    if re.search(r"下(?:週|星期)", expression) and parse_weekday(expression) is None:
        start = today + datetime.timedelta(days=7 - today.weekday())
        return start, start + datetime.timedelta(days=7)
    if re.search(r"(?:本|這)(?:週|星期)", expression) and parse_weekday(expression) is None:
        start = today - datetime.timedelta(days=today.weekday())
        return start, start + datetime.timedelta(days=7)
    target = resolve_date_expression(expression, today)
    if target is None:
        return None
    return target, target + datetime.timedelta(days=1)


def answer_meeting_query(connection, owner_id, message, date_expression, today):
    date_range = date_range_for_query(date_expression, today)
    if date_range:
        start, end = date_range
        rows = connection.execute(
            """SELECT name, meeting_time, location FROM meetings
               WHERE owner_id = ? AND meeting_time >= ? AND meeting_time < ?
               ORDER BY meeting_time LIMIT 20""",
            (owner_id, start.isoformat(), end.isoformat()),
        ).fetchall()
    else:
        rows = connection.execute(
            """SELECT name, meeting_time, location FROM meetings
               WHERE owner_id = ? ORDER BY meeting_time LIMIT 20""",
            (owner_id,),
        ).fetchall()

    if not rows:
        return "查過你的會議紀錄了，這個時段目前沒有已儲存的會議。"

    records = [
        {
            "name": row["name"],
            "datetime": row["meeting_time"],
            "location": row["location"],
        }
        for row in rows
    ]
    return generate_query_reply(message, records, today)


def generate_query_reply(question, meetings, today):
    if not GEMINI_API_KEY:
        raise GeminiAPIError("GEMINI_API_KEY is not configured")
    prompt = (
        "你是繁體中文會議助理。用自然簡短的語氣回答使用者的行程問題。"
        "只能根據給定的會議清單回答，不得新增或推測任何會議；清單為空就明確說沒有會議。"
        "時間使用資料中的日期時間，地點照資料回答。\n"
        f"台北今天日期：{today.isoformat()}\n"
        f"使用者問題：{question}\n"
        f"已儲存會議 JSON：{json.dumps(meetings, ensure_ascii=False)}"
    )
    payload = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.2, "maxOutputTokens": 256},
    }
    request = Request(
        GEMINI_API_URL.format(model=quote(GEMINI_MODEL, safe="")),
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "x-goog-api-key": GEMINI_API_KEY,
        },
        method="POST",
    )
    try:
        with urlopen(request, timeout=20) as response:
            result = json.loads(response.read().decode("utf-8"))
        answer = result["candidates"][0]["content"]["parts"][0]["text"].strip()
        if not answer:
            raise GeminiAPIError("Gemini returned an empty query response")
        return answer
    except GeminiAPIError:
        raise
    except HTTPError as error:
        raise GeminiAPIError(f"Gemini API returned HTTP {error.code}") from error
    except URLError as error:
        raise GeminiAPIError("Could not reach the Gemini API") from error
    except (UnicodeDecodeError, json.JSONDecodeError, KeyError, IndexError, TypeError) as error:
        raise GeminiAPIError("Gemini query response was invalid") from error


def process_text(connection, owner_id, text, today=None):
    message = text.strip()
    today = today or local_today()
    conversation = get_conversation(connection, owner_id)
    start_command = re.match(r"^記錄會議(?:\s|[：:，,]|$)(.*)$", message)

    if message in ("取消", "取消記錄") and conversation["stage"]:
        reset_draft(conversation)
        save_conversation(connection, conversation)
        return "已取消，沒有儲存這筆會議。"

    if message in ("確認", "儲存") and conversation["stage"] == "confirm":
        meeting_time = conversation["draft_time"]
        connection.execute(
            """INSERT INTO meetings (owner_id, name, meeting_time, location, created_at)
               VALUES (?, ?, ?, ?, ?)""",
            (
                owner_id,
                conversation["draft_name"],
                conversation["draft_time"],
                conversation["draft_location"],
                int(time.time()),
            ),
        )
        meeting_name = conversation["draft_name"]
        reset_draft(conversation)
        save_conversation(connection, conversation)
        return f"已記錄「{meeting_name}」，時間為 {meeting_time}。"

    if start_command:
        reset_draft(conversation)
        if not start_command.group(1).strip(" ：:,，"):
            response = next_prompt(conversation, today)
            save_conversation(connection, conversation)
            return response

    extracted = analyze_message(message, conversation, today)
    intent = extracted["intent"]

    if intent == "cancel" and conversation["stage"]:
        reset_draft(conversation)
        save_conversation(connection, conversation)
        return "已取消，沒有儲存這筆會議。"

    if intent == "query":
        return answer_meeting_query(
            connection,
            owner_id,
            message,
            extracted["date_expression"],
            today,
        )

    if intent == "confirm" and conversation["stage"] == "confirm":
        return process_text(connection, owner_id, "確認", today)

    if intent == "other" and not conversation["stage"] and not start_command:
        return extracted["reply"] or "我可以幫你記錄或查詢會議。"

    if intent not in {"create", "confirm"} and not conversation["stage"] and not start_command:
        return extracted["reply"] or "我可以幫你記錄或查詢會議。"

    if (
        re.search(r"下(?:週|星期)", message)
        and parse_weekday(message) is None
        and extracted["date_expression"]
    ):
        extracted["date_expression"] = "下週"
        extracted["weekday_missing"] = True

    for field in ("name", "location"):
        value = extracted[field].strip()
        if value:
            conversation[f"draft_{field}"] = value
    if extracted["date_expression"]:
        previous_date = conversation["draft_date_expression"]
        if conversation["stage"] == "weekday":
            conversation["draft_date_expression"] = merge_weekday_expression(
                previous_date, extracted["date_expression"]
            )
        else:
            conversation["draft_date_expression"] = extracted["date_expression"]
    if extracted["time"]:
        conversation["draft_time_expression"] = extracted["time"]

    resolved_meeting_time(conversation, today)
    response = next_prompt(conversation, today)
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


class WebhookHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path != "/health":
            self.send_error(404)
            return
        self.respond(200, b"ok")

    def do_POST(self):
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
        self.respond(200, b"ok")

    def handle_event(self, event):
        if event.get("type") != "message" or event.get("message", {}).get("type") != "text":
            return
        reply_token = event.get("replyToken")
        owner_id = event.get("source", {}).get("userId")
        if not reply_token:
            return
        if not owner_id:
            reply_to_line(reply_token, "請先將我加入好友，再使用會議記錄功能。")
            return

        event_id = event.get("webhookEventId")
        try:
            with database_session() as connection:
                connection.execute("BEGIN IMMEDIATE")
                if event_id and connection.execute(
                    "SELECT 1 FROM processed_events WHERE event_id = ?", (event_id,)
                ).fetchone():
                    return

                response_text = process_text(connection, owner_id, event["message"]["text"])
                reply_to_line(reply_token, response_text)
                if event_id:
                    connection.execute(
                        "INSERT INTO processed_events (event_id) VALUES (?)", (event_id,)
                    )
        except GeminiAPIError as error:
            logger.error("Gemini request failed: %s", error)
            reply_to_line(
                reply_token,
                "AI 助理目前無法解析訊息，請稍後再試。這次尚未儲存會議資料。",
            )

    def respond(self, status, body):
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format_string, *args):
        logger.info("%s - %s", self.address_string(), format_string % args)


def main():
    initialize_database()
    port = int(os.environ.get("PORT", "8080"))
    http_server = ThreadingHTTPServer(("0.0.0.0", port), WebhookHandler)
    logger.info("LINE meeting bot listening on port %s", port)
    try:
        http_server.serve_forever()
    except KeyboardInterrupt:
        logger.info("Shutting down")
    finally:
        http_server.server_close()


if __name__ == "__main__":
    main()
