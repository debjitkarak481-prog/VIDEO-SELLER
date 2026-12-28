import os
import io
import json
import base64
import threading
import time
import uuid
import datetime
import html
import re
from urllib.parse import urlencode
import qrcode
import requests
from flask import Flask, request, jsonify
import telebot
from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton, InputMediaVideo, InputFile

# --- ENVIRONMENT VARIABLES ---
TOKEN = os.environ.get('BOT_TOKEN')
ADMIN_ID = int(os.environ.get('ADMIN_ID', '0'))
LOG_CHANNEL_ID = int(os.environ.get('LOG_CHANNEL_ID', '0'))

CASHFREE_CLIENT_ID = os.environ.get('CASHFREE_CLIENT_ID', '')
CASHFREE_CLIENT_SECRET = os.environ.get('CASHFREE_CLIENT_SECRET', '')
CASHFREE_ENV = os.environ.get('CASHFREE_ENV', 'production').lower()
CASHFREE_API_VERSION = '2026-01-01'

# Cashfree Dynamic QR order_expiry_time practical max is up to 5 days (120 hours)
CASHFREE_EXPIRY_HOURS = int(os.environ.get('CASHFREE_EXPIRY_HOURS', '120'))

DEFAULT_UPI_ID = os.environ.get('UPI_ID', '7777x@axl')
DEFAULT_PAYEE_NAME = os.environ.get('UPI_PAYEE_NAME', 'Digital Store')
DEFAULT_AMOUNT = 98
PENDING_COOLDOWN_SECONDS = 4 * 3600  # 4 hours

DEFAULT_PAYMENT_MSG = (
    "💳 UPI ID: <code>777xxxx@axl</code>\n"
    "📲 Please scan the QR and pay, then click 'I have paid' ✅\n"
    "💰 Amount: ₹98\n"
    "♾ Lifetime Access | 🎬 10+ Min Full Video\n"
    "⚡ Instant Delivery After Payment\n"
    "🚫 No Extra Charges\n"
    "💯 No Fake / Dead Links"
)

DEFAULT_CRYPTO_PAY_MSG = (
    "!!𝙿𝙰𝚈𝙼𝙴𝙽𝚃 𝙳𝙴𝚃𝙰𝙸𝙻𝚂!!\n\n"
    "🆔 𝙱𝙸𝙽𝙰𝙽𝙲𝙴 𝙸𝙳 : <code>1210553636</code>\n\n"
    "🟡 𝚄𝚂𝙳𝚃 𝙱𝙴𝙿20 𝚆𝙰𝙻𝙻𝙴𝚃 𝙰𝙳𝙳𝚁𝙴𝚂𝚂:\n"
    "<code>0xeffA3c577872f4755CC817Ab784191d037c9522c</code>\n\n"
    "💰𝙿𝚁𝙸𝙲𝙴: ₹98  [$2]\n\n"
    "💰𝙵𝚄𝙻𝙻 𝙿𝙰𝙲𝙺𝙰𝙶𝙴: ₹149 [$3]\n\n"
    "📌 𝙰𝙵𝚃𝙴𝚁 𝙲𝙾𝙼𝙿𝙻𝙴𝚃𝙴 𝙿𝙰𝚈𝙼𝙴𝙽𝚃 → 𝚃𝙰𝙿 “𝙸 𝙷𝙰𝚅𝙴 𝙿𝙰𝙸𝙳” → 𝚂𝙴𝙽𝙳 𝚈𝙾𝚄𝚁 𝙿𝙰𝚈𝙼𝙴𝙽𝚃 𝚂𝙲𝚁𝙴𝙴𝙽𝚂𝙷𝙾𝚃 ✅\n\n"
    "🔐 𝙾𝙽𝙲𝙴 𝚈𝙾𝚄𝚁 𝙿𝙰𝚈𝙼𝙴𝙽𝚃 𝙸𝚂 𝚅𝙴𝚁𝙸𝙵𝙸𝙴𝙳, 𝚈𝙾𝚄𝚁 𝙾𝚁𝙳𝙴𝚁 𝚆𝙸𝙻𝙻 𝙱𝙴 𝙳𝙴𝙻𝙸𝚅𝙴𝚁𝙴𝙳 𝙸𝙽𝚂𝚃𝙰𝙽𝚃𝙻𝚈\n\n"
    "🎁 𝙻𝙸𝙵𝙴𝚃𝙸𝙼𝙴 𝙰𝙲𝙲𝙴𝚂𝚂\n"
    "🚫 𝙽𝙾 𝙴𝚇𝚃𝚁𝙰 𝙲𝙷𝙰𝚁𝙶𝙴𝚂"
)

DEFAULT_WAITING_MSG = "⏳𝗖𝗵𝗲𝗰𝗸𝗶𝗻𝗴 𝘆𝗼𝘂𝗿 𝗽𝗮𝘆𝗺𝗲𝗻𝘁....   𝗣𝗹𝗲𝗮𝘀𝗲 𝘄𝗮𝗶𝘁 5-𝟭𝟬 𝗺𝗶𝗻."
DEFAULT_REJECT_MSG = "❌ 𝗣𝗮𝘆𝗺𝗲𝗻𝘁 𝗻𝗼𝘁 𝗿𝗲𝗰𝗶𝘃𝗲. 𝗣𝗹𝗲𝗮𝘀𝗲 𝘁𝗿𝘆 𝗮𝗴𝗮𝗶𝗻..."

bot = telebot.TeleBot(TOKEN)
app = Flask(__name__)

# --- IN-MEMORY DATABASE STATE ---
DB_STATE = {
    "welcome_msg": "👋 Hello, {name}!\n\nChoose a plan to get started:",
    "start_videos": [],
    "how_to_use_video": "",
    "report_dm_link": "",  # Empty = normal bot report flow; e.g. @username or https://t.me/username
    "payment_mode": "normal",  # "normal" | "cashfree"
    "upi_mode": "autofill",      # "autofill" | "direct_qr"
    "upi_id": DEFAULT_UPI_ID,
    "upi_payee_name": DEFAULT_PAYEE_NAME,
    "default_amount": DEFAULT_AMOUNT,
    "direct_qr_photo": "",
    "payment_photo": "",
    "payment_msg": DEFAULT_PAYMENT_MSG,
    "crypto_pay_msg": DEFAULT_CRYPTO_PAY_MSG,
    "waiting_msg": DEFAULT_WAITING_MSG,
    "reject_msg": DEFAULT_REJECT_MSG,
    "products": [],
    "blocked_users": [],
    "pending_verifications": {},  # {str(user_id): unix_timestamp}
    "users": [],
    "buyers": [],
    "active_qr_orders": {},
    "auto_bc": {
        "status": False,
        "interval_seconds": 3600,
        "message_type": None,
        "file_id": None,
        "text": None,
        "last_run": 0
    }
}

user_states = {}
admin_panel_msgs = {}
db_lock = threading.Lock()
polling_started = False
polling_lock = threading.Lock()

def apply_paren_mono(raw_text: str) -> str:
    txt = (raw_text or "").strip()
    if not txt:
        return ""
    parts = re.split(r"(<code>.*?</code>)", txt, flags=re.DOTALL)
    out = []
    for part in parts:
        if part.startswith("<code>") and part.endswith("</code>"):
            out.append(part)
        else:
            converted = re.sub(
                r"\(([^()]+?)\)",
                lambda m: f"<code>{html.escape(m.group(1).strip())}</code>",
                part,
                flags=re.DOTALL,
            )
            out.append(converted)
    return "".join(out)

def normalize_dm_url(raw_val: str) -> str:
    val = (raw_val or "").strip()
    if not val or val.lower() in ("clear", "none", "off", "normal", "default"):
        return ""
    if val.startswith("http://") or val.startswith("https://") or val.startswith("tg://"):
        return val
    if val.startswith("@"):
        return f"https://t.me/{val[1:]}"
    if val.isdigit():
        return f"tg://user?id={val}"
    return f"https://t.me/{val}"

def _ensure_pending_dict():
    pending = DB_STATE.get("pending_verifications")
    if isinstance(pending, list):
        now = time.time()
        DB_STATE["pending_verifications"] = {str(uid): now for uid in pending}
    elif not isinstance(pending, dict):
        DB_STATE["pending_verifications"] = {}

def get_pending_remaining(user_id: int) -> int:
    """Returns remaining seconds of 4-hour verification lock, or 0 if expired/not pending."""
    now = time.time()
    key = str(user_id)
    with db_lock:
        _ensure_pending_dict()
        pending = DB_STATE["pending_verifications"]
        ts = pending.get(key)
        if ts is None:
            return 0
        elapsed = now - float(ts)
        rem = int(PENDING_COOLDOWN_SECONDS - elapsed)
        if rem <= 0:
            pending.pop(key, None)
            return 0
        return rem

