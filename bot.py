import os
import io
import json
import base64
import threading
import time
import uuid
import datetime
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
    "payment_msg": "💳 **Payment Instructions**\n\nScan the QR (amount auto-filled) and pay, then click 'I have paid'.",
    "crypto_pay_msg": "💎 **Premium Crypto Payment**\n\n📸 After completing the payment, send ONLY the payment screenshot in this chat.",
    "reject_msg": "❌ 𝗣𝗮𝘆𝗺𝗲𝗻𝘁 𝗻𝗼𝘁 𝗿𝗲𝗰𝗶𝘃𝗲. 𝗣𝗹𝗲𝗮𝘀𝗲 𝘁𝗿𝘆 𝗮𝗴𝗮𝗶𝗻...",
    "products": [],
    "blocked_users": [],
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

db_lock = threading.Lock()
user_states = {}
admin_panel_msgs = {}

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

        DB_STATE["buyers"].append({
            "user_id": order["user_id"],
            "name": order["name"],
            "username": order["username"],
            "product": order["product_name"],
            "date": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
        })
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
                            bot.send_message(uid, f"⚠️ **QR Expiry Alert!** `{oid}` will expire in **1 minute**.", parse_mode="Markdown")
                        except Exception:
                            pass
                    elif rem <= 0 and not info.get("expired_notified"):
                        info["expired_notified"] = True
                        changed = True
                        try:
                            bot.send_message(uid, f"⌛ **QR Expired!** `{oid}` expired. Select the product again.", parse_mode="Markdown")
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
                    txt = bc.get("text", "")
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

# --- BOT COMMANDS & MENUS ---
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
    markup.row(InlineKeyboardButton(f"💵 Default Amount (₹{def_amt})", callback_data="adm_set_default_amt"))
    markup.row(InlineKeyboardButton("🛍️ Manage Product Buttons & Prices", callback_data="adm_prod_menu"))
    markup.row(InlineKeyboardButton("📦 View Buyers List", callback_data="adm_view_buyers_list"))

    text = (
        f"👑 **Admin Control Panel**\n\n"
        f"• Payment Mode: **{mode}**\n"
        f"• UPI QR Mode: **{upi_mode}**\n"
        f"• UPI ID: `{upi_id}`\n"
        f"• Default Amount: **₹{def_amt}**"
    )
    update_admin_panel(chat_id, text, markup)

