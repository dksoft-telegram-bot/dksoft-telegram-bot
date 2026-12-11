import os
import re
import json
import asyncio
import logging
from typing import Optional

import httpx
import asyncpg
from fastapi import FastAPI, Request, Query
from fastapi.responses import PlainTextResponse, JSONResponse
from google import genai
from google.genai import types

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("dksoft_production")

app = FastAPI(title="DK Soft AI Automation Backend")

# =====================================================================
# 1. إعدادات البيئة (Render + Neon + Meta WhatsApp Cloud API + Gemini)
# =====================================================================
WHATSAPP_TOKEN = os.getenv("WHATSAPP_TOKEN", "").strip()
WHATSAPP_PHONE_NUMBER_ID = os.getenv(
    "WHATSAPP_PHONE_NUMBER_ID", "1497332713462446"
).strip()
WHATSAPP_VERIFY_TOKEN = os.getenv(
    "WHATSAPP_VERIFY_TOKEN", "dksoft_wa_2026"
).strip()

DATABASE_URL = (
    os.getenv("DATABASE_URL") or os.getenv("NEON_DATABASE_URL") or ""
).strip()
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash").strip()

gemini_client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None
db_pool: Optional[asyncpg.Pool] = None

SYSTEM_PROMPT = """
أنت مساعد مبيعات ودعم فني ذكي لشركة دي كي سوفت (DK Soft) في الرياض.
تقدم أنظمة محاسبية، مواقع إلكترونية، ومتاجر إلكترونية مصممة خصيصاً لخدمة:
- محلات الخياطة الرجالية
- محلات الذهب والمجوهرات
- المطاعم والكافيهات
- مراكز صيانة السيارات

تعليمات العمل:
1. تواصل بأسلوب واضح ومهني ومختصر باللغة العربية التي يكتب بها العميل.
2. ساعد العميل في فهم مميزات الأنظمة والمواقع والمتاجر، واسأله بلطف عن نشاطه التجاري واحتياجه إذا لم يذكره.
3. إذا أبدى العميل اهتماماً حقيقياً أو طلب عرض سعر أو تجربة أو تواصل مبيعات، استدعِ أداة save_lead لحفظ بياناته في قاعدة البيانات دون تكرار.
4. لا تختلق أسعاراً أو وعوداً مالية غير مؤكدة؛ وضّح أن فريق المبيعات سيؤكد التفاصيل النهائية والعرض المناسب.
"""


# =====================================================================
# 2. تهيئة قاعدة البيانات DK_ERP على Neon
# =====================================================================
@app.on_event("startup")
async def startup_event():
    global db_pool
    if DATABASE_URL:
        try:
            db_pool = await asyncpg.create_pool(
                dsn=DATABASE_URL,
                min_size=1,
                max_size=5,
                command_timeout=30,
            )
            async with db_pool.acquire() as conn:
                await conn.execute("""
                    CREATE TABLE IF NOT EXISTS chat_history (
                        id SERIAL PRIMARY KEY,
                        session_id TEXT NOT NULL,
                        role TEXT NOT NULL,
                        content TEXT,
                        message TEXT,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    );
                """)
                await conn.execute("""
                    ALTER TABLE chat_history
                        ADD COLUMN IF NOT EXISTS content TEXT,
                        ADD COLUMN IF NOT EXISTS message TEXT,
                        ADD COLUMN IF NOT EXISTS created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP;
                """)
                await conn.execute("""
                    CREATE TABLE IF NOT EXISTS leads (
                        id SERIAL PRIMARY KEY,
                        phone TEXT UNIQUE NOT NULL,
                        name TEXT DEFAULT '',
                        business_type TEXT DEFAULT '',
                        notes TEXT DEFAULT '',
                        source TEXT DEFAULT 'whatsapp',
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    );
                """)
                await conn.execute("""
                    CREATE TABLE IF NOT EXISTS processed_updates (
                        update_id TEXT PRIMARY KEY,
                        channel TEXT DEFAULT 'whatsapp',
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    );
                """)
            logger.info("Connected to Neon database and verified tables.")
        except Exception as exc:
            logger.error(f"Database startup error: {exc}")
    else:
        logger.warning("DATABASE_URL is not set; running without persistent DB.")