def format_remaining_time(seconds: int) -> str:
    seconds = max(0, int(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h} hours {m} min {s} sec"

def build_pending_msg(rem_seconds: int) -> str:
    return (
        f"🚫 Your payment screenshot is already being verified. Please wait for admin approval.\n\n"
        f"⏳ You can send a new screenshot in: {format_remaining_time(rem_seconds)}"
    )

def mark_pending_user(user_id: int):
    with db_lock:
        _ensure_pending_dict()
        DB_STATE["pending_verifications"][str(user_id)] = time.time()

def clear_pending_user(user_id: int):
    with db_lock:
        _ensure_pending_dict()
        DB_STATE["pending_verifications"].pop(str(user_id), None)

# --- TELEGRAM CHANNEL DATABASE LOGIC ---
def load_db():
    global DB_STATE
    try:
        chat = bot.get_chat(LOG_CHANNEL_ID)
        if chat.pinned_message and chat.pinned_message.text:
            loaded_data = json.loads(chat.pinned_message.text)
            with db_lock:
                DB_STATE.update(loaded_data)
                DB_STATE.setdefault("buyers", [])
                DB_STATE.setdefault("blocked_users", [])
                DB_STATE.setdefault("report_dm_link", "")
                _ensure_pending_dict()
                DB_STATE.setdefault("payment_mode", "normal")
                DB_STATE.setdefault("upi_mode", "autofill")
                DB_STATE.setdefault("upi_id", DEFAULT_UPI_ID)
                DB_STATE.setdefault("upi_payee_name", DEFAULT_PAYEE_NAME)
                DB_STATE.setdefault("default_amount", DEFAULT_AMOUNT)
                DB_STATE.setdefault("direct_qr_photo", "")
                if not DB_STATE.get("payment_msg"):
                    DB_STATE["payment_msg"] = DEFAULT_PAYMENT_MSG
                if not DB_STATE.get("crypto_pay_msg"):
                    DB_STATE["crypto_pay_msg"] = DEFAULT_CRYPTO_PAY_MSG
                if not DB_STATE.get("waiting_msg"):
                    DB_STATE["waiting_msg"] = DEFAULT_WAITING_MSG
                if not DB_STATE.get("reject_msg"):
                    DB_STATE["reject_msg"] = DEFAULT_REJECT_MSG
                DB_STATE.setdefault("active_qr_orders", {})
                DB_STATE.setdefault("auto_bc", {
                    "status": False, "interval_seconds": 3600,
                    "message_type": None, "file_id": None, "text": None, "last_run": 0
                })
    except Exception:
        save_db()

def save_db():
    try:
        chat = bot.get_chat(LOG_CHANNEL_ID)
        with db_lock:
            safe_state = dict(DB_STATE)
            safe_orders = {}
            for oid, info in (safe_state.get("active_qr_orders") or {}).items():
                safe_orders[oid] = {k: v for k, v in info.items() if k != "qr_bytes"}
            safe_state["active_qr_orders"] = safe_orders
            json_data = json.dumps(safe_state, indent=2)
        if chat.pinned_message:
            bot.edit_message_text(json_data, LOG_CHANNEL_ID, chat.pinned_message.message_id)
        else:
            msg = bot.send_message(LOG_CHANNEL_ID, json_data)
            bot.pin_chat_message(LOG_CHANNEL_ID, msg.message_id)
    except Exception:
        pass

load_db()

# --- PRODUCT & UPI HELPERS ---
def get_product_amount(prod: dict) -> float:
    val = prod.get("price")
    if val is None or val == "":
        return float(DB_STATE.get("default_amount", DEFAULT_AMOUNT))
    try:
        return float(val)
    except (TypeError, ValueError):
        return float(DB_STATE.get("default_amount", DEFAULT_AMOUNT))

def build_upi_autofill_url(amount: float, note: str) -> str:
    upi_id = (DB_STATE.get("upi_id") or DEFAULT_UPI_ID).strip()
    payee = (DB_STATE.get("upi_payee_name") or DEFAULT_PAYEE_NAME).strip()
    params = {
        "pa": upi_id,
        "pn": payee,
        "am": f"{amount:.2f}",
        "cu": "INR",
        "tn": note[:60],
    }
    return "upi://pay?" + urlencode(params)

def make_qr_bytes(data_str: str) -> io.BytesIO:
    img = qrcode.make(data_str)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    buf.name = "qr.png"
    return buf

# --- CASHFREE HELPERS ---
def cashfree_base_url():
    if CASHFREE_ENV == "sandbox":
        return "https://sandbox.cashfree.com/pg"
    return "https://api.cashfree.com/pg"

def cashfree_headers():
    return {
        "Content-Type": "application/json",
        "x-api-version": CASHFREE_API_VERSION,
        "x-client-id": CASHFREE_CLIENT_ID,
        "x-client-secret": CASHFREE_CLIENT_SECRET,
    }

def create_cashfree_qr_order(user, prod):
    if not CASHFREE_CLIENT_ID or not CASHFREE_CLIENT_SECRET:
        return None, "Cashfree API keys are not configured."

    amount = get_product_amount(prod)
    order_id = f"ORD_{user.id}_{uuid.uuid4().hex[:10]}"
    expiry_dt = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=5, minutes=30))) + datetime.timedelta(hours=CASHFREE_EXPIRY_HOURS)
    expiry_iso = expiry_dt.isoformat()

    order_payload = {
        "order_id": order_id,
        "order_amount": amount,
        "order_currency": "INR",
        "order_expiry_time": expiry_iso,
        "order_note": f"Product {prod.get('name', 'Item')}"[:200],
        "customer_details": {
            "customer_id": f"tg_{user.id}",
            "customer_name": (user.first_name or "Telegram User")[:50],
            "customer_email": f"user_{user.id}@telegram.local",
            "customer_phone": "9999999999",
        },
    }

    try:
        r = requests.post(f"{cashfree_base_url()}/orders", headers=cashfree_headers(), json=order_payload, timeout=20)
        order_data = r.json()
        session_id = order_data.get("payment_session_id")
        if r.status_code not in (200, 201) or not session_id:
            return None, f"Order create failed: {order_data.get('message', r.text)}"

        pay_payload = {"payment_session_id": session_id, "payment_method": {"upi": {"channel": "qrcode"}}}
        pr = requests.post(
            f"{cashfree_base_url()}/orders/sessions",
            headers={"Content-Type": "application/json", "x-api-version": CASHFREE_API_VERSION},
            json=pay_payload,
            timeout=20,
        )
        pay_data = pr.json()
        qr_b64 = pay_data.get("data", {}).get("payload", {}).get("qrcode", "")
        if not qr_b64:
            return None, f"QR generation failed: {pay_data.get('message', pr.text)}"

        if "," in qr_b64:
            qr_b64 = qr_b64.split(",", 1)[1]
        qr_bytes = base64.b64decode(qr_b64)

        return {
            "order_id": order_id,
            "amount": amount,
            "expires_at": expiry_dt.timestamp(),
            "qr_bytes": qr_bytes,
            "warned_1m": False,
            "expired_notified": False,
            "paid": False,
            "user_id": user.id,
            "username": user.username or "unknown",
            "name": (user.first_name or "Telegram User")[:50],
            "product_id": prod["id"],
            "product_name": prod["name"],
        }, None
    except Exception as e:
        return None, str(e)

def fulfill_order(order_id):
    with db_lock:
        orders = DB_STATE.get("active_qr_orders", {})
        order = orders.get(order_id)
        if not order or order.get("paid"):
            return
        order["paid"] = True
        prod = next((p for p in DB_STATE.get("products", []) if str(p.get("id")) == str(order["product_id"])), None)
        link = prod.get("link", "No link") if prod else "No link"
        DB_STATE["buyers"].append({
            "user_id": order["user_id"],
            "name": order["name"],
            "username": order["username"],
            "product": order["product_name"],
            "date": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
        })
        _ensure_pending_dict()
        DB_STATE["pending_verifications"].pop(str(order["user_id"]), None)
    save_db()

    try:
        bot.send_message(order["user_id"], f"✅ Payment Confirmed (Cashfree)!\n\nOrder ID: {order_id}\nLink:\n🔗 {link}")
    except Exception:
        pass

def send_videos_as_album(chat_id, video_list):
    if not video_list:
        return
    if len(video_list) == 1:
        try:
            bot.send_video(chat_id, video_list[0])
        except Exception:
            pass
    else:
        for i in range(0, len(video_list), 10):
            chunk = video_list[i:i + 10]
            try:
                bot.send_media_group(chat_id, [InputMediaVideo(v) for v in chunk])
            except Exception:
                for v in chunk:
                    try:
                        bot.send_video(chat_id, v)
                    except Exception:
                        pass

# --- BACKGROUND WORKERS ---
def qr_expiry_watcher():
    while True:
        try:
            time.sleep(60)
            now = time.time()
            changed = False
            with db_lock:
                orders = DB_STATE.get("active_qr_orders", {})
                for oid, info in list(orders.items()):
                    if info.get("paid"):
                        continue
                    rem = info.get("expires_at", 0) - now
                    uid = info.get("user_id")
                    if 0 < rem <= 60 and not info.get("warned_1m"):
                        info["warned_1m"] = True
                        changed = True
                        try:
                            bot.send_message(uid, f"⚠️ QR Expiry Alert! {info['product_name']} ({oid}) expires in 1 minute.")
                        except Exception:
                            pass
                    elif rem <= 0 and not info.get("expired_notified"):
                        info["expired_notified"] = True
                        changed = True
                        try:
                            bot.send_message(uid, f"⌛ QR Expired! {oid} expired. Select the product again.")
                        except Exception:
                            pass
            if changed:
                save_db()
        except Exception:
            pass

def auto_broadcast_worker():
    while True:
        try:
            time.sleep(5)
            bc = DB_STATE.get("auto_bc", {})
            if bc.get("status"):
                interval = bc.get("interval_seconds", 3600)
                now = time.time()
                if now - bc.get("last_run", 0) >= interval:
                    DB_STATE["auto_bc"]["last_run"] = now
                    save_db()
                    m_type = bc.get("message_type")
                    f_id = bc.get("file_id")
                    txt = apply_paren_mono(bc.get("text", ""))
                    for u_id in list(DB_STATE.get("users", [])):
                        if u_id in DB_STATE.get("blocked_users", []):
                            continue
                        try:
                            if m_type == "text" or not m_type:
                                bot.send_message(u_id, txt, parse_mode="HTML")
                            elif m_type == "photo":
                                bot.send_photo(u_id, f_id, caption=txt, parse_mode="HTML")
                            elif m_type == "video":
                                bot.send_video(u_id, f_id, caption=txt, parse_mode="HTML")
                            elif m_type == "document":
                                bot.send_document(u_id, f_id, caption=txt, parse_mode="HTML")
                        except Exception:
                            pass
        except Exception:
            pass

