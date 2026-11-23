import os
import httpx
import sqlite3
import psycopg2
from psycopg2.extras import RealDictCursor
from datetime import datetime
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel
from google import genai
from google.genai import types

# تحميل المتغيرات من ملف .env تلقائياً
load_dotenv()

app = FastAPI(title="DK Soft AI Sales & Support Agent - Production")

DB_PATH = "inquiries.db"
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
KB_PATH = "knowledge_base.txt"
VERIFY_TOKEN = os.environ.get("WEBHOOK_VERIFY_TOKEN", "dksoft_riyadh_2026")
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")

client = genai.Client(
    api_key=os.environ.get("GEMINI_API_KEY"),
    http_options=types.HttpOptions(timeout=20_000),
)


def is_postgres() -> bool:
    return DATABASE_URL.startswith("postgres://") or DATABASE_URL.startswith("postgresql://")


def get_db_connection():
    if is_postgres():
        return psycopg2.connect(DATABASE_URL)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = get_db_connection()
    cursor = conn.cursor()
    if is_postgres():
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS chat_history (
                id SERIAL PRIMARY KEY,
                session_id TEXT,
                role TEXT,
                message TEXT,
                created_at TEXT
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS leads (
                id SERIAL PRIMARY KEY,
                customer_name TEXT,
                business_type TEXT,
                urgency TEXT,
                notes TEXT,
                created_at TEXT
            )
        """)
    else:
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS chat_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT,
                role TEXT,
                message TEXT,
                created_at TEXT
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS leads (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                customer_name TEXT,
                business_type TEXT,
                urgency TEXT,
                notes TEXT,
                created_at TEXT
            )
        """)
    conn.commit()
    cursor.close()
    conn.close()


init_db()


def load_knowledge_base() -> str:
    if os.path.exists(KB_PATH):
        with open(KB_PATH, "r", encoding="utf-8") as f:
            return f.read()
    return ""


def register_sales_lead(customer_name: str, business_type: str, urgency: str, notes: str) -> dict:
    """تسجيل بيانات العميل المهتم بالشراء أو طلب عرض سعر في قاعدة بيانات المبيعات."""
    conn = get_db_connection()
    cursor = conn.cursor()
    created_at = datetime.now().isoformat(timespec="seconds")

    if is_postgres():
        cursor.execute(
            "INSERT INTO leads (customer_name, business_type, urgency, notes, created_at) VALUES (%s, %s, %s, %s, %s) RETURNING id",
            (customer_name, business_type, urgency, notes, created_at),
        )
        lead_id = cursor.fetchone()[0]
    else:
        cursor.execute(
            "INSERT INTO leads (customer_name, business_type, urgency, notes, created_at) VALUES (?, ?, ?, ?, ?)",
            (customer_name, business_type, urgency, notes, created_at),
        )
        lead_id = cursor.lastrowid

    conn.commit()
    cursor.close()
    conn.close()
    return {"status": "registered", "lead_id": lead_id}


def save_message(session_id: str, role: str, message: str):
    conn = get_db_connection()
    cursor = conn.cursor()
    created_at = datetime.now().isoformat(timespec="seconds")

    if is_postgres():
        cursor.execute(
            "INSERT INTO chat_history (session_id, role, message, created_at) VALUES (%s, %s, %s, %s)",
            (session_id, role, message, created_at),
        )
    else:
        cursor.execute(
            "INSERT INTO chat_history (session_id, role, message, created_at) VALUES (?, ?, ?, ?)",
            (session_id, role, message, created_at),
        )

    conn.commit()
    cursor.close()
    conn.close()


def get_recent_history(session_id: str, limit: int = 8) -> list[dict]:
    conn = get_db_connection()
    if is_postgres():
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        cursor.execute(
            "SELECT role, message FROM chat_history WHERE session_id = %s ORDER BY id DESC LIMIT %s",
            (session_id, limit),
        )
        rows = cursor.fetchall()
    else:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT role, message FROM chat_history WHERE session_id = ? ORDER BY id DESC LIMIT ?",
            (session_id, limit),
        )
        rows = cursor.fetchall()

    cursor.close()
    conn.close()
    return [dict(r) for r in reversed(rows)]


