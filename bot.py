import os
import io
import json
import base64
import threading
import time
import uuid
import datetime
import re
from urllib.parse import urlencode
import qrcode
import requests
from flask import Flask, request, jsonify
import telebot
from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton, InputMediaVideo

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

DEFAULT_UPI_ID = os.environ.get('UPI_ID', 'yourupi@okaxis')
DEFAULT_PAYEE_NAME = os.environ.get('UPI_PAYEE_NAME', 'Digital Store')
DEFAULT_AMOUNT = 98

bot = telebot.TeleBot(TOKEN)
app = Flask(__name__)

# --- IN-MEMORY DATABASE STATE ---
DB_STATE = {
    "welcome_msg": "👋 Hello, {name}!\n\nChoose a plan to get started:",
    "start_videos": [],
    "how_to_use_video": "",
    "payment_mode": "normal",  # "normal" | "cashfree"
    "upi_mode": "autofill",      # "autofill" | "direct_qr"
    "upi_id": DEFAULT_UPI_ID,
    "upi_payee_name": DEFAULT_PAYEE_NAME,
    "default_amount": DEFAULT_AMOUNT,
    "direct_qr_photo": "",
    "payment_photo": "",
    "payment_msg": "💳 **Payment Instructions**\n\nPlease scan the QR and pay, then click 'I have paid'.",
    "crypto_pay_msg": "💎 **Premium Crypto Payment**\n\n━━━━━━━━━━━━━━━━━━━━\n\n💰 **Amount:** $7000 (₹700000)\n\n🆔 **Binance Pay ID:**\n`1210553636`\n\n🌕 **BEP20 Wallet Address:**\n`0xeffA3c577872f4755CC817Ab784191d037c9522c`\n\n📸 After completing the payment, send ONLY the payment screenshot in this chat.\n\n⚡ Fast Verification • 🔒 Secure Payment • ✅ Instant Processing\n\n━━━━━━━━━━━━━━━━━━━━",
    "reject_msg": "❌ 𝗣𝗮𝘆𝗺𝗲𝗻𝘁 𝗻𝗼𝘁 𝗿𝗲𝗰𝗶𝘃𝗲. 𝗣𝗹𝗲𝗮𝘀𝗲 𝘁𝗿𝘆 𝗮𝗴𝗮𝗶𝗻...",
    "products": [],
    "blocked_users": [],
    "users": [],
    "buyers": [],
    "active_qr_orders": {},  # order_id -> order metadata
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
                DB_STATE.setdefault("payment_mode", "normal")
                DB_STATE.setdefault("upi_mode", "autofill")
                DB_STATE.setdefault("upi_id", DEFAULT_UPI_ID)
                DB_STATE.setdefault("upi_payee_name", DEFAULT_PAYEE_NAME)
                DB_STATE.setdefault("default_amount", DEFAULT_AMOUNT)
                DB_STATE.setdefault("direct_qr_photo", "")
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

# --- UPI AUTO-FILL QR HELPERS ---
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

    phone = "9999999999"
    email = f"user_{user.id}@telegram.local"
    customer_name = (user.first_name or "Telegram User")[:50]

    order_payload = {
        "order_id": order_id,
        "order_amount": amount,
        "order_currency": "INR",
        "order_expiry_time": expiry_iso,
        "order_note": f"Product {prod.get('name', 'Item')}"[:200],
        "customer_details": {
            "customer_id": f"tg_{user.id}",
            "customer_name": customer_name,
            "customer_email": email,
            "customer_phone": phone,
        },
    }

    try:
        r = requests.post(
            f"{cashfree_base_url()}/orders",
            headers=cashfree_headers(),
            json=order_payload,
            timeout=20,
        )
        order_data = r.json()
        session_id = order_data.get("payment_session_id")
        if r.status_code not in (200, 201) or not session_id:
            return None, f"Order create failed: {order_data.get('message', r.text)}"

        pay_payload = {
            "payment_session_id": session_id,
            "payment_method": {"upi": {"channel": "qrcode"}}
        }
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
            "name": customer_name,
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
        prod = next((p for p in DB_STATE.get("products", []) if p["id"] == order["product_id"]), None)
        link = prod.get("link", "No link") if prod else "No link"

        buyer_info = {
            "user_id": order["user_id"],
            "name": order["name"],
            "username": order["username"],
            "product": order["product_name"],
            "date": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
        }
        DB_STATE["buyers"].append(buyer_info)
    save_db()

    try:
        bot.send_message(
            order["user_id"],
            f"✅ **Payment Confirmed (Cashfree)!**\n\nOrder ID: `{order_id}`\nLink:\n🔗 {link}",
            parse_mode="Markdown",
        )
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
            media_group = [InputMediaVideo(v) for v in chunk]
            try:
                bot.send_media_group(chat_id, media_group)
            except Exception:
                for v in chunk:
                    try:
                        bot.send_video(chat_id, v)
                    except Exception:
                        pass

# --- QR EXPIRY WATCHER (1 MIN BEFORE EXPIRY WARNING) ---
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
                    exp = info.get("expires_at", 0)
                    rem = exp - now
                    uid = info.get("user_id")

                    if 0 < rem <= 60 and not info.get("warned_1m"):
                        info["warned_1m"] = True
                        changed = True
                        try:
                            bot.send_message(
                                uid,
                                f"⚠️ **QR Expiry Alert!**\n\nYour Cashfree QR for **{info['product_name']}** (`{oid}`) will expire in **1 minute**. Please complete payment now.",
                                parse_mode="Markdown",
                            )
                        except Exception:
                            pass
                    elif rem <= 0 and not info.get("expired_notified"):
                        info["expired_notified"] = True
                        changed = True
                        try:
                            bot.send_message(
                                uid,
                                f"⌛ **QR Expired!**\n\nYour Cashfree QR (`{oid}`) has expired. Please select the product again to generate a fresh QR.",
                                parse_mode="Markdown",
                            )
                        except Exception:
                            pass
                if changed:
                    save_db()
        except Exception:
            pass

# --- NON-BLOCKING AUTO BROADCAST WORKER ---
def auto_broadcast_worker():
    while True:
        try:
            time.sleep(5)
            bc_config = DB_STATE.get("auto_bc", {})
            if bc_config.get("status"):
                interval = bc_config.get("interval_seconds", 3600)
                last_run = bc_config.get("last_run", 0)
                now = time.time()

                if now - last_run >= interval:
                    DB_STATE["auto_bc"]["last_run"] = now
                    save_db()

                    m_type = bc_config.get("message_type")
                    f_id = bc_config.get("file_id")
                    txt = bc_config.get("text", "")

                    for u_id in list(DB_STATE.get("users", [])):
                        if u_id in DB_STATE.get("blocked_users", []):
                            continue
                        try:
                            if m_type == "text" or not m_type:
                                bot.send_message(u_id, txt, parse_mode="Markdown")
                            elif m_type == "photo":
                                bot.send_photo(u_id, f_id, caption=txt, parse_mode="Markdown")
                            elif m_type == "video":
                                bot.send_video(u_id, f_id, caption=txt, parse_mode="Markdown")
                            elif m_type == "document":
                                bot.send_document(u_id, f_id, caption=txt, parse_mode="Markdown")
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
                bot.send_message(u_id, text, parse_mode="Markdown")
            elif msg_type == "photo":
                bot.send_photo(u_id, file_id, caption=text, parse_mode="Markdown")
            elif msg_type == "video":
                bot.send_video(u_id, file_id, caption=text, parse_mode="Markdown")
            elif msg_type == "document":
                bot.send_document(u_id, file_id, caption=text, parse_mode="Markdown")
            sent += 1
        except Exception:
            failed += 1
    return sent, failed

# --- BOT COMMANDS ---
@bot.message_handler(commands=['start', 'admin'])
def start_command(message):
    user_id = message.chat.id
    name = message.from_user.first_name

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
        price_txt = f" (₹{get_product_amount(p):g})"
        markup.row(InlineKeyboardButton(f"{p['name']}{price_txt}", callback_data=f"prod_{p['id']}"))

    markup.row(
        InlineKeyboardButton("How to use ❓", callback_data="how_to_use"),
        InlineKeyboardButton("Report Issue 📩", callback_data="report_issue")
    )

    bot.send_message(user_id, welcome_text, reply_markup=markup, parse_mode="Markdown")

def update_admin_panel(chat_id, text, markup):
    try:
        msg_id = admin_panel_msgs.get(chat_id)
        if msg_id:
            try:
                bot.edit_message_text(text, chat_id, msg_id, reply_markup=markup, parse_mode="Markdown")
                return
            except Exception:
                pass
        msg = bot.send_message(chat_id, text, reply_markup=markup, parse_mode="Markdown")
        admin_panel_msgs[chat_id] = msg.message_id
    except Exception as e:
        print(f"Admin panel error: {e}")

# --- FULL ADMIN MENUS (OLD + NEW) ---
def show_main_admin_menu(chat_id):
    user_states.pop(chat_id, None)
    mode = DB_STATE.get("payment_mode", "normal").upper()
    upi_mode = DB_STATE.get("upi_mode", "autofill").upper()
    upi_id = DB_STATE.get("upi_id", DEFAULT_UPI_ID)
    def_amt = DB_STATE.get("default_amount", DEFAULT_AMOUNT)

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
    markup.row(InlineKeyboardButton("💳 Global Payment Config", callback_data="adm_pay_config_menu"))
    markup.row(InlineKeyboardButton("🚀 Send Custom Broadcast", callback_data="adm_send_custom_bc"))
    markup.row(InlineKeyboardButton("⏱️ Auto Timed Broadcast", callback_data="adm_autobc_menu"))
    markup.row(InlineKeyboardButton("👑 Special Broadcast to Buyers", callback_data="adm_buyers_bc_menu"))
    markup.row(InlineKeyboardButton("📦 View Buyers List", callback_data="adm_view_buyers_list"))
    markup.row(InlineKeyboardButton("💾 Backup & Restore Settings", callback_data="adm_backup_menu"))

    blocked_count = len(DB_STATE.get("blocked_users", []))
    if blocked_count > 0:
        markup.row(InlineKeyboardButton(f"🔓 Unblock Users ({blocked_count})", callback_data="adm_unblock_menu"))

    text = (
        f"👑 **Admin Control Panel**\n\n"
        f"• Payment Mode: **{mode}**\n"
        f"• UPI QR Type: **{upi_mode}**\n"
        f"• UPI ID: `{upi_id}`\n"
        f"• Default Amount: **₹{def_amt:g}**\n"
        f"• Cashfree QR Expiry: **{CASHFREE_EXPIRY_HOURS}h** (1m pre-alert ON)"
    )
    update_admin_panel(chat_id, text, markup)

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
    markup.row(InlineKeyboardButton("🔙 Back to Main Menu", callback_data="adm_back_panel"))
    text = f"⏱️ **Auto Timed Broadcast Settings**\n\n- **Status:** {status_str}\n- **Interval:** {interval_sec} secs"
    update_admin_panel(chat_id, text, markup)

def show_pay_config_menu(chat_id):
    markup = InlineKeyboardMarkup()
    markup.row(InlineKeyboardButton("✏️ Change UPI ID", callback_data="adm_set_upi_id"))
    markup.row(InlineKeyboardButton("📷 Set / Upload Direct QR", callback_data="adm_set_direct_qr"))
    markup.row(InlineKeyboardButton("🖼️ Set Fallback Payment Photo", callback_data="adm_set_pay_photo"))
    markup.row(InlineKeyboardButton("📝 Edit Payment Message", callback_data="adm_set_pay_msg"))
    markup.row(InlineKeyboardButton("💎 Edit Crypto Payment Message", callback_data="adm_set_crypto_msg"))
    markup.row(InlineKeyboardButton("❌ Edit Reject Message", callback_data="adm_set_reject_msg"))
    markup.row(InlineKeyboardButton("🔙 Back to Main Menu", callback_data="adm_back_panel"))
    update_admin_panel(chat_id, "💳 **Global Payment Config**", markup)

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
    pay_msg = prod.get("pay_msg") or DB_STATE.get("payment_msg", "")
    upi_mode = DB_STATE.get("upi_mode", "autofill")
    direct_qr = DB_STATE.get("direct_qr_photo", "")
    fallback_photo = DB_STATE.get("payment_photo", "")

    markup = InlineKeyboardMarkup()
    markup.row(InlineKeyboardButton("Open UPI App (Auto-Fill)", url=upi_url))
    markup.row(InlineKeyboardButton("I have paid ✅", callback_data=f"paid_{prod['id']}_upi"))
    markup.row(InlineKeyboardButton("Pay with Crypto 💎", callback_data=f"crypto_{prod['id']}"))
    markup.row(InlineKeyboardButton("Back 🔙", callback_data="back_home"))

    caption = (
        f"📌 **{prod['name']}**\n"
        f"💰 **Amount:** ₹{amount:g}\n"
        f"🆔 **UPI ID:** `{DB_STATE.get('upi_id', DEFAULT_UPI_ID)}`\n\n"
        f"{pay_msg}"
    )

    if upi_mode == "direct_qr" and direct_qr:
        bot.send_photo(user_id, direct_qr, caption=caption, reply_markup=markup, parse_mode="Markdown")
    elif upi_mode == "autofill":
        qr_buf = make_qr_bytes(upi_url)
        bot.send_photo(user_id, qr_buf, caption=caption, reply_markup=markup, parse_mode="Markdown")
    elif fallback_photo:
        bot.send_photo(user_id, fallback_photo, caption=caption, reply_markup=markup, parse_mode="Markdown")
    else:
        bot.send_message(user_id, caption, reply_markup=markup, parse_mode="Markdown")

@bot.callback_query_handler(func=lambda call: True)
def handle_callbacks(call):
    try:
        bot.answer_callback_query(call.id)
    except Exception:
        pass

    user_id = call.message.chat.id
    data = call.data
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
        prod_id = data.split("_", 1)[1]
        prod = next((p for p in DB_STATE["products"] if p["id"] == prod_id), None)
        if not prod:
            return
        if prod.get("videos"):
            send_videos_as_album(user_id, prod["videos"])

        mode = DB_STATE.get("payment_mode", "normal")
        caption = f"📌 **{prod['name']}**"

        if mode == "cashfree":
            qr_info, err = create_cashfree_qr_order(call.from_user, prod)
            if err:
                bot.send_message(user_id, f"⚠️ Cashfree QR error: `{err}`", parse_mode="Markdown")
                return
            oid = qr_info["order_id"]
            with db_lock:
                DB_STATE["active_qr_orders"][oid] = {
                    k: v for k, v in qr_info.items() if k != "qr_bytes"
                }
            save_db()

            exp_str = datetime.datetime.fromtimestamp(qr_info["expires_at"]).strftime("%Y-%m-%d %H:%M")
            markup = InlineKeyboardMarkup()
            markup.row(InlineKeyboardButton("🔄 Check Payment Status", callback_data=f"cf_check_{oid}"))
            markup.row(InlineKeyboardButton("Pay with Crypto 💎", callback_data=f"crypto_{prod_id}"))
            markup.row(InlineKeyboardButton("Back 🔙", callback_data="back_home"))

            bot.send_photo(
                user_id,
                io.BytesIO(qr_info["qr_bytes"]),
                caption=(
                    f"{caption}\n\n"
                    f"💳 **Cashfree Dynamic QR**\n"
                    f"💰 Amount: ₹{qr_info['amount']:g}\n"
                    f"🆔 Order ID: `{oid}`\n"
                    f"⏳ Valid until: `{exp_str}` (1m alert enabled)"
                ),
                reply_markup=markup,
                parse_mode="Markdown",
            )
            return

        send_normal_upi_payment(user_id, prod)

    elif data.startswith("cf_check_"):
        oid = data.replace("cf_check_", "", 1)
        try:
            r = requests.get(f"{cashfree_base_url()}/orders/{oid}", headers=cashfree_headers(), timeout=15)
            d = r.json()
            status = d.get("order_status", "UNKNOWN")
            if status == "PAID":
                fulfill_order(oid)
            else:
                bot.send_message(user_id, f"⏳ Order `{oid}` status: **{status}**", parse_mode="Markdown")
        except Exception as e:
            bot.send_message(user_id, f"⚠️ Status check failed: `{e}`", parse_mode="Markdown")

    elif data.startswith("crypto_"):
        prod_id = data.split("_", 1)[1]
        prod = next((p for p in DB_STATE["products"] if p["id"] == prod_id), None)
        prod_title = f"📌 **Product:** {prod['name']}\n\n" if prod else ""
        crypto_text = (prod.get("crypto_msg") if prod else "") or DB_STATE.get("crypto_pay_msg", "")
        markup = InlineKeyboardMarkup()
        markup.row(InlineKeyboardButton("I have paid ✅", callback_data=f"paid_{prod_id}_binance"))
        markup.row(InlineKeyboardButton("Back 🔙", callback_data="back_home"))
        bot.send_message(user_id, f"{prod_title}{crypto_text}", reply_markup=markup, parse_mode="Markdown")

    elif data.startswith("paid_"):
        parts = data.split("_")
        prod_id = parts[1] if len(parts) > 1 else ""
        pay_type = parts[2] if len(parts) > 2 else "upi"
        bot.send_message(user_id, "📸 Please send your payment screenshot.")
        user_states[user_id] = f"WAITING_SCREENSHOT_{prod_id}_{pay_type}"

    # --- ADMIN CALLBACKS ---
    if user_id == ADMIN_ID:
        if data == "adm_back_panel":
            show_main_admin_menu(ADMIN_ID)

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
            update_admin_panel(
                ADMIN_ID,
                f"✏️ Current UPI ID: `{DB_STATE.get('upi_id', DEFAULT_UPI_ID)}`\n\nSend the new UPI ID:",
                InlineKeyboardMarkup().row(InlineKeyboardButton("🔙 Back", callback_data="adm_back_panel"))
            )

        elif data == "adm_set_direct_qr":
            user_states[ADMIN_ID] = "ADM_SET_DIRECT_QR"
            update_admin_panel(
                ADMIN_ID,
                "📷 Send the **Direct QR Photo** to save (switches UPI QR Type to DIRECT_QR):",
                InlineKeyboardMarkup().row(InlineKeyboardButton("🔙 Back", callback_data="adm_back_panel"))
            )

        elif data == "adm_set_default_amt":
            user_states[ADMIN_ID] = "ADM_SET_DEFAULT_AMT"
            update_admin_panel(
                ADMIN_ID,
                f"💵 Current Default Amount: `₹{DB_STATE.get('default_amount', DEFAULT_AMOUNT):g}`\n\nSend new default amount (e.g. `98`):",
                InlineKeyboardMarkup().row(InlineKeyboardButton("🔙 Back", callback_data="adm_back_panel"))
            )

        elif data == "adm_start_vids_menu":
            vids = DB_STATE.get("start_videos", [])
            markup = InlineKeyboardMarkup()
            markup.row(InlineKeyboardButton("➕ Add Start Video", callback_data="adm_add_start_vid"))
            markup.row(InlineKeyboardButton("🗑️ Clear Start Videos", callback_data="adm_clear_start_vids"))
            markup.row(InlineKeyboardButton("🔙 Back to Main Menu", callback_data="adm_back_panel"))
            update_admin_panel(ADMIN_ID, f"🎞️ **Start Videos** (Total: {len(vids)})", markup)

        elif data == "adm_add_start_vid":
            user_states[ADMIN_ID] = "ADM_ADD_START_VID"
            update_admin_panel(ADMIN_ID, "🎥 Send a video to add to Start Videos:", InlineKeyboardMarkup().row(InlineKeyboardButton("🔙 Back", callback_data="adm_start_vids_menu")))

        elif data == "adm_clear_start_vids":
            DB_STATE["start_videos"] = []
            save_db()
            show_main_admin_menu(ADMIN_ID)

        elif data == "adm_edit_welcome":
            user_states[ADMIN_ID] = "ADM_EDIT_WELCOME"
            update_admin_panel(ADMIN_ID, "📝 Send new welcome message (use `{name}`):", InlineKeyboardMarkup().row(InlineKeyboardButton("🔙 Back", callback_data="adm_back_panel")))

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
            update_admin_panel(ADMIN_ID, "📝 Send global payment instructions text:", InlineKeyboardMarkup().row(InlineKeyboardButton("🔙 Back", callback_data="adm_pay_config_menu")))

        elif data == "adm_set_crypto_msg":
            user_states[ADMIN_ID] = "ADM_SET_CRYPTO_MSG"
            update_admin_panel(ADMIN_ID, "💎 Send global crypto payment message:", InlineKeyboardMarkup().row(InlineKeyboardButton("🔙 Back", callback_data="adm_pay_config_menu")))

        elif data == "adm_set_reject_msg":
            user_states[ADMIN_ID] = "ADM_SET_REJECT_MSG"
            update_admin_panel(ADMIN_ID, "❌ Send reject message text:", InlineKeyboardMarkup().row(InlineKeyboardButton("🔙 Back", callback_data="adm_pay_config_menu")))

        elif data == "adm_prod_menu":
            markup = InlineKeyboardMarkup()
            markup.row(InlineKeyboardButton("❇️ Add New Button", callback_data="adm_add_prod"))
            markup.row(InlineKeyboardButton("✏️ Edit Details / Price / Links", callback_data="adm_prod_edit_list"))
            markup.row(InlineKeyboardButton("🗑️ Delete Button", callback_data="adm_del_prod_list"))
            markup.row(InlineKeyboardButton("🔙 Back to Main Menu", callback_data="adm_back_panel"))
            update_admin_panel(ADMIN_ID, "🛍️ **Product Button Management**", markup)

        elif data == "adm_add_prod":
            user_states[ADMIN_ID] = "ADM_ADD_PROD_NAME"
            update_admin_panel(ADMIN_ID, f"✍️ **Enter New Button Name** (default ₹{DB_STATE.get('default_amount', DEFAULT_AMOUNT):g}):", InlineKeyboardMarkup().row(InlineKeyboardButton("🔙 Cancel", callback_data="adm_prod_menu")))

        elif data == "adm_prod_edit_list":
            markup = InlineKeyboardMarkup()
            for p in DB_STATE.get("products", []):
                markup.row(InlineKeyboardButton(f"✏️ {p['name']} (₹{get_product_amount(p):g})", callback_data=f"adm_p_edit_{p['id']}"))
            markup.row(InlineKeyboardButton("🔙 Back", callback_data="adm_prod_menu"))
            update_admin_panel(ADMIN_ID, "📌 Select a product to edit:", markup)

        elif data.startswith("adm_p_edit_"):
            p_id = data.replace("adm_p_edit_", "", 1)
            prod = next((p for p in DB_STATE["products"] if p["id"] == p_id), None)
            amt = get_product_amount(prod) if prod else DEFAULT_AMOUNT
            markup = InlineKeyboardMarkup()
            markup.row(InlineKeyboardButton(f"💰 Edit Price (₹{amt:g})", callback_data=f"adm_ped_price_{p_id}"))
            markup.row(InlineKeyboardButton("🔗 Edit Delivery Link", callback_data=f"adm_ped_link_{p_id}"))
            markup.row(InlineKeyboardButton("✏️ Edit Name", callback_data=f"adm_ped_name_{p_id}"))
            markup.row(InlineKeyboardButton("🔙 Back", callback_data="adm_prod_edit_list"))
            update_admin_panel(ADMIN_ID, f"✏️ Editing **{prod['name'] if prod else p_id}**:", markup)

        elif data.startswith("adm_ped_price_"):
            p_id = data.replace("adm_ped_price_", "", 1)
            user_states[ADMIN_ID] = f"EDIT_P_PRICE_{p_id}"
            update_admin_panel(ADMIN_ID, "💰 Send product price in INR (e.g. `98` or `199`):", InlineKeyboardMarkup().row(InlineKeyboardButton("🔙 Back", callback_data=f"adm_p_edit_{p_id}")))

        elif data.startswith("adm_ped_link_"):
            p_id = data.replace("adm_ped_link_", "", 1)
            user_states[ADMIN_ID] = f"EDIT_P_LINK_{p_id}"
            update_admin_panel(ADMIN_ID, "🔗 Send new delivery link:", InlineKeyboardMarkup().row(InlineKeyboardButton("🔙 Back", callback_data=f"adm_p_edit_{p_id}")))

        elif data.startswith("adm_ped_name_"):
            p_id = data.replace("adm_ped_name_", "", 1)
            user_states[ADMIN_ID] = f"EDIT_P_NAME_{p_id}"
            update_admin_panel(ADMIN_ID, "✏️ Send new button name:", InlineKeyboardMarkup().row(InlineKeyboardButton("🔙 Back", callback_data=f"adm_p_edit_{p_id}")))

        elif data == "adm_del_prod_list":
            markup = InlineKeyboardMarkup()
            for p in DB_STATE.get("products", []):
                markup.row(InlineKeyboardButton(f"🗑️ {p['name']}", callback_data=f"adm_del_p_{p['id']}"))
            markup.row(InlineKeyboardButton("🔙 Back", callback_data="adm_prod_menu"))
            update_admin_panel(ADMIN_ID, "🗑️ Select a button to delete:", markup)

        elif data.startswith("adm_del_p_"):
            p_id = data.replace("adm_del_p_", "", 1)
            DB_STATE["products"] = [p for p in DB_STATE["products"] if p["id"] != p_id]
            save_db()
            show_main_admin_menu(ADMIN_ID)

        elif data == "adm_send_custom_bc":
            user_states[ADMIN_ID] = "ADM_CUSTOM_BC"
            update_admin_panel(ADMIN_ID, "🚀 Send text/photo/video/document to broadcast to all users:", InlineKeyboardMarkup().row(InlineKeyboardButton("🔙 Back", callback_data="adm_back_panel")))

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
            DB_STATE["auto_bc"]["interval_seconds"] = int(data.replace("adm_ab_t_", "", 1))
            save_db()
            show_autobc_menu(ADMIN_ID)

        elif data == "adm_autobc_custom_time":
            user_states[ADMIN_ID] = "ADM_AUTOBC_CUSTOM_TIME"
            update_admin_panel(ADMIN_ID, "✍️ Send interval in seconds:", InlineKeyboardMarkup().row(InlineKeyboardButton("🔙 Back", callback_data="adm_autobc_menu")))

        elif data == "adm_view_buyers_list":
            buyers = DB_STATE.get("buyers", [])[-20:]
            txt = "📦 **Recent Buyers**\n\n" + ("\n".join(f"• `{b['user_id']}` — {b['product']} ({b['date']})" for b in buyers) or "No buyers yet.")
            update_admin_panel(ADMIN_ID, txt, InlineKeyboardMarkup().row(InlineKeyboardButton("🔙 Back", callback_data="adm_back_panel")))

        elif data == "adm_backup_menu":
            markup = InlineKeyboardMarkup()
            markup.row(InlineKeyboardButton("📤 Export JSON Backup", callback_data="adm_backup_export"))
            markup.row(InlineKeyboardButton("📥 Restore JSON Backup", callback_data="adm_backup_restore"))
            markup.row(InlineKeyboardButton("🔙 Back", callback_data="adm_back_panel"))
            update_admin_panel(ADMIN_ID, "💾 **Backup & Restore**", markup)

        elif data == "adm_backup_export":
            buf = io.BytesIO(json.dumps(DB_STATE, indent=2).encode("utf-8"))
            buf.name = "bot_backup.json"
            bot.send_document(ADMIN_ID, buf, caption="💾 Bot settings backup")

        elif data == "adm_backup_restore":
            user_states[ADMIN_ID] = "ADM_RESTORE_JSON"
            update_admin_panel(ADMIN_ID, "📥 Send backup JSON file (`.json`):", InlineKeyboardMarkup().row(InlineKeyboardButton("🔙 Back", callback_data="adm_backup_menu")))

        elif data == "adm_unblock_menu":
            markup = InlineKeyboardMarkup()
            for uid in DB_STATE.get("blocked_users", [])[:20]:
                markup.row(InlineKeyboardButton(f"🔓 Unblock {uid}", callback_data=f"adm_unblock_{uid}"))
            markup.row(InlineKeyboardButton("🔙 Back", callback_data="adm_back_panel"))
            update_admin_panel(ADMIN_ID, "🔓 **Blocked Users**", markup)

        elif data.startswith("adm_unblock_"):
            uid = int(data.replace("adm_unblock_", "", 1))
            if uid in DB_STATE.get("blocked_users", []):
                DB_STATE["blocked_users"].remove(uid)
                save_db()
            show_main_admin_menu(ADMIN_ID)

        elif data.startswith("adm_confirm_"):
            _, _, prod_id, buyer_id_str = data.split("_", 3)
            buyer_id = int(buyer_id_str)
            prod = next((p for p in DB_STATE["products"] if p["id"] == prod_id), None)
            link = prod.get("link", "No link") if prod else "No link"
            DB_STATE["buyers"].append({
                "user_id": buyer_id,
                "product": prod["name"] if prod else prod_id,
                "date": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
            })
            save_db()
            try:
                bot.send_message(buyer_id, f"✅ **Payment Approved!**\n\nLink:\n🔗 {link}", parse_mode="Markdown")
            except Exception:
                pass
            bot.edit_message_caption(f"✅ Confirmed for `{buyer_id}`", ADMIN_ID, msg_id, parse_mode="Markdown")

        elif data.startswith("adm_reject_"):
            buyer_id = int(data.split("_", 2)[2])
            try:
                bot.send_message(buyer_id, DB_STATE.get("reject_msg", "❌ Payment rejected."), parse_mode="Markdown")
            except Exception:
                pass
            bot.edit_message_caption(f"❌ Rejected `{buyer_id}`", ADMIN_ID, msg_id, parse_mode="Markdown")

        elif data.startswith("adm_block_"):
            buyer_id = int(data.split("_", 2)[2])
            if buyer_id not in DB_STATE["blocked_users"]:
                DB_STATE["blocked_users"].append(buyer_id)
                save_db()
            bot.edit_message_caption(f"🚫 Blocked `{buyer_id}`", ADMIN_ID, msg_id, parse_mode="Markdown")

@bot.message_handler(content_types=['photo', 'video', 'text', 'document'])
def handle_all_inputs(message):
    user_id = message.chat.id
    if user_id in DB_STATE.get("blocked_users", []):
        return

    state = user_states.get(user_id, "")
    if user_id == ADMIN_ID and state:
        if state == "ADM_SET_UPI_ID" and message.text:
            DB_STATE["upi_id"] = message.text.strip()
            save_db()
            show_main_admin_menu(ADMIN_ID)
            return

        elif state == "ADM_SET_DIRECT_QR" and message.content_type == "photo":
            DB_STATE["direct_qr_photo"] = message.photo[-1].file_id
            DB_STATE["upi_mode"] = "direct_qr"
            save_db()
            bot.send_message(ADMIN_ID, "✅ Direct QR saved & UPI QR Type set to DIRECT_QR.")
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

        elif state == "ADM_ADD_START_VID" and message.content_type == "video":
            DB_STATE["start_videos"].append(message.video.file_id)
            save_db()
            show_main_admin_menu(ADMIN_ID)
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
            DB_STATE["payment_msg"] = message.text
            save_db()
            show_pay_config_menu(ADMIN_ID)
            return

        elif state == "ADM_SET_CRYPTO_MSG" and message.text:
            DB_STATE["crypto_pay_msg"] = message.text
            save_db()
            show_pay_config_menu(ADMIN_ID)
            return

        elif state == "ADM_SET_REJECT_MSG" and message.text:
            DB_STATE["reject_msg"] = message.text
            save_db()
            show_pay_config_menu(ADMIN_ID)
            return

        elif state == "ADM_ADD_PROD_NAME" and message.text:
            new_id = str(uuid.uuid4().hex[:8])
            def_amt = DB_STATE.get("default_amount", DEFAULT_AMOUNT)
            DB_STATE["products"].append({
                "id": new_id,
                "name": message.text.strip(),
                "price": def_amt,
                "videos": [],
                "link": "https://example.com",
                "position": len(DB_STATE["products"]) + 1,
                "pay_msg": "",
                "crypto_msg": "",
            })
            save_db()
            user_states[user_id] = f"ADM_ADD_PROD_LINK_{new_id}"
            update_admin_panel(ADMIN_ID, f"✅ Created `{message.text.strip()}` (₹{def_amt:g}). Now send delivery link:", None)
            return

        elif state.startswith("ADM_ADD_PROD_LINK_") and message.text:
            p_id = state.replace("ADM_ADD_PROD_LINK_", "", 1)
            prod = next((p for p in DB_STATE["products"] if p["id"] == p_id), None)
            if prod:
                prod["link"] = message.text.strip()
                save_db()
            show_main_admin_menu(ADMIN_ID)
            return

        elif state.startswith("EDIT_P_PRICE_") and message.text:
            p_id = state.replace("EDIT_P_PRICE_", "", 1)
            prod = next((p for p in DB_STATE["products"] if p["id"] == p_id), None)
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
            p_id = state.replace("EDIT_P_LINK_", "", 1)
            prod = next((p for p in DB_STATE["products"] if p["id"] == p_id), None)
            if prod:
                prod["link"] = message.text.strip()
                save_db()
            show_main_admin_menu(ADMIN_ID)
            return

        elif state.startswith("EDIT_P_NAME_") and message.text:
            p_id = state.replace("EDIT_P_NAME_", "", 1)
            prod = next((p for p in DB_STATE["products"] if p["id"] == p_id), None)
            if prod:
                prod["name"] = message.text.strip()
                save_db()
            show_main_admin_menu(ADMIN_ID)
            return

        elif state in ("ADM_CUSTOM_BC", "ADM_BUYERS_BC"):
            user_states.pop(ADMIN_ID, None)
            m_type = message.content_type
            f_id = None
            if m_type == "photo":
                f_id = message.photo[-1].file_id
            elif m_type == "video":
                f_id = message.video.file_id
            elif m_type == "document":
                f_id = message.document.file_id
            txt = message.caption or message.text or ""
            targets = list(DB_STATE.get("users", [])) if state == "ADM_CUSTOM_BC" else list({b["user_id"] for b in DB_STATE.get("buyers", [])})
            sent, failed = broadcast_to_targets(targets, m_type, f_id, txt)
            bot.send_message(ADMIN_ID, f"✅ Broadcast done. Sent: {sent}, Failed: {failed}")
            show_main_admin_menu(ADMIN_ID)
            return

        elif state == "ADM_AUTOBC_MSG":
            m_type = message.content_type
            f_id = None
            if m_type == "photo":
                f_id = message.photo[-1].file_id
            elif m_type == "video":
                f_id = message.video.file_id
            elif m_type == "document":
                f_id = message.document.file_id
            DB_STATE["auto_bc"]["message_type"] = m_type
            DB_STATE["auto_bc"]["file_id"] = f_id
            DB_STATE["auto_bc"]["text"] = message.caption or message.text or ""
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

        elif state == "ADM_RESTORE_JSON" and message.content_type == "document":
            try:
                file_info = bot.get_file(message.document.file_id)
                data_bytes = bot.download_file(file_info.file_path)
                restored = json.loads(data_bytes.decode("utf-8"))
                if isinstance(restored, dict):
                    with db_lock:
                        DB_STATE.update(restored)
                    save_db()
                    bot.send_message(ADMIN_ID, "✅ Backup restored successfully.")
            except Exception as e:
                bot.send_message(ADMIN_ID, f"⚠️ Restore failed: `{e}`", parse_mode="Markdown")
            user_states.pop(ADMIN_ID, None)
            show_main_admin_menu(ADMIN_ID)
            return

    if state == "WAITING_REPORT" and message.text:
        user_states.pop(user_id, None)
        bot.send_message(ADMIN_ID, f"📩 Issue from `{user_id}`:\n{message.text}", parse_mode="Markdown")
        bot.send_message(user_id, "✅ Your report has been sent.")
        return

    if state.startswith("WAITING_SCREENSHOT_") and message.content_type == 'photo':
        parts = state.split("_")
        prod_id = parts[2] if len(parts) > 2 else ""
        user_states.pop(user_id, None)
        bot.send_message(user_id, "⏳ Checking your payment screenshot...")
        photo_id = message.photo[-1].file_id
        adm_markup = InlineKeyboardMarkup()
        adm_markup.row(
            InlineKeyboardButton("CONFIRM ✅", callback_data=f"adm_confirm_{prod_id}_{user_id}"),
            InlineKeyboardButton("REJECT ❌", callback_data=f"adm_reject_{user_id}"),
            InlineKeyboardButton("BLOCK 🚫", callback_data=f"adm_block_{user_id}")
        )
        bot.send_photo(ADMIN_ID, photo_id, caption=f"📸 Screenshot from `{user_id}` for product `{prod_id}`", reply_markup=adm_markup, parse_mode="Markdown")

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
                print(f"[Polling] 409 Conflict detected, waiting {backoff}s for other instance to stop...")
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