def broadcast_to_targets(targets, msg_type, file_id, text):
    sent, failed = 0, 0
    for u_id in targets:
        if u_id in DB_STATE.get("blocked_users", []):
            continue
        try:
            if msg_type == "text" or not msg_type:
                bot.send_message(u_id, text, parse_mode="HTML")
            elif msg_type == "photo":
                bot.send_photo(u_id, file_id, caption=text, parse_mode="HTML")
            elif msg_type == "video":
                bot.send_video(u_id, file_id, caption=text, parse_mode="HTML")
            elif msg_type == "document":
                bot.send_document(u_id, file_id, caption=text, parse_mode="HTML")
            sent += 1
        except Exception:
            failed += 1
    return sent, failed

# --- BOT COMMANDS ---
@bot.message_handler(commands=['start', 'admin'])
def start_command(message):
    user_id = message.chat.id
    name = message.from_user.first_name or "User"

    if user_id not in DB_STATE["users"]:
        DB_STATE["users"].append(user_id)
        save_db()

    start_vids = DB_STATE.get("start_videos", [])
    if start_vids:
        send_videos_as_album(user_id, start_vids)

    welcome_text = DB_STATE["welcome_msg"].format(name=name)
    markup = InlineKeyboardMarkup()

    if user_id == ADMIN_ID:
        markup.row(InlineKeyboardButton("⚙️ Open Admin Panel ⚙️", callback_data="adm_open_panel"))

    products = sorted(DB_STATE.get("products", []), key=lambda x: x.get("position", 999))
    for p in products:
        price_txt = f" • ₹{get_product_amount(p):g}"
        prefix = f"{p['emoji']} " if p.get("emoji") else ""
        btn_text = f"{prefix}{p['name']}{price_txt}"[:64]
        markup.row(InlineKeyboardButton(btn_text, callback_data=f"prod_{p['id']}"))

    report_url = DB_STATE.get("report_dm_link", "").strip()
    report_btn = (
        InlineKeyboardButton("📩 Report Issue", url=report_url)
        if report_url
        else InlineKeyboardButton("📩 Report Issue", callback_data="report_issue")
    )
    markup.row(InlineKeyboardButton("🎬 How to use", callback_data="how_to_use"), report_btn)

    bot.send_message(user_id, welcome_text, reply_markup=markup)

def update_admin_panel(chat_id, text, markup):
    try:
        msg_id = admin_panel_msgs.get(chat_id)
        if msg_id:
            try:
                bot.edit_message_text(text, chat_id, msg_id, reply_markup=markup, parse_mode="HTML")
                return
            except Exception:
                pass
        msg = bot.send_message(chat_id, text, reply_markup=markup, parse_mode="HTML")
        admin_panel_msgs[chat_id] = msg.message_id
    except Exception as e:
        print(f"Admin panel error: {e}")

# --- FULL ADMIN MENUS ---
def show_main_admin_menu(chat_id):
    user_states.pop(chat_id, None)
    mode = DB_STATE.get("payment_mode", "normal").upper()
    upi_mode = DB_STATE.get("upi_mode", "autofill").upper()
    upi_id = html.escape(DB_STATE.get("upi_id", DEFAULT_UPI_ID))
    def_amt = DB_STATE.get("default_amount", DEFAULT_AMOUNT)
    report_dm = DB_STATE.get("report_dm_link", "") or "Normal (In-Bot)"

    markup = InlineKeyboardMarkup()
    markup.row(InlineKeyboardButton(f"🔀 Payment Mode: {mode} (Switch)", callback_data="adm_toggle_pay_mode"))
    markup.row(InlineKeyboardButton(f"🧩 UPI QR Type: {upi_mode} (Switch)", callback_data="adm_toggle_upi_mode"))
    markup.row(InlineKeyboardButton("✏️ Change UPI ID", callback_data="adm_set_upi_id"))
    markup.row(InlineKeyboardButton("📷 Set / Upload Direct QR", callback_data="adm_set_direct_qr"))
    markup.row(InlineKeyboardButton(f"💵 Default Amount (₹{def_amt:g})", callback_data="adm_set_default_amt"))
    markup.row(InlineKeyboardButton("🎞️ Manage Start Videos", callback_data="adm_start_vids_menu"))
    markup.row(InlineKeyboardButton("🛍️ Manage Product Buttons", callback_data="adm_prod_menu"))
    markup.row(InlineKeyboardButton("📝 Edit Welcome Text", callback_data="adm_edit_welcome"))
    markup.row(InlineKeyboardButton("🎥 Set 'How To Use' Video", callback_data="adm_set_how_vid"))
    markup.row(InlineKeyboardButton("📩 Set Report Issue DM", callback_data="adm_set_report_dm"))
    markup.row(InlineKeyboardButton("💳 Global Payment Config", callback_data="adm_pay_config_menu"))
    markup.row(InlineKeyboardButton("📣 Broadcast & Buyers Hub", callback_data="adm_bc_hub_menu"))
    markup.row(InlineKeyboardButton("👑 Special Broadcast to Buyers", callback_data="adm_buyers_bc_menu"))

    blocked_count = len(DB_STATE.get("blocked_users", []))
    if blocked_count > 0:
        markup.row(InlineKeyboardButton(f"🔓 Unblock Users ({blocked_count})", callback_data="adm_unblock_menu"))

    text = (
        f"👑 <b>Admin Control Panel</b>\n\n"
        f"• Payment Mode: {mode}\n"
        f"• UPI QR Type: {upi_mode}\n"
        f"• UPI ID: <code>{upi_id}</code>\n"
        f"• Default Amount: ₹{def_amt:g}\n"
        f"• Report Issue DM: {html.escape(report_dm)}\n"
        f"• Cashfree QR Expiry: {CASHFREE_EXPIRY_HOURS}h (1m pre-alert ON)"
    )
    update_admin_panel(chat_id, text, markup)

def show_bc_hub_menu(chat_id):
    bc_status = "🟢 ON" if DB_STATE.get("auto_bc", {}).get("status") else "🔴 OFF"
    buyers_cnt = len(DB_STATE.get("buyers", []))
    markup = InlineKeyboardMarkup()
    markup.row(InlineKeyboardButton("🚀 Send Custom Broadcast", callback_data="adm_send_custom_bc"))
    markup.row(InlineKeyboardButton(f"⏱️ Auto Timed Broadcast ({bc_status})", callback_data="adm_autobc_menu"))
    markup.row(InlineKeyboardButton(f"📦 View Buyers List ({buyers_cnt})", callback_data="adm_view_buyers_list"))
    markup.row(InlineKeyboardButton("💾 Backup & Restore Settings", callback_data="adm_backup_menu"))
    markup.row(InlineKeyboardButton("🔙 Back to Main Menu", callback_data="adm_back_panel"))
    update_admin_panel(chat_id, "📣 <b>Broadcast & Buyers Hub</b>\n\nSelect an option below:", markup)

def show_start_vids_menu(chat_id):
    vids = DB_STATE.get("start_videos", [])
    markup = InlineKeyboardMarkup()
    markup.row(InlineKeyboardButton("➕ Add Start Videos", callback_data="adm_add_start_vid"))
    markup.row(InlineKeyboardButton("⚙️ Manage / Delete Videos", callback_data="adm_del_start_vid_list"))
    markup.row(InlineKeyboardButton("🔙 Back to Main Menu", callback_data="adm_back_panel"))
    update_admin_panel(chat_id, f"🎞️ <b>Start Videos Management</b>\n\nTotal Saved Videos: {len(vids)}", markup)

def show_prod_menu(chat_id):
    markup = InlineKeyboardMarkup()
    markup.row(InlineKeyboardButton("❇️ Add New Button", callback_data="adm_add_prod"))
    markup.row(InlineKeyboardButton("✏️ Edit Details / Price / Links / Texts", callback_data="adm_prod_edit_list"))
    markup.row(InlineKeyboardButton("🔢 Change Position", callback_data="adm_prod_pos_list"))
    markup.row(InlineKeyboardButton("🎦 Add Videos", callback_data="adm_prod_add_vid_list"))
    markup.row(InlineKeyboardButton("⚙️ Manage Videos", callback_data="adm_prod_del_vid_list"))
    markup.row(InlineKeyboardButton("🗑️ Delete Button", callback_data="adm_del_prod_list"))
    markup.row(InlineKeyboardButton("🔙 Back to Main Menu", callback_data="adm_back_panel"))
    update_admin_panel(chat_id, "🛍️ <b>Product Button Management</b>", markup)

def show_autobc_menu(chat_id):
    bc = DB_STATE.get("auto_bc", {})
    status_str = "🟢 ON" if bc.get("status") else "🔴 OFF"
    interval_sec = bc.get("interval_seconds", 3600)
    markup = InlineKeyboardMarkup()
    toggle_text = "🔴 Turn OFF Auto Broadcast" if bc.get("status") else "🟢 Turn ON Auto Broadcast"
    markup.row(InlineKeyboardButton(toggle_text, callback_data="adm_autobc_toggle"))
    markup.row(InlineKeyboardButton("✏️ Set Message & Media", callback_data="adm_autobc_set_msg"))
    markup.row(InlineKeyboardButton("⏱️ Set Preset Time", callback_data="adm_autobc_set_time"))
    markup.row(InlineKeyboardButton("✍️ Set Custom Timer (Seconds)", callback_data="adm_autobc_custom_time"))
    markup.row(InlineKeyboardButton("🔙 Back to Broadcast Hub", callback_data="adm_bc_hub_menu"))
    text = f"⏱️ <b>Auto Timed Broadcast Settings</b>\n\n• Status: {status_str}\n• Interval: {interval_sec} secs"
    update_admin_panel(chat_id, text, markup)