@app.on_event("shutdown")
async def shutdown_event():
    global db_pool
    if db_pool:
        await db_pool.close()
        logger.info("Database connection pool closed.")


# =====================================================================
# 3. دوال التحقق وحفظ البيانات في DK_ERP
# =====================================================================
def normalize_phone(phone: str) -> str:
    digits = re.sub(r"\D", "", phone or "")
    if not digits:
        return ""
    if digits.startswith("00966"):
        digits = digits[2:]
    if digits.startswith("05") and len(digits) == 10:
        return "966" + digits[1:]
    if digits.startswith("5") and len(digits) == 9:
        return "966" + digits
    return digits


def is_valid_phone(phone: str) -> bool:
    normalized = normalize_phone(phone)
    return 9 <= len(normalized) <= 15


async def is_duplicate_message(message_id: str) -> bool:
    if not message_id or not db_pool:
        return False
    async with db_pool.acquire() as conn:
        inserted = await conn.fetchval(
            """
            INSERT INTO processed_updates (update_id, channel)
            VALUES ($1, 'whatsapp')
            ON CONFLICT (update_id) DO NOTHING
            RETURNING update_id
            """,
            message_id,
        )
    return inserted is None


async def save_lead_to_db(
    phone: str,
    name: str = "",
    business_type: str = "",
    notes: str = "",
) -> str:
    clean_phone = normalize_phone(phone)
    if not is_valid_phone(clean_phone):
        return "لم يتم الحفظ: رقم الجوال غير مكتمل أو غير صالح."

    clean_name = (name or "").strip()[:120]
    clean_business = (business_type or "").strip()[:120]
    clean_notes = (notes or "").strip()[:600]

    if not db_pool:
        return f"تم تسجيل بيانات العميل {clean_phone} بانتظار اتصال قاعدة البيانات."

    async with db_pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO leads (phone, name, business_type, notes, source)
            VALUES ($1, $2, $3, $4, 'whatsapp')
            ON CONFLICT (phone) DO UPDATE SET
                name = CASE
                    WHEN EXCLUDED.name <> '' THEN EXCLUDED.name
                    ELSE leads.name
                END,
                business_type = CASE
                    WHEN EXCLUDED.business_type <> '' THEN EXCLUDED.business_type
                    ELSE leads.business_type
                END,
                notes = CASE
                    WHEN EXCLUDED.notes = '' THEN leads.notes
                    WHEN COALESCE(leads.notes, '') = '' THEN EXCLUDED.notes
                    WHEN POSITION(EXCLUDED.notes IN leads.notes) > 0 THEN leads.notes
                    ELSE leads.notes || ' | ' || EXCLUDED.notes
                END,
                updated_at = CURRENT_TIMESTAMP;
            """,
            clean_phone,
            clean_name,
            clean_business,
            clean_notes,
        )
    return f"تم حفظ وتحديث سجل العميل المحتمل للرقم {clean_phone} بنجاح."


async def get_recent_history(session_id: str, limit: int = 8) -> list[dict]:
    if not db_pool:
        return []
    async with db_pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT role, COALESCE(content, message, '') AS body
            FROM chat_history
            WHERE session_id = $1
            ORDER BY id DESC
            LIMIT $2
            """,
            session_id,
            limit,
        )
    return [
        {"role": r["role"], "content": r["body"]}
        for r in reversed(rows)
        if r["body"]
    ]