def generate_dksoft_reply(session_id: str, user_message: str) -> str:
    kb_text = load_knowledge_base()
    history = get_recent_history(session_id, limit=8)

    contents = [
        types.Content(role=h["role"], parts=[types.Part.from_text(text=h["message"])])
        for h in history
    ]
    contents.append(
        types.Content(role="user", parts=[types.Part.from_text(text=user_message)])
    )

    system_instruction = f"""
    أنت مستشار مبيعات ودعم فني لشركة دي كي سوفت (DK Soft) في الرياض (www.dksoft.com).
    اعتمد على قاعدة المعرفة التالية للإجابة بدقة وأمانة، وتذكر سياق المحادثة السابقة مع العميل.
    إذا أبدى العميل رغبة في الشراء أو طلب عرض سعر أو التواصل، استدعِ أداة register_sales_lead لتسجيل بياناته فوراً.
    تجنب استخدام رموز Markdown المعقدة مثل ** في ردودك حتى تظهر النصوص بشكل نظيف ومرتب في تيليجرام.

    --- قاعدة المعرفة ---
    {kb_text}
    --- نهاية قاعدة المعرفة ---
    """

    response = client.models.generate_content(
        model="gemini-3.1-flash-lite",
        contents=contents,
        config=types.GenerateContentConfig(
            system_instruction=system_instruction,
            tools=[register_sales_lead],
            temperature=0.3,
        ),
    )

    reply_text = response.text or "أهلاً بك في دي كي سوفت، يسعدنا تواصلك معنا على 0598115341."
    save_message(session_id, "user", user_message)
    save_message(session_id, "model", reply_text)
    return reply_text


@app.get("/")
def health_check():
    return {
        "status": "online",
        "service": "DK Soft AI Sales & Support Agent",
        "database": "PostgreSQL (Neon)" if is_postgres() else "SQLite (Local)",
    }


class DirectChatRequest(BaseModel):
    session_id: str
    message: str


@app.post("/chat")
def direct_chat(req: DirectChatRequest):
    return {
        "session_id": req.session_id,
        "reply": generate_dksoft_reply(req.session_id, req.message),
    }


@app.get("/leads")
def view_leads():
    conn = get_db_connection()
    if is_postgres():
        cursor = conn.cursor(cursor_factory=RealDictCursor)
    else:
        cursor = conn.cursor()

    cursor.execute("SELECT * FROM leads ORDER BY id DESC")
    rows = cursor.fetchall()
    cursor.close()
    conn.close()
    return [dict(r) for r in rows]


# نقطة تحقق Meta WhatsApp Cloud API (GET)
@app.get("/webhook/whatsapp")
def verify_whatsapp_webhook(
    hub_mode: str = Query(None, alias="hub.mode"),
    hub_verify_token: str = Query(None, alias="hub.verify_token"),
    hub_challenge: str = Query(None, alias="hub.challenge"),
):
    if hub_mode == "subscribe" and hub_verify_token == VERIFY_TOKEN:
        return PlainTextResponse(content=hub_challenge or "", status_code=200)
    raise HTTPException(status_code=403, detail="Verification token mismatch")


# استقبال رسائل WhatsApp الواردة (POST)
@app.post("/webhook/whatsapp")
async def receive_whatsapp_message(payload: dict):
    try:
        entry = payload["entry"][0]["changes"][0]["value"]
        messages = entry.get("messages", [])
        if not messages:
            return {"status": "ignored"}

        msg = messages[0]
        sender_phone = msg["from"]
        text_body = msg.get("text", {}).get("body", "")

        if text_body:
            reply = generate_dksoft_reply(session_id=sender_phone, user_message=text_body)
            return {"status": "processed", "to": sender_phone, "reply": reply}
    except (KeyError, IndexError):
        pass
    return {"status": "no_action"}


@app.post("/webhook/telegram")
async def receive_telegram_message(payload: dict):
    message = payload.get("message") or payload.get("edited_message")
    if not message:
        return {"status": "ignored"}

    chat_id = str(message["chat"]["id"])
    text_body = message.get("text", "")
    sender_name = message.get("from", {}).get("first_name", "عميل")

    if not text_body:
        return {"status": "no_text"}

    prompt_with_name = f"(اسم العميل: {sender_name}) {text_body}"
    reply_text = generate_dksoft_reply(session_id=f"tg_{chat_id}", user_message=prompt_with_name)

    if TELEGRAM_BOT_TOKEN:
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
        async with httpx.AsyncClient(timeout=15.0) as http_client:
            await http_client.post(url, json={"chat_id": chat_id, "text": reply_text})

    return {"status": "sent", "chat_id": chat_id}