def show_pay_config_menu(chat_id):
    markup = InlineKeyboardMarkup()
    markup.row(InlineKeyboardButton("✏️ Change UPI ID", callback_data="adm_set_upi_id"))
    markup.row(InlineKeyboardButton("📷 Set / Upload Direct QR", callback_data="adm_set_direct_qr"))
    markup.row(InlineKeyboardButton("🖼️ Set Fallback Payment Photo", callback_data="adm_set_pay_photo"))
    markup.row(InlineKeyboardButton("📝 Edit Payment Message", callback_data="adm_set_pay_msg"))
    markup.row(InlineKeyboardButton("💎 Edit Crypto Payment Message", callback_data="adm_set_crypto_msg"))
    markup.row(InlineKeyboardButton("⏳ Edit Waiting Message", callback_data="adm_set_waiting_msg"))
    markup.row(InlineKeyboardButton("❌ Edit Reject Message", callback_data="adm_set_reject_msg"))
    markup.row(InlineKeyboardButton("🔙 Back to Main Menu", callback_data="adm_back_panel"))
    update_admin_panel(chat_id, "💳 <b>Global Payment Config</b>\nTip: Wrap text in <code>(...)</code> for mono copy format.", markup)

@bot.callback_query_handler(func=lambda call: call.data == "adm_autobc_menu")
def handle_autobc_direct_click(call):
    try:
        bot.answer_callback_query(call.id)
    except Exception:
        pass
    if call.message.chat.id != ADMIN_ID:
        return
    user_states.pop(ADMIN_ID, None)
    show_autobc_menu(ADMIN_ID)

def send_normal_upi_payment(user_id, prod):
    amount = get_product_amount(prod)
    upi_url = build_upi_autofill_url(amount, f"{prod['name']} #{prod['id']}")
    pay_msg = apply_paren_mono(prod.get("pay_msg") or DB_STATE.get("payment_msg", DEFAULT_PAYMENT_MSG))
    upi_mode = DB_STATE.get("upi_mode", "autofill")
    direct_qr = DB_STATE.get("direct_qr_photo", "")
    fallback_photo = DB_STATE.get("payment_photo", "")

    markup = InlineKeyboardMarkup()
    markup.row(InlineKeyboardButton("✅ I have paid", callback_data=f"paid_{prod['id']}_upi"))
    markup.row(InlineKeyboardButton("💎 Pay with Crypto", callback_data=f"crypto_{prod['id']}"))
    markup.row(InlineKeyboardButton("🔙 Back", callback_data="back_home"))

    caption = f"<b>{html.escape(prod['name'])}</b>\n\n{pay_msg}"[:1024]

    try:
        if upi_mode == "direct_qr" and direct_qr:
            bot.send_photo(user_id, direct_qr, caption=caption, reply_markup=markup, parse_mode="HTML")
            return

        if upi_mode == "autofill":
            qr_buf = make_qr_bytes(upi_url)
            bot.send_photo(user_id, InputFile(qr_buf), caption=caption, reply_markup=markup, parse_mode="HTML")
            return

        if fallback_photo:
            bot.send_photo(user_id, fallback_photo, caption=caption, reply_markup=markup, parse_mode="HTML")
            return

        bot.send_message(user_id, caption, reply_markup=markup, parse_mode="HTML")
    except Exception as e:
        print(f"[send_normal_upi_payment ERROR] {repr(e)}")
        bot.send_message(user_id, caption, reply_markup=markup)