async def log_chat_message(session_id: str, role: str, content: str) -> None:
    if not db_pool or not content:
        return
    async with db_pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO chat_history (session_id, role, content, message)
            VALUES ($1, $2, $3, $3)
            """,
            session_id,
            role,
            content,
        )


# =====================================================================
# 4. إرسال الرسائل عبر WhatsApp Cloud API
# =====================================================================
async def send_whatsapp_message(to_phone: str, text: str) -> None:
    recipient = normalize_phone(to_phone)
    if not WHATSAPP_TOKEN or not WHATSAPP_PHONE_NUMBER_ID or not recipient:
        logger.error(
            f"Missing WhatsApp config: token_set={bool(WHATSAPP_TOKEN)}, "
            f"phone_id_set={bool(WHATSAPP_PHONE_NUMBER_ID)}, recipient={recipient}"
        )
        return

    url = f"https://graph.facebook.com/v21.0/{WHATSAPP_PHONE_NUMBER_ID}/messages"
    headers = {
        "Authorization": f"Bearer {WHATSAPP_TOKEN}",
        "Content-Type": "application/json",
    }
    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": recipient,
        "type": "text",
        "text": {
            "preview_url": False,
            "body": (text or "أهلاً بك في دي كي سوفت، تم استلام رسالتك.")[:4096],
        },
    }

    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.post(url, headers=headers, json=payload)
        if resp.status_code >= 400:
            logger.error(f"WhatsApp API error {resp.status_code}: {resp.text}")
            resp.raise_for_status()
        logger.info(f"WhatsApp reply sent successfully to {recipient}.")


# =====================================================================
# 5. محرك Gemini مع استدعاء الأدوات وتوثيق المحادثة
# =====================================================================
async def generate_whatsapp_reply(
    session_id: str,
    sender_phone: str,
    user_text: str,
) -> str:
    await log_chat_message(session_id, "user", user_text)

    if not gemini_client:
        fallback = "أهلاً بك في دي كي سوفت. تم استلام رسالتك وسيتم التواصل معك قريباً."
        await log_chat_message(session_id, "assistant", fallback)
        return fallback

    history_rows = await get_recent_history(session_id, limit=8)
    contents: list[types.Content] = []
    for row in history_rows:
        gemini_role = "model" if row["role"] in ("assistant", "model") else "user"
        contents.append(
            types.Content(
                role=gemini_role,
                parts=[types.Part.from_text(text=row["content"])],
            )
        )

    if not contents or contents[-1].parts[0].text != user_text:
        contents.append(
            types.Content(
                role="user",
                parts=[types.Part.from_text(text=user_text)],
            )
        )

    save_lead_declaration = types.FunctionDeclaration(
        name="save_lead",
        description=(
            "حفظ أو تحديث بيانات العميل المحتمل في جدول leads عند اهتمامه بالأنظمة "
            "المحاسبية أو المواقع أو المتاجر أو طلب عرض سعر أو تواصل."
        ),
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={
                "phone": types.Schema(
                    type=types.Type.STRING,
                    description="رقم جوال العميل بصيغة دولية مثل 9665...",
                ),
                "name": types.Schema(
                    type=types.Type.STRING,
                    description="اسم العميل أو اسم المنشأة إن وُجد",
                ),
                "business_type": types.Schema(
                    type=types.Type.STRING,
                    description="نوع النشاط مثل خياطة رجالية، ذهب ومجوهرات، مطعم أو كافيه، مركز صيانة سيارات",
                ),
                "notes": types.Schema(
                    type=types.Type.STRING,
                    description="ملخص طلب العميل أو النظام المطلوب",
                ),
            },
            required=["phone"],
        ),
    )

    tools = [types.Tool(function_declarations=[save_lead_declaration])]

    response = await gemini_client.aio.models.generate_content(
        model=GEMINI_MODEL,
        contents=contents,
        config=types.GenerateContentConfig(
            system_instruction=SYSTEM_PROMPT,
            tools=tools,
            temperature=0.3,
        ),
    )

    if response.function_calls:
        model_content = response.candidates[0].content if response.candidates else None
        if model_content:
            contents.append(model_content)

        tool_response_parts: list[types.Part] = []
        for fc in response.function_calls:
            if fc.name == "save_lead":
                args = fc.args or {}
                result_msg = await save_lead_to_db(
                    phone=args.get("phone") or sender_phone,
                    name=args.get("name") or "",
                    business_type=args.get("business_type") or "",
                    notes=args.get("notes") or user_text,
                )
                tool_response_parts.append(
                    types.Part.from_function_response(
                        name="save_lead",
                        response={"result": result_msg},
                    )
                )

        if tool_response_parts:
            contents.append(types.Content(role="user", parts=tool_response_parts))

        follow_up = await gemini_client.aio.models.generate_content(
            model=GEMINI_MODEL,
            contents=contents,
            config=types.GenerateContentConfig(
                system_instruction=SYSTEM_PROMPT,
                temperature=0.3,
            ),
        )
        final_reply = (
            follow_up.text
            or "تم تسجيل بياناتك بنجاح، وسيتواصل معك فريق دي كي سوفت قريباً."
        ).strip()
    else:
        final_reply = (
            response.text
            or "أهلاً بك في دي كي سوفت، كيف يمكنني خدمة نشاطك اليوم؟"
        ).strip()

    await log_chat_message(session_id, "assistant", final_reply)
    return final_reply


# =====================================================================
# 6. نقاط النهاية (Health + WhatsApp Webhook GET/POST)
# =====================================================================
@app.get("/")
async def root():
    return {
        "status": "ok",
        "service": "dksoft_production",
        "whatsapp_configured": bool(WHATSAPP_TOKEN and WHATSAPP_PHONE_NUMBER_ID),
        "database_configured": bool(DATABASE_URL),
    }


@app.get("/webhook/whatsapp")
async def verify_whatsapp_webhook(
    hub_mode: str = Query(default="", alias="hub.mode"),
    hub_verify_token: str = Query(default="", alias="hub.verify_token"),
    hub_challenge: str = Query(default="", alias="hub.challenge"),
):
    if hub_mode == "subscribe" and hub_verify_token == WHATSAPP_VERIFY_TOKEN:
        return PlainTextResponse(content=hub_challenge, status_code=200)
    return PlainTextResponse(content="Verification failed", status_code=403)


@app.post("/webhook/whatsapp")
async def receive_whatsapp_webhook(request: Request):
    try:
        raw_body = await request.body()
        payload = json.loads(raw_body.decode("utf-8"))
    except Exception as exc:
        logger.error(f"Invalid WhatsApp webhook JSON: {exc}")
        return JSONResponse(content={"status": "invalid_json"}, status_code=400)

    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {})
            for msg in value.get("messages", []):
                msg_type = msg.get("type")
                if msg_type != "text":
                    logger.info(f"Ignored non-text WhatsApp message type={msg_type}")
                    continue
                message_id = msg.get("id", "")
                sender_phone = msg.get("from", "")
                user_text = (msg.get("text") or {}).get("body", "").strip()
                if not sender_phone or not user_text:
                    continue

                if await is_duplicate_message(message_id):
                    logger.info(f"Duplicate WhatsApp message ignored: {message_id}")
                    continue

                logger.info(f"Queued WhatsApp message from={sender_phone} id={message_id}")
                session_id = f"wa_{normalize_phone(sender_phone)}"
                asyncio.create_task(
                    _process_and_reply_whatsapp(session_id, sender_phone, user_text)
                )

    return JSONResponse(content={"status": "ok"}, status_code=200)


async def _process_and_reply_whatsapp(
    session_id: str,
    sender_phone: str,
    user_text: str,
) -> None:
    try:
        reply_text = await generate_whatsapp_reply(session_id, sender_phone, user_text)
        await send_whatsapp_message(sender_phone, reply_text)
    except Exception as exc:
        logger.error(f"Error processing WhatsApp message from {sender_phone}: {exc}")