def send_normal_upi_payment(user_id, prod):
    amount = get_product_amount(prod)
    upi_url = build_upi_autofill_url(amount, f"{prod['name']} #{prod['id']}")
    pay_msg = prod.get("pay_msg") or DB_STATE.get("payment_msg", "")
    upi_mode = DB_STATE.get("upi_mode", "autofill")
    direct_qr = DB_STATE.get("direct_qr_photo", "")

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
    else:
        qr_buf = make_qr_bytes(upi_url)
        bot.send_photo(user_id, qr_buf, caption=caption, reply_markup=markup, parse_mode="Markdown")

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

        if DB_STATE.get("payment_mode", "normal") == "cashfree":
            qr_info, err = create_cashfree_qr_order(call.from_user, prod)
            if err:
                bot.send_message(user_id, f"⚠️ Cashfree QR error: `{err}`", parse_mode="Markdown")
                return
            oid = qr_info["order_id"]
            with db_lock:
                DB_STATE["active_qr_orders"][oid] = {k: v for k, v in qr_info.items() if k != "qr_bytes"}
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
                    f"📌 **{prod['name']}**\n\n"
                    f"💳 **Cashfree Dynamic QR**\n"
                    f"💰 Amount: ₹{qr_info['amount']:g}\n"
                    f"🆔 Order ID: `{oid}`\n"
                    f"⏳ Valid until: `{exp_str}`"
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
            status = r.json().get("order_status", "UNKNOWN")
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
        if data == "adm_toggle_pay_mode":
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
                "📷 Send the **Direct QR Photo** you want to use (when UPI QR Type is DIRECT_QR):",
                InlineKeyboardMarkup().row(InlineKeyboardButton("🔙 Back", callback_data="adm_back_panel"))
            )

        elif data == "adm_set_default_amt":
            user_states[ADMIN_ID] = "ADM_SET_DEFAULT_AMT"
            update_admin_panel(
                ADMIN_ID,
                f"💵 Current Default Amount: `₹{DB_STATE.get('default_amount', DEFAULT_AMOUNT)}`\n\nSend new default amount (e.g. `98`):",
                InlineKeyboardMarkup().row(InlineKeyboardButton("🔙 Back", callback_data="adm_back_panel"))
            )

        elif data == "adm_prod_menu":
            markup = InlineKeyboardMarkup()
            markup.row(InlineKeyboardButton("❇️ Add New Button", callback_data="adm_add_prod"))
            markup.row(InlineKeyboardButton("💰 Edit Button Amounts / Links", callback_data="adm_prod_edit_list"))
            markup.row(InlineKeyboardButton("🗑️ Delete Button", callback_data="adm_del_prod_list"))
            markup.row(InlineKeyboardButton("🔙 Back to Main Menu", callback_data="adm_back_panel"))
            update_admin_panel(ADMIN_ID, "🛍️ **Product Button Management**", markup)

        elif data == "adm_add_prod":
            user_states[ADMIN_ID] = "ADM_ADD_PROD_NAME"
            update_admin_panel(
                ADMIN_ID,
                "✍️ Enter New Button Name (default price will be ₹98):",
                InlineKeyboardMarkup().row(InlineKeyboardButton("🔙 Cancel", callback_data="adm_prod_menu"))
            )

        elif data == "adm_prod_edit_list":
            markup = InlineKeyboardMarkup()
            for p in DB_STATE.get("products", []):
                amt = get_product_amount(p)
                markup.row(InlineKeyboardButton(f"✏️ {p['name']} (₹{amt:g})", callback_data=f"adm_p_edit_{p['id']}"))
            markup.row(InlineKeyboardButton("🔙 Back", callback_data="adm_prod_menu"))
            update_admin_panel(ADMIN_ID, "📌 Select a product button to edit:", markup)

        elif data.startswith("adm_p_edit_"):
            p_id = data.replace("adm_p_edit_", "", 1)
            prod = next((p for p in DB_STATE["products"] if p["id"] == p_id), None)
            amt = get_product_amount(prod) if prod else DEFAULT_AMOUNT
            markup = InlineKeyboardMarkup()
            markup.row(InlineKeyboardButton(f"💰 Edit Amount (Current ₹{amt:g})", callback_data=f"adm_ped_price_{p_id}"))
            markup.row(InlineKeyboardButton("🔗 Edit Delivery Link", callback_data=f"adm_ped_link_{p_id}"))
            markup.row(InlineKeyboardButton("🔙 Back", callback_data="adm_prod_edit_list"))
            update_admin_panel(ADMIN_ID, f"✏️ Editing **{prod['name'] if prod else p_id}**:", markup)

        elif data.startswith("adm_ped_price_"):
            p_id = data.replace("adm_ped_price_", "", 1)
            user_states[ADMIN_ID] = f"EDIT_P_PRICE_{p_id}"
            update_admin_panel(ADMIN_ID, "💰 Send new amount in INR (e.g. `98` or `199`):", InlineKeyboardMarkup().row(InlineKeyboardButton("🔙 Back", callback_data=f"adm_p_edit_{p_id}")))

        elif data.startswith("adm_ped_link_"):
            p_id = data.replace("adm_ped_link_", "", 1)
            user_states[ADMIN_ID] = f"EDIT_P_LINK_{p_id}"
            update_admin_panel(ADMIN_ID, "🔗 Send new delivery link:", InlineKeyboardMarkup().row(InlineKeyboardButton("🔙 Back", callback_data=f"adm_p_edit_{p_id}")))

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

        elif data == "adm_view_buyers_list":
            buyers = DB_STATE.get("buyers", [])[-15:]
            txt = "📦 **Recent Buyers**\n\n" + ("\n".join(f"• `{b['user_id']}` — {b['product']} ({b['date']})" for b in buyers) or "No buyers yet.")
            update_admin_panel(ADMIN_ID, txt, InlineKeyboardMarkup().row(InlineKeyboardButton("🔙 Back", callback_data="adm_back_panel")))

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

        elif data == "adm_back_panel":
            show_main_admin_menu(ADMIN_ID)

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
            show_main_admin_admin_menu_msg = "✅ Direct QR saved & UPI QR Type set to DIRECT_QR."
            bot.send_message(ADMIN_ID, show_main_admin_admin_menu_msg)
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

        elif state == "ADM_ADD_PROD_NAME" and message.text:
            new_id = str(uuid.uuid4().hex[:8])
            DB_STATE["products"].append({
                "id": new_id,
                "name": message.text.strip(),
                "price": DB_STATE.get("default_amount", DEFAULT_AMOUNT),
                "videos": [],
                "link": "https://example.com",
                "position": len(DB_STATE["products"]) + 1,
                "pay_msg": "",
                "crypto_msg": "",
            })
            save_db()
            user_states[user_id] = f"ADM_ADD_PROD_LINK_{new_id}"
            update_admin_panel(ADMIN_ID, f"✅ Created `{message.text.strip()}` (₹{DB_STATE.get('default_amount', DEFAULT_AMOUNT)}). Now send delivery link:", None)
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
    bot.remove_webhook()
    bot.infinity_polling(timeout=20, long_polling_timeout=10, skip_pending=True)

if __name__ == "__main__":
    threading.Thread(target=run_bot_polling, daemon=True).start()
    threading.Thread(target=auto_broadcast_worker, daemon=True).start()
    threading.Thread(target=qr_expiry_watcher, daemon=True).start()
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False, use_reloader=False)