@bot.callback_query_handler(func=lambda call: True)
def handle_callbacks(call):
    try:
        bot.answer_callback_query(call.id)
    except Exception:
        pass

    user_id = call.message.chat.id
    data = call.data or ""
    msg_id = call.message.message_id

    if data == "adm_open_panel" and user_id == ADMIN_ID:
        try:
            bot.delete_message(user_id, msg_id)
        except Exception:
            pass
        show_main_admin_menu(ADMIN_ID)
        return

    if data == "del_msg":
        try:
            bot.delete_message(user_id, msg_id)
        except Exception:
            pass
        return

    if data == "back_home":
        try:
            bot.delete_message(user_id, msg_id)
        except Exception:
            pass
        start_command(call.message)
        return

    elif data == "how_to_use":
        vid = DB_STATE.get("how_to_use_video", "")
        if vid:
            bot.send_video(user_id, vid, caption="🎥 Here is how to use the bot!")
        else:
            bot.send_message(user_id, "ℹ️ Instructions video not set yet.")

    elif data == "report_issue":
        bot.send_message(user_id, "📝 Please type your issue below. Admin will reply soon:")
        user_states[user_id] = "WAITING_REPORT"

    elif data.startswith("prod_"):
        prod_id = data[len("prod_"):]
        prod = next((p for p in DB_STATE.get("products", []) if str(p.get("id")) == str(prod_id)), None)
        if not prod:
            bot.send_message(user_id, "⚠️ This product button is no longer available. Please send /start.")
            return

        try:
            if prod.get("videos"):
                send_videos_as_album(user_id, prod["videos"])
        except Exception as e:
            print(f"[prod videos error] {e}")

        if DB_STATE.get("payment_mode", "normal") == "cashfree":
            qr_info, err = create_cashfree_qr_order(call.from_user, prod)
            if err:
                bot.send_message(user_id, f"⚠️ Cashfree QR error: {err}")
                return
            oid = qr_info["order_id"]
            with db_lock:
                DB_STATE["active_qr_orders"][oid] = {k: v for k, v in qr_info.items() if k != "qr_bytes"}
            save_db()

            exp_str = datetime.datetime.fromtimestamp(qr_info["expires_at"]).strftime("%Y-%m-%d %H:%M")
            markup = InlineKeyboardMarkup()
            markup.row(InlineKeyboardButton("🔄 Check Payment Status", callback_data=f"cf_check_{oid}"))
            markup.row(InlineKeyboardButton("💎 Pay with Crypto", callback_data=f"crypto_{prod['id']}"))
            markup.row(InlineKeyboardButton("🔙 Back", callback_data="back_home"))

            bot.send_photo(
                user_id,
                InputFile(io.BytesIO(qr_info["qr_bytes"])),
                caption=(
                    f"<b>{html.escape(prod['name'])}</b>\n\n"
                    f"💳 Cashfree Dynamic QR\n"
                    f"💰 Amount: ₹{qr_info['amount']:g}\n"
                    f"🆔 Order ID: <code>{oid}</code>\n"
                    f"⏳ Valid until: {exp_str}"
                ),
                reply_markup=markup,
                parse_mode="HTML",
            )
            return

        try:
            send_normal_upi_payment(user_id, prod)
        except Exception as e:
            print(f"[normal upi error] {repr(e)}")
            bot.send_message(user_id, "⚠️ Failed to generate payment QR. Please try again.")

    elif data.startswith("cf_check_"):
        oid = data[len("cf_check_"):]
        try:
            r = requests.get(f"{cashfree_base_url()}/orders/{oid}", headers=cashfree_headers(), timeout=15)
            status = r.json().get("order_status", "UNKNOWN")
            if status == "PAID":
                fulfill_order(oid)
            else:
                bot.send_message(user_id, f"⏳ Order {oid} status: {status}")
        except Exception as e:
            bot.send_message(user_id, f"⚠️ Status check failed: {e}")

    elif data.startswith("crypto_"):
        prod_id = data[len("crypto_"):]
        prod = next((p for p in DB_STATE.get("products", []) if str(p.get("id")) == str(prod_id)), None)
        prod_title = f"📌 <b>Product:</b> {html.escape(prod['name'])}\n\n" if prod else ""
        crypto_text = apply_paren_mono((prod.get("crypto_msg") if prod else "") or DB_STATE.get("crypto_pay_msg", DEFAULT_CRYPTO_PAY_MSG))
        markup = InlineKeyboardMarkup()
        markup.row(InlineKeyboardButton("✅ I have paid", callback_data=f"paid_{prod_id}_binance"))
        markup.row(InlineKeyboardButton("🔙 Back", callback_data="back_home"))
        bot.send_message(user_id, f"{prod_title}{crypto_text}", reply_markup=markup, parse_mode="HTML")

    elif data.startswith("paid_"):
        rem = get_pending_remaining(user_id)
        if rem > 0:
            bot.send_message(user_id, build_pending_msg(rem))
            return
        parts = data.split("_")
        prod_id = parts[1] if len(parts) > 1 else ""
        pay_type = parts[2] if len(parts) > 2 else "upi"
        bot.send_message(user_id, "📸 Please send your payment screenshot.")
        user_states[user_id] = f"WAITING_SCREENSHOT_{prod_id}_{pay_type}"

    # --- ADMIN CALLBACKS ---
    if user_id == ADMIN_ID:
        if data == "adm_back_panel":
            show_main_admin_menu(ADMIN_ID)
        elif data == "adm_bc_hub_menu":
            user_states.pop(ADMIN_ID, None)
            show_bc_hub_menu(ADMIN_ID)
        elif data == "adm_toggle_pay_mode":
            cur = DB_STATE.get("payment_mode", "normal")
            DB_STATE["payment_mode"] = "cashfree" if cur == "normal" else "normal"
            save_db()
            show_main_admin_menu(ADMIN_ID)
        elif data == "adm_toggle_upi_mode":
            cur = DB_STATE.get("upi_mode", "autofill")
            DB_STATE["upi_mode"] = "direct_qr" if cur == "autofill" else "autofill"
            save_db()
            show_main_admin_menu(ADMIN_ID)
        elif data == "adm_set_upi_id":
            user_states[ADMIN_ID] = "ADM_SET_UPI_ID"
            update_admin_panel(ADMIN_ID, f"✏️ Current UPI ID: <code>{html.escape(DB_STATE.get('upi_id', DEFAULT_UPI_ID))}</code>\n\nSend new UPI ID:", InlineKeyboardMarkup().row(InlineKeyboardButton("🔙 Back", callback_data="adm_back_panel")))
        elif data == "adm_set_direct_qr":
            user_states[ADMIN_ID] = "ADM_SET_DIRECT_QR"
            update_admin_panel(ADMIN_ID, "📷 Send the Direct QR Photo to save:", InlineKeyboardMarkup().row(InlineKeyboardButton("🔙 Back", callback_data="adm_back_panel")))
        elif data == "adm_set_default_amt":
            user_states[ADMIN_ID] = "ADM_SET_DEFAULT_AMT"
            update_admin_panel(ADMIN_ID, f"💵 Current Default Amount: ₹{DB_STATE.get('default_amount', DEFAULT_AMOUNT):g}\n\nSend new default amount:", InlineKeyboardMarkup().row(InlineKeyboardButton("🔙 Back", callback_data="adm_back_panel")))
        elif data == "adm_set_report_dm":
            user_states[ADMIN_ID] = "ADM_SET_REPORT_DM"
            cur_dm = DB_STATE.get("report_dm_link", "") or "Normal (In-Bot)"
            markup = InlineKeyboardMarkup()
            if DB_STATE.get("report_dm_link"):
                markup.row(InlineKeyboardButton("🔄 Reset to Normal (In-Bot)", callback_data="adm_clear_report_dm"))
            markup.row(InlineKeyboardButton("🔙 Back", callback_data="adm_back_panel"))
            update_admin_panel(
                ADMIN_ID,
                f"📩 <b>Report Issue DM Setting</b>\n\nCurrent: {html.escape(cur_dm)}\n\nSend your <code>@username</code>, Telegram ID, or link (or send <code>clear</code> to keep normal in-bot report):",
                markup,
            )
        elif data == "adm_clear_report_dm":
            DB_STATE["report_dm_link"] = ""
            save_db()
            show_main_admin_menu(ADMIN_ID)
        elif data == "adm_start_vids_menu":
            show_start_vids_menu(ADMIN_ID)
        elif data == "adm_add_start_vid":
            user_states[ADMIN_ID] = "ADM_ADD_START_VID_MULTIPLE"
            markup = InlineKeyboardMarkup()
            markup.row(InlineKeyboardButton("✅ Done Adding Videos", callback_data="adm_finish_start_vids"))
            markup.row(InlineKeyboardButton("🔙 Cancel & Back", callback_data="adm_start_vids_menu"))
            update_admin_panel(ADMIN_ID, "📥 Send or forward start videos one by one or as an album.\nClick 'Done' when finished:", markup)
        elif data == "adm_finish_start_vids":
            show_start_vids_menu(ADMIN_ID)
        elif data == "adm_del_start_vid_list":
            markup = InlineKeyboardMarkup()
            vids = DB_STATE.get("start_videos", [])
            for idx, _ in enumerate(vids):
                markup.row(
                    InlineKeyboardButton(f"👀 Play Vid {idx + 1}", callback_data=f"sv_see_{idx}"),
                    InlineKeyboardButton(f"🗑️ Delete Vid {idx + 1}", callback_data=f"sv_del_{idx}")
                )
            if vids:
                markup.row(InlineKeyboardButton("💥 Delete All Start Videos", callback_data="sv_del_all"))
            markup.row(InlineKeyboardButton("🔙 Back to Videos Menu", callback_data="adm_start_vids_menu"))
            update_admin_panel(ADMIN_ID, "⚙️ Manage Start Videos:", markup)
        elif data.startswith("sv_see_"):
            idx = int(data.replace("sv_see_", ""))
            vids = DB_STATE.get("start_videos", [])
            if 0 <= idx < len(vids):
                m = InlineKeyboardMarkup().row(InlineKeyboardButton("❌ Close Media", callback_data="del_msg"))
                bot.send_video(ADMIN_ID, vids[idx], caption=f"🎥 Start Video {idx + 1}", reply_markup=m)
        elif data.startswith("sv_del_"):
            if data == "sv_del_all":
                DB_STATE["start_videos"] = []
            else:
                idx = int(data.replace("sv_del_", ""))
                vids = DB_STATE.get("start_videos", [])
                if 0 <= idx < len(vids):
                    vids.pop(idx)
            save_db()
            call.data = "adm_del_start_vid_list"
            handle_callbacks(call)
        elif data == "adm_edit_welcome":
            user_states[ADMIN_ID] = "ADM_EDIT_WELCOME"
            update_admin_panel(ADMIN_ID, "📝 Send new welcome message (use {name}):", InlineKeyboardMarkup().row(InlineKeyboardButton("🔙 Back", callback_data="adm_back_panel")))
        elif data == "adm_set_how_vid":
            user_states[ADMIN_ID] = "ADM_SET_HOW_VID"
            update_admin_panel(ADMIN_ID, "🎥 Send 'How To Use' video:", InlineKeyboardMarkup().row(InlineKeyboardButton("🔙 Back", callback_data="adm_back_panel")))
        elif data == "adm_pay_config_menu":
            show_pay_config_menu(ADMIN_ID)
        elif data == "adm_set_pay_photo":
            user_states[ADMIN_ID] = "ADM_SET_PAY_PHOTO"
            update_admin_panel(ADMIN_ID, "🖼️ Send fallback payment photo:", InlineKeyboardMarkup().row(InlineKeyboardButton("🔙 Back", callback_data="adm_pay_config_menu")))
        elif data == "adm_set_pay_msg":
            user_states[ADMIN_ID] = "ADM_SET_PAY_MSG"
            update_admin_panel(ADMIN_ID, "📝 Send global payment instructions text (wrap in <code>(...)</code> for mono copy):", InlineKeyboardMarkup().row(InlineKeyboardButton("🔙 Back", callback_data="adm_pay_config_menu")))
        elif data == "adm_set_crypto_msg":
            user_states[ADMIN_ID] = "ADM_SET_CRYPTO_MSG"
            update_admin_panel(ADMIN_ID, "💎 Send global crypto payment message (wrap in <code>(...)</code> for mono copy):", InlineKeyboardMarkup().row(InlineKeyboardButton("🔙 Back", callback_data="adm_pay_config_menu")))
        elif data == "adm_set_waiting_msg":
            user_states[ADMIN_ID] = "ADM_SET_WAITING_MSG"
            update_admin_panel(ADMIN_ID, "⏳ Send waiting verification message text:", InlineKeyboardMarkup().row(InlineKeyboardButton("🔙 Back", callback_data="adm_pay_config_menu")))
        elif data == "adm_set_reject_msg":
            user_states[ADMIN_ID] = "ADM_SET_REJECT_MSG"
            update_admin_panel(ADMIN_ID, "❌ Send reject message text:", InlineKeyboardMarkup().row(InlineKeyboardButton("🔙 Back", callback_data="adm_pay_config_menu")))
        elif data == "adm_prod_menu":
            show_prod_menu(ADMIN_ID)
        elif data == "adm_add_prod":
            user_states[ADMIN_ID] = "ADM_ADD_PROD_NAME"
            update_admin_panel(ADMIN_ID, f"✍️ Enter New Button Name (default ₹{DB_STATE.get('default_amount', DEFAULT_AMOUNT):g}):", InlineKeyboardMarkup().row(InlineKeyboardButton("🔙 Cancel", callback_data="adm_prod_menu")))
        elif data == "adm_prod_edit_list":
            markup = InlineKeyboardMarkup()
            for p in DB_STATE.get("products", []):
                markup.row(InlineKeyboardButton(f"{p['name']} (₹{get_product_amount(p):g})", callback_data=f"adm_p_edit_{p['id']}"))
            markup.row(InlineKeyboardButton("🔙 Back", callback_data="adm_prod_menu"))
            update_admin_panel(ADMIN_ID, "📌 Select a product to edit:", markup)
        elif data.startswith("adm_p_edit_"):
            p_id = data[len("adm_p_edit_"):]
            prod = next((p for p in DB_STATE["products"] if str(p.get("id")) == str(p_id)), None)
            amt = get_product_amount(prod) if prod else DEFAULT_AMOUNT
            markup = InlineKeyboardMarkup()
            markup.row(InlineKeyboardButton(f"💰 Edit Price (₹{amt:g})", callback_data=f"adm_ped_price_{p_id}"))
            markup.row(InlineKeyboardButton("🔗 Edit Delivery Link", callback_data=f"adm_ped_link_{p_id}"))
            markup.row(InlineKeyboardButton("✏️ Edit Name", callback_data=f"adm_ped_name_{p_id}"))
            markup.row(InlineKeyboardButton("💳 Edit Normal Pay Text", callback_data=f"adm_ped_paym_{p_id}"))
            markup.row(InlineKeyboardButton("💎 Edit Crypto Pay Text", callback_data=f"adm_ped_cryptom_{p_id}"))
            markup.row(InlineKeyboardButton("🔙 Back", callback_data="adm_prod_edit_list"))
            update_admin_panel(ADMIN_ID, f"✏️ Editing {html.escape(prod['name']) if prod else p_id}:", markup)
        elif data.startswith("adm_ped_price_"):
            p_id = data[len("adm_ped_price_"):]
            user_states[ADMIN_ID] = f"EDIT_P_PRICE_{p_id}"
            update_admin_panel(ADMIN_ID, "💰 Send product price in INR (e.g. 98):", InlineKeyboardMarkup().row(InlineKeyboardButton("🔙 Back", callback_data=f"adm_p_edit_{p_id}")))
        elif data.startswith("adm_ped_link_"):
            p_id = data[len("adm_ped_link_"):]
            user_states[ADMIN_ID] = f"EDIT_P_LINK_{p_id}"
            update_admin_panel(ADMIN_ID, "🔗 Send new delivery link:", InlineKeyboardMarkup().row(InlineKeyboardButton("🔙 Back", callback_data=f"adm_p_edit_{p_id}")))
        elif data.startswith("adm_ped_name_"):
            p_id = data[len("adm_ped_name_"):]
            user_states[ADMIN_ID] = f"EDIT_P_NAME_{p_id}"
            update_admin_panel(ADMIN_ID, "✏️ Send new button name:", InlineKeyboardMarkup().row(InlineKeyboardButton("🔙 Back", callback_data=f"adm_p_edit_{p_id}")))
        elif data.startswith("adm_ped_paym_"):
            p_id = data[len("adm_ped_paym_"):]
            user_states[ADMIN_ID] = f"EDIT_P_PAYM_{p_id}"
            update_admin_panel(ADMIN_ID, "💳 Send custom normal payment text (wrap in <code>(...)</code> for mono):", InlineKeyboardMarkup().row(InlineKeyboardButton("🔙 Back", callback_data=f"adm_p_edit_{p_id}")))
        elif data.startswith("adm_ped_cryptom_"):
            p_id = data[len("adm_ped_cryptom_"):]
            user_states[ADMIN_ID] = f"EDIT_P_CRYPTOM_{p_id}"
            update_admin_panel(ADMIN_ID, "💎 Send custom crypto payment text (wrap in <code>(...)</code> for mono):", InlineKeyboardMarkup().row(InlineKeyboardButton("🔙 Back", callback_data=f"adm_p_edit_{p_id}")))
        elif data == "adm_prod_pos_list":
            markup = InlineKeyboardMarkup()
            for idx, p in enumerate(sorted(DB_STATE.get("products", []), key=lambda x: x.get("position", 999))):
                markup.row(InlineKeyboardButton(f"🔢 #{idx + 1} ➡️ {p['name']}", callback_data=f"adm_p_pos_{p['id']}"))
            markup.row(InlineKeyboardButton("🔙 Back", callback_data="adm_prod_menu"))
            update_admin_panel(ADMIN_ID, "🔢 Select a button to change its position:", markup)
        elif data.startswith("adm_p_pos_"):
            p_id = data[len("adm_p_pos_"):]
            user_states[ADMIN_ID] = f"EDIT_P_POS_{p_id}"
            update_admin_panel(ADMIN_ID, "🔢 Enter new serial/position number:", InlineKeyboardMarkup().row(InlineKeyboardButton("🔙 Back", callback_data="adm_prod_pos_list")))
        elif data == "adm_prod_add_vid_list":
            markup = InlineKeyboardMarkup()
            for p in DB_STATE.get("products", []):
                markup.row(InlineKeyboardButton(f"🎦 Add Videos: {p['name']}", callback_data=f"adm_p_addvid_{p['id']}"))
            markup.row(InlineKeyboardButton("🔙 Back", callback_data="adm_prod_menu"))
            update_admin_panel(ADMIN_ID, "📌 Select a product to add videos:", markup)
        elif data.startswith("adm_p_addvid_"):
            p_id = data[len("adm_p_addvid_"):]
            user_states[ADMIN_ID] = f"ADM_UPL_PROD_VID_MULTIPLE_{p_id}"
            markup = InlineKeyboardMarkup()
            markup.row(InlineKeyboardButton("✅ Done Adding Videos", callback_data=f"adm_p_finish_{p_id}"))
            markup.row(InlineKeyboardButton("🔙 Cancel & Back", callback_data="adm_prod_add_vid_list"))
            update_admin_panel(ADMIN_ID, "📥 Send or forward videos for this product.\nClick 'Done' when finished:", markup)
        elif data.startswith("adm_p_finish_"):
            show_prod_menu(ADMIN_ID)
        elif data == "adm_prod_del_vid_list":
            markup = InlineKeyboardMarkup()
            for p in DB_STATE.get("products", []):
                v_cnt = len(p.get("videos", []))
                markup.row(InlineKeyboardButton(f"⚙️ Videos ({v_cnt}): {p['name']}", callback_data=f"adm_p_mngv_{p['id']}"))
            markup.row(InlineKeyboardButton("🔙 Back", callback_data="adm_prod_menu"))
            update_admin_panel(ADMIN_ID, "📌 Select a product to manage/delete videos:", markup)
        elif data.startswith("adm_p_mngv_"):
            p_id = data[len("adm_p_mngv_"):]
            prod = next((p for p in DB_STATE["products"] if str(p.get("id")) == str(p_id)), None)
            if prod:
                markup = InlineKeyboardMarkup()
                vids = prod.get("videos", [])
                for idx, _ in enumerate(vids):
                    markup.row(
                        InlineKeyboardButton(f"👀 Play {idx + 1}", callback_data=f"pv_see_{p_id}_{idx}"),
                        InlineKeyboardButton(f"🗑️ Del {idx + 1}", callback_data=f"pv_del_{p_id}_{idx}")
                    )
                if vids:
                    markup.row(InlineKeyboardButton("💥 Delete All Videos", callback_data=f"pv_dall_{p_id}"))
                markup.row(InlineKeyboardButton("🔙 Back", callback_data="adm_prod_del_vid_list"))
                update_admin_panel(ADMIN_ID, f"🎦 Manage videos for '{html.escape(prod['name'])}':", markup)
        elif data.startswith("pv_see_"):
            _, _, p_id, idx_str = data.split("_", 3)
            idx = int(idx_str)
            prod = next((p for p in DB_STATE["products"] if str(p.get("id")) == str(p_id)), None)
            if prod and 0 <= idx < len(prod.get("videos", [])):
                m = InlineKeyboardMarkup().row(InlineKeyboardButton("❌ Close Media", callback_data="del_msg"))
                bot.send_video(ADMIN_ID, prod["videos"][idx], caption=f"🎥 Video {idx + 1} of '{prod['name']}'", reply_markup=m)
        elif data.startswith("pv_del_"):
            _, _, p_id, idx_str = data.split("_", 3)
            idx = int(idx_str)
            prod = next((p for p in DB_STATE["products"] if str(p.get("id")) == str(p_id)), None)
            if prod and 0 <= idx < len(prod.get("videos", [])):
                prod["videos"].pop(idx)
                save_db()
            call.data = f"adm_p_mngv_{p_id}"
            handle_callbacks(call)
        elif data.startswith("pv_dall_"):
            p_id = data[len("pv_dall_"):]
            prod = next((p for p in DB_STATE["products"] if str(p.get("id")) == str(p_id)), None)
            if prod:
                prod["videos"] = []
                save_db()
            call.data = f"adm_p_mngv_{p_id}"
            handle_callbacks(call)
        elif data == "adm_del_prod_list":
            markup = InlineKeyboardMarkup()
            for p in DB_STATE.get("products", []):
                markup.row(InlineKeyboardButton(f"🗑️ {p['name']}", callback_data=f"adm_del_p_{p['id']}"))
            markup.row(InlineKeyboardButton("🔙 Back", callback_data="adm_prod_menu"))
            update_admin_panel(ADMIN_ID, "🗑️ Select a button to delete:", markup)
        elif data.startswith("adm_del_p_"):
            p_id = data[len("adm_del_p_"):]
            DB_STATE["products"] = [p for p in DB_STATE["products"] if str(p.get("id")) != str(p_id)]
            save_db()
            show_prod_menu(ADMIN_ID)
        elif data == "adm_send_custom_bc":
            user_states[ADMIN_ID] = "ADM_CUSTOM_BC"
            update_admin_panel(ADMIN_ID, "🚀 Send message/media to broadcast to all users:", InlineKeyboardMarkup().row(InlineKeyboardButton("🔙 Back", callback_data="adm_bc_hub_menu")))
        elif data == "adm_buyers_bc_menu":
            user_states[ADMIN_ID] = "ADM_BUYERS_BC"
            update_admin_panel(ADMIN_ID, "👑 Send message/media to broadcast to buyers:", InlineKeyboardMarkup().row(InlineKeyboardButton("🔙 Back", callback_data="adm_back_panel")))
        elif data == "adm_autobc_toggle":
            DB_STATE["auto_bc"]["status"] = not DB_STATE["auto_bc"].get("status", False)
            save_db()
            show_autobc_menu(ADMIN_ID)
        elif data == "adm_autobc_set_msg":
            user_states[ADMIN_ID] = "ADM_AUTOBC_MSG"
            update_admin_panel(ADMIN_ID, "✏️ Send auto-broadcast message/media:", InlineKeyboardMarkup().row(InlineKeyboardButton("🔙 Back", callback_data="adm_autobc_menu")))
        elif data == "adm_autobc_set_time":
            markup = InlineKeyboardMarkup()
            markup.row(InlineKeyboardButton("10m", callback_data="adm_ab_t_600"), InlineKeyboardButton("30m", callback_data="adm_ab_t_1800"), InlineKeyboardButton("1h", callback_data="adm_ab_t_3600"))
            markup.row(InlineKeyboardButton("6h", callback_data="adm_ab_t_21600"), InlineKeyboardButton("24h", callback_data="adm_ab_t_86400"))
            markup.row(InlineKeyboardButton("🔙 Back", callback_data="adm_autobc_menu"))
            update_admin_panel(ADMIN_ID, "⏱️ Select preset interval:", markup)
        elif data.startswith("adm_ab_t_"):
            DB_STATE["auto_bc"]["interval_seconds"] = int(data[len("adm_ab_t_"):])
            save_db()
            show_autobc_menu(ADMIN_ID)
        elif data == "adm_autobc_custom_time":
            user_states[ADMIN_ID] = "ADM_AUTOBC_CUSTOM_TIME"
            update_admin_panel(ADMIN_ID, "✍️ Send interval in seconds:", InlineKeyboardMarkup().row(InlineKeyboardButton("🔙 Back", callback_data="adm_autobc_menu")))
        elif data == "adm_view_buyers_list":
            buyers = DB_STATE.get("buyers", [])[-20:]
            txt = "📦 <b>Recent Buyers</b>\n\n" + ("\n".join(f"• <code>{b['user_id']}</code> — {html.escape(str(b['product']))} ({b['date']})" for b in buyers) or "No buyers yet.")
            update_admin_panel(ADMIN_ID, txt, InlineKeyboardMarkup().row(InlineKeyboardButton("🔙 Back", callback_data="adm_bc_hub_menu")))
        elif data == "adm_backup_menu":
            markup = InlineKeyboardMarkup()
            markup.row(InlineKeyboardButton("📤 Export JSON Backup", callback_data="adm_backup_export"))
            markup.row(InlineKeyboardButton("📥 Restore JSON Backup", callback_data="adm_backup_restore"))
            markup.row(InlineKeyboardButton("🔙 Back", callback_data="adm_bc_hub_menu"))
            update_admin_panel(ADMIN_ID, "💾 <b>Backup & Restore</b>", markup)
        elif data == "adm_backup_export":
            buf = io.BytesIO(json.dumps(DB_STATE, indent=2).encode("utf-8"))
            buf.name = "bot_backup.json"
            bot.send_document(ADMIN_ID, buf, caption="💾 Bot settings backup")
        elif data == "adm_backup_restore":
            user_states[ADMIN_ID] = "ADM_RESTORE_JSON"
            update_admin_panel(ADMIN_ID, "📥 Send backup JSON file (.json) or JSON text:", InlineKeyboardMarkup().row(InlineKeyboardButton("🔙 Back", callback_data="adm_backup_menu")))
        elif data == "adm_unblock_menu":
            markup = InlineKeyboardMarkup()
            for uid in DB_STATE.get("blocked_users", [])[:20]:
                markup.row(InlineKeyboardButton(f"🔓 Unblock {uid}", callback_data=f"adm_unblock_{uid}"))
            markup.row(InlineKeyboardButton("🔙 Back", callback_data="adm_back_panel"))
            update_admin_panel(ADMIN_ID, "🔓 Blocked Users", markup)
        elif data.startswith("adm_unblock_"):
            uid = int(data[len("adm_unblock_"):])
            if uid in DB_STATE.get("blocked_users", []):
                DB_STATE["blocked_users"].remove(uid)
                save_db()
            show_main_admin_menu(ADMIN_ID)
        elif data.startswith("adm_confirm_"):
            _, _, prod_id, buyer_id_str = data.split("_", 3)
            buyer_id = int(buyer_id_str)
            prod = next((p for p in DB_STATE["products"] if str(p.get("id")) == str(prod_id)), None)
            link = prod.get("link", "No link") if prod else "No link"
            DB_STATE["buyers"].append({
                "user_id": buyer_id,
                "product": prod["name"] if prod else prod_id,
                "date": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
            })
            clear_pending_user(buyer_id)
            save_db()
            try:
                bot.send_message(buyer_id, f"✅ Payment Approved!\n\nLink:\n🔗 {link}")
            except Exception:
                pass
            bot.edit_message_caption(f"{call.message.caption or ''}\n\n✅ Confirmed for {buyer_id}", ADMIN_ID, msg_id)
        elif data.startswith("adm_reject_"):
            buyer_id = int(data.split("_", 2)[2])
            clear_pending_user(buyer_id)
            save_db()
            try:
                bot.send_message(buyer_id, DB_STATE.get("reject_msg", DEFAULT_REJECT_MSG))
            except Exception:
                pass
            bot.edit_message_caption(f"{call.message.caption or ''}\n\n❌ Rejected {buyer_id}", ADMIN_ID, msg_id)
        elif data.startswith("adm_block_"):
            buyer_id = int(data.split("_", 2)[2])
            clear_pending_user(buyer_id)
            if buyer_id not in DB_STATE["blocked_users"]:
                DB_STATE["blocked_users"].append(buyer_id)
            save_db()
            bot.edit_message_caption(f"{call.message.caption or ''}\n\n🚫 Blocked {buyer_id}", ADMIN_ID, msg_id)

@bot.message_handler(content_types=['photo', 'video', 'text', 'document'])
def handle_all_inputs(message):
    user_id = message.chat.id
    if user_id in DB_STATE.get("blocked_users", []):
        return

    state = user_states.get(user_id, "")
    if user_id == ADMIN_ID and state:
        try:
            bot.delete_message(ADMIN_ID, message.message_id)
        except Exception:
            pass

        if state == "ADM_SET_UPI_ID" and message.text:
            DB_STATE["upi_id"] = message.text.strip()
            save_db()
            show_main_admin_menu(ADMIN_ID)
            return
        elif state == "ADM_SET_DIRECT_QR" and message.content_type == "photo":
            DB_STATE["direct_qr_photo"] = message.photo[-1].file_id
            DB_STATE["upi_mode"] = "direct_qr"
            save_db()
            show_main_admin_menu(ADMIN_ID)
            return
        elif state == "ADM_SET_DEFAULT_AMT" and message.text:
            try:
                amt = float(message.text.strip())
                if amt > 0:
                    DB_STATE["default_amount"] = amt
                    save_db()
            except ValueError:
                pass
            show_main_admin_menu(ADMIN_ID)
            return
        elif state == "ADM_SET_REPORT_DM" and message.text:
            DB_STATE["report_dm_link"] = normalize_dm_url(message.text)
            save_db()
            show_main_admin_menu(ADMIN_ID)
            return
        elif state == "ADM_ADD_START_VID_MULTIPLE" and message.content_type == "video":
            DB_STATE.setdefault("start_videos", []).append(message.video.file_id)
            save_db()
            markup = InlineKeyboardMarkup()
            markup.row(InlineKeyboardButton("✅ Done Adding Videos", callback_data="adm_finish_start_vids"))
            markup.row(InlineKeyboardButton("🔙 Cancel & Back", callback_data="adm_start_vids_menu"))
            update_admin_panel(ADMIN_ID, f"📥 Send more start videos!\n\n✅ Total added: {len(DB_STATE['start_videos'])}", markup)
            return
        elif state.startswith("ADM_UPL_PROD_VID_MULTIPLE_") and message.content_type == "video":
            p_id = state[len("ADM_UPL_PROD_VID_MULTIPLE_"):]
            prod = next((p for p in DB_STATE["products"] if str(p.get("id")) == str(p_id)), None)
            if prod:
                prod.setdefault("videos", []).append(message.video.file_id)
                save_db()
                markup = InlineKeyboardMarkup()
                markup.row(InlineKeyboardButton("✅ Done Adding Videos", callback_data=f"adm_p_finish_{p_id}"))
                markup.row(InlineKeyboardButton("🔙 Back to Button Menu", callback_data="adm_prod_menu"))
                update_admin_panel(ADMIN_ID, f"📥 Send more videos for '{html.escape(prod['name'])}'!\n\n✅ Total added: {len(prod['videos'])}", markup)
            return
        elif state == "ADM_EDIT_WELCOME" and message.text:
            DB_STATE["welcome_msg"] = message.text
            save_db()
            show_main_admin_menu(ADMIN_ID)
            return
        elif state == "ADM_SET_HOW_VID" and message.content_type == "video":
            DB_STATE["how_to_use_video"] = message.video.file_id
            save_db()
            show_main_admin_menu(ADMIN_ID)
            return
        elif state == "ADM_SET_PAY_PHOTO" and message.content_type == "photo":
            DB_STATE["payment_photo"] = message.photo[-1].file_id
            save_db()
            show_pay_config_menu(ADMIN_ID)
            return
        elif state == "ADM_SET_PAY_MSG" and message.text:
            DB_STATE["payment_msg"] = apply_paren_mono(message.text)
            save_db()
            show_pay_config_menu(ADMIN_ID)
            return
        elif state == "ADM_SET_CRYPTO_MSG" and message.text:
            DB_STATE["crypto_pay_msg"] = apply_paren_mono(message.text)
            save_db()
            show_pay_config_menu(ADMIN_ID)
            return
        elif state == "ADM_SET_WAITING_MSG" and message.text:
            DB_STATE["waiting_msg"] = message.text.strip()
            save_db()
            show_pay_config_menu(ADMIN_ID)
            return
        elif state == "ADM_SET_REJECT_MSG" and message.text:
            DB_STATE["reject_msg"] = message.text.strip()
            save_db()
            show_pay_config_menu(ADMIN_ID)
            return
        elif state == "ADM_ADD_PROD_NAME" and message.text:
            new_id = str(uuid.uuid4().hex[:8])
            def_amt = DB_STATE.get("default_amount", DEFAULT_AMOUNT)
            name = message.text.strip()
            DB_STATE["products"].append({
                "id": new_id,
                "name": name,
                "emoji": "",
                "price": def_amt,
                "videos": [],
                "link": "https://example.com",
                "position": len(DB_STATE["products"]) + 1,
                "pay_msg": "",
                "crypto_msg": "",
            })
            save_db()
            user_states[user_id] = f"ADM_ADD_PROD_LINK_{new_id}"
            update_admin_panel(ADMIN_ID, f"✅ Created {html.escape(name)} (₹{def_amt:g}). Now send delivery link:", InlineKeyboardMarkup().row(InlineKeyboardButton("🔙 Cancel", callback_data="adm_prod_menu")))
            return
        elif state.startswith("ADM_ADD_PROD_LINK_") and message.text:
            p_id = state[len("ADM_ADD_PROD_LINK_"):]
            prod = next((p for p in DB_STATE["products"] if str(p.get("id")) == str(p_id)), None)
            if prod:
                prod["link"] = message.text.strip()
                save_db()
            show_main_admin_menu(ADMIN_ID)
            return
        elif state.startswith("EDIT_P_PRICE_") and message.text:
            p_id = state[len("EDIT_P_PRICE_"):]
            prod = next((p for p in DB_STATE["products"] if str(p.get("id")) == str(p_id)), None)
            if prod:
                try:
                    amt = float(message.text.strip())
                    if amt > 0:
                        prod["price"] = amt
                        save_db()
                except ValueError:
                    pass
            show_main_admin_menu(ADMIN_ID)
            return
        elif state.startswith("EDIT_P_LINK_") and message.text:
            p_id = state[len("EDIT_P_LINK_"):]
            prod = next((p for p in DB_STATE["products"] if str(p.get("id")) == str(p_id)), None)
            if prod:
                prod["link"] = message.text.strip()
                save_db()
            show_main_admin_menu(ADMIN_ID)
            return
        elif state.startswith("EDIT_P_NAME_") and message.text:
            p_id = state[len("EDIT_P_NAME_"):]
            prod = next((p for p in DB_STATE["products"] if str(p.get("id")) == str(p_id)), None)
            if prod:
                prod["name"] = message.text.strip()
                save_db()
            show_main_admin_menu(ADMIN_ID)
            return
        elif state.startswith("EDIT_P_PAYM_") and message.text:
            p_id = state[len("EDIT_P_PAYM_"):]
            prod = next((p for p in DB_STATE["products"] if str(p.get("id")) == str(p_id)), None)
            if prod:
                prod["pay_msg"] = apply_paren_mono(message.text)
                save_db()
            show_main_admin_menu(ADMIN_ID)
            return
        elif state.startswith("EDIT_P_CRYPTOM_") and message.text:
            p_id = state[len("EDIT_P_CRYPTOM_"):]
            prod = next((p for p in DB_STATE["products"] if str(p.get("id")) == str(p_id)), None)
            if prod:
                prod["crypto_msg"] = apply_paren_mono(message.text)
                save_db()
            show_main_admin_menu(ADMIN_ID)
            return
        elif state.startswith("EDIT_P_POS_") and message.text:
            p_id = state[len("EDIT_P_POS_"):]
            prod = next((p for p in DB_STATE["products"] if str(p.get("id")) == str(p_id)), None)
            if prod:
                try:
                    prod["position"] = int(message.text.strip())
                    save_db()
                except ValueError:
                    pass
            show_main_admin_menu(ADMIN_ID)
            return
        elif state in ("ADM_CUSTOM_BC", "ADM_BUYERS_BC"):
            user_states.pop(ADMIN_ID, None)
            m_type = message.content_type
            f_id = message.photo[-1].file_id if m_type == "photo" else (message.video.file_id if m_type == "video" else (message.document.file_id if m_type == "document" else None))
            txt = apply_paren_mono(message.caption or message.text or "")
            targets = list(DB_STATE.get("users", [])) if state == "ADM_CUSTOM_BC" else list({b["user_id"] for b in DB_STATE.get("buyers", [])})
            sent, failed = broadcast_to_targets(targets, m_type, f_id, txt)
            update_admin_panel(ADMIN_ID, f"✅ Broadcast done.\n• Sent: {sent}\n• Failed: {failed}", InlineKeyboardMarkup().row(InlineKeyboardButton("🔙 Back", callback_data="adm_bc_hub_menu")))
            return
        elif state == "ADM_AUTOBC_MSG":
            m_type = message.content_type
            f_id = message.photo[-1].file_id if m_type == "photo" else (message.video.file_id if m_type == "video" else (message.document.file_id if m_type == "document" else None))
            DB_STATE["auto_bc"]["message_type"] = m_type
            DB_STATE["auto_bc"]["file_id"] = f_id
            DB_STATE["auto_bc"]["text"] = apply_paren_mono(message.caption or message.text or "")
            save_db()
            user_states.pop(ADMIN_ID, None)
            show_autobc_menu(ADMIN_ID)
            return
        elif state == "ADM_AUTOBC_CUSTOM_TIME" and message.text:
            try:
                sec = int(message.text.strip())
                if sec >= 10:
                    DB_STATE["auto_bc"]["interval_seconds"] = sec
                    save_db()
            except ValueError:
                pass
            user_states.pop(ADMIN_ID, None)
            show_autobc_menu(ADMIN_ID)
            return
        elif state == "ADM_RESTORE_JSON":
            try:
                if message.content_type == "document":
                    file_info = bot.get_file(message.document.file_id)
                    raw = bot.download_file(file_info.file_path).decode("utf-8")
                else:
                    raw = message.text or ""
                restored = json.loads(raw)
                if isinstance(restored, dict):
                    with db_lock:
                        DB_STATE.update(restored)
                        _ensure_pending_dict()
                    save_db()
            except Exception as e:
                print(f"[Restore error] {e}")
            user_states.pop(ADMIN_ID, None)
            show_bc_hub_menu(ADMIN_ID)
            return

    if state == "WAITING_REPORT" and message.text:
        user_states.pop(user_id, None)
        bot.send_message(ADMIN_ID, f"📩 Issue from {user_id}:\n{message.text}")
        bot.send_message(user_id, "✅ Your report has been sent.")
        return

    if state.startswith("WAITING_SCREENSHOT_") and message.content_type == 'photo':
        rem = get_pending_remaining(user_id)
        if rem > 0:
            user_states.pop(user_id, None)
            bot.send_message(user_id, build_pending_msg(rem))
            return
        parts = state.split("_")
        prod_id = parts[2] if len(parts) > 2 else ""
        pay_type = parts[3] if len(parts) > 3 else "upi"
        user_states.pop(user_id, None)
        mark_pending_user(user_id)
        save_db()

        bot.send_message(user_id, DB_STATE.get("waiting_msg", DEFAULT_WAITING_MSG))

        photo_id = message.photo[-1].file_id
        adm_markup = InlineKeyboardMarkup()
        adm_markup.row(
            InlineKeyboardButton("CONFIRM ✅", callback_data=f"adm_confirm_{prod_id}_{user_id}"),
            InlineKeyboardButton("REJECT ❌", callback_data=f"adm_reject_{user_id}"),
            InlineKeyboardButton("BLOCK 🚫", callback_data=f"adm_block_{user_id}")
        )

        prod = next((p for p in DB_STATE.get("products", []) if str(p.get("id")) == str(prod_id)), None)
        prod_name = prod["name"] if prod else "Unknown Product"
        username = message.from_user.username
        user_tag = f"@{username}" if username else "No Username"
        user_name = message.from_user.first_name or "User"
        method_line = "💛 Payment Method: Binance / Crypto" if pay_type == "binance" else "💳 Payment Method: UPI / QR Code"

        caption = (
            f"📸 New Payment Screenshot!\n\n"
            f"{method_line}\n"
            f"🛍️ Product: {prod_name}\n"
            f"👤 User: {user_tag}\n"
            f"📛 Name: {user_name}\n"
            f"🆔 ID: {user_id}"
        )
        bot.send_photo(ADMIN_ID, photo_id, caption=caption, reply_markup=adm_markup)

    elif message.content_type == 'photo':
        rem = get_pending_remaining(user_id)
        if rem > 0:
            bot.send_message(user_id, build_pending_msg(rem))

@app.route("/webhook/cashfree", methods=["POST"])
def cashfree_webhook():
    payload = request.get_json(silent=True) or {}
    data = payload.get("data", {})
    order_id = (data.get("order") or {}).get("order_id") or data.get("order_id")
    payment_status = (data.get("payment") or {}).get("payment_status") or payload.get("type", "")
    if order_id and ("SUCCESS" in str(payment_status).upper() or "PAID" in str(payment_status).upper()):
        fulfill_order(order_id)
    return jsonify({"status": "ok"}), 200

@app.route('/')
def home():
    return "Bot status: Running on Render!"

def run_bot_polling():
    global polling_started
    with polling_lock:
        if polling_started:
            return
        polling_started = True

    backoff = 5
    while True:
        try:
            try:
                bot.remove_webhook()
            except Exception:
                pass
            bot.infinity_polling(
                timeout=20,
                long_polling_timeout=10,
                skip_pending=True,
                allowed_updates=["message", "callback_query"],
            )
            backoff = 5
        except Exception as e:
            err = str(e)
            if "409" in err or "Conflict" in err:
                print(f"[Polling] 409 Conflict detected, waiting {backoff}s...")
                time.sleep(backoff)
                backoff = min(backoff * 2, 60)
            else:
                print(f"[Polling] Error: {e}. Retrying in 5s...")
                time.sleep(5)

def start_background_threads():
    threading.Thread(target=run_bot_polling, daemon=True).start()
    threading.Thread(target=auto_broadcast_worker, daemon=True).start()
    threading.Thread(target=qr_expiry_watcher, daemon=True).start()

start_background_threads()

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False, use_reloader=False)
