import os
import io
import json
import base64
import threading
import time
import uuid
import datetime
import re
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

bot = telebot.TeleBot(TOKEN)
app = Flask(__name__)

# --- IN-MEMORY DATABASE STATE ---
DB_STATE = {
    "welcome_msg": "👋 Hello, {name}!\n\nChoose a plan to get started:",
    "start_videos": [],
    "how_to_use_video": "",
    "payment_mode": "normal",  # "normal" | "cashfree"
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

# --- TELEGRAM CHANNEL DATABASE LOGIC ---
def load_db():
    global DB_STATE
    try:
        chat = bot.get_chat(LOG_CHANNEL_ID)
        if chat.pinned_message and chat.pinned_message.text:
            loaded_data = json.loads(chat.pinned_message.text)
            DB_STATE.update(loaded_data)
            DB_STATE.setdefault("buyers", [])
            DB_STATE.setdefault("payment_mode", "normal")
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
        json_data = json.dumps(DB_STATE, indent=2)
        if chat.pinned_message:
            bot.edit_message_text(json_data, LOG_CHANNEL_ID, chat.pinned_message.message_id)
        else:
            msg = bot.send_message(LOG_CHANNEL_ID, json_data)
            bot.pin_chat_message(LOG_CHANNEL_ID, msg.message_id)
    except Exception:
        pass

load_db()

user_states = {}
admin_panel_msgs = {}
db_lock = threading.Lock()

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

    amount = float(prod.get("price", 10))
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
            "payment_method": {
                "upi": {
                    "channel": "qrcode"
                }
            }
        }
        pr = requests.post(
            f"{cashfree_base_url()}/orders/sessions",
            headers={"Content-Type": "application/json", "x-api-version": CASHFREE_API_VERSION},
            json=pay_payload,
            timeout=20,
        )
        pay_data = pr.json()
        qr_b64 = (
            pay_data.get("data", {})
            .get("payload", {})
            .get("qrcode", "")
        )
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
        price_txt = f" (₹{p.get('price')})" if p.get("price") else ""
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
    markup = InlineKeyboardMarkup()
    markup.row(InlineKeyboardButton(f"🔀 Payment Mode: {mode} (Switch)", callback_data="adm_toggle_pay_mode"))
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

    text = f"👑 **Admin Control Panel**\n\nActive Payment Mode: **{mode}**\nCashfree QR Expiry: **{CASHFREE_EXPIRY_HOURS}h** (1m pre-alert ON)"
    update_admin_panel(chat_id, text, markup)

@bot.callback_query_handler(func=lambda call: call.data == "adm_autobc_menu")
def handle_autobc_direct_click(call):
    try:
        bot.answer_callback_query(call.id)
    except Exception:
        pass
    if call.message.chat.id != ADMIN_ID:
        return
    user_states.pop(ADMIN_ID, None)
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
    update_admin_panel(ADMIN_ID, text, markup)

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
        prod_id = data.split("_")[1]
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
                    f"💰 Amount: ₹{qr_info['amount']}\n"
                    f"🆔 Order ID: `{oid}`\n"
                    f"⏳ Valid until: `{exp_str}` (1m alert enabled)"
                ),
                reply_markup=markup,
                parse_mode="Markdown",
            )
            return

        # Normal QR flow
        markup = InlineKeyboardMarkup()
        markup.row(InlineKeyboardButton("I have paid ✅", callback_data=f"paid_{prod_id}_upi"))
        markup.row(InlineKeyboardButton("Pay with Crypto 💎", callback_data=f"crypto_{prod_id}"))
        markup.row(InlineKeyboardButton("Back 🔙", callback_data="back_home"))

        pay_msg = prod.get("pay_msg") or DB_STATE.get("payment_msg", "")
        pay_photo = DB_STATE.get("payment_photo", "")
        if pay_photo:
            bot.send_photo(user_id, pay_photo, caption=f"{caption}\n\n{pay_msg}", reply_markup=markup, parse_mode="Markdown")
        else:
            bot.send_message(user_id, f"{caption}\n\n{pay_msg}", reply_markup=markup, parse_mode="Markdown")

    elif data.startswith("cf_check_"):
        oid = data.replace("cf_check_", "")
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
        prod_id = data.split("_")[1]
        prod = next((p for p in DB_STATE["products"] if p["id"] == prod_id), None)
        prod_title = f"📌 **Product:** {prod['name']}\n\n" if prod else ""
        crypto_text = (prod.get("crypto_msg") if prod else "") or DB_STATE.get("crypto_pay_msg", "")
        markup = InlineKeyboardMarkup()
        markup.row(InlineKeyboardButton("I have paid ✅", callback_data=f"paid_{prod_id}_binance"))
        markup.row(InlineKeyboardButton("Back 🔙", callback_data="back_home"))
        bot.send_message(user_id, f"{prod_title}{crypto_text}", reply_markup=markup, parse_mode="Markdown")

    elif data.startswith("paid_"):
        parts = data.split("_")
        prod_id = parts[1]
        pay_type = parts[2] if len(parts) > 2 else "upi"
        bot.send_message(user_id, "📸 Please send your payment screenshot.")
        user_states[user_id] = f"WAITING_SCREENSHOT_{prod_id}_{pay_type}"

    if user_id == ADMIN_ID:
        if data == "adm_toggle_pay_mode":
            cur = DB_STATE.get("payment_mode", "normal")
            DB_STATE["payment_mode"] = "cashfree" if cur == "normal" else "normal"
            save_db()
            show_main_admin_menu(ADMIN_ID)

        elif data == "adm_prod_menu":
            markup = InlineKeyboardMarkup()
            markup.row(InlineKeyboardButton("❇️ Add New Button", callback_data="adm_add_prod"))
            markup.row(InlineKeyboardButton("✏️ Edit Details / Price / Links", callback_data="adm_prod_edit_list"))
            markup.row(InlineKeyboardButton("🗑️ Delete Button", callback_data="adm_del_prod_list"))
            markup.row(InlineKeyboardButton("🔙 Back to Main Menu", callback_data="adm_back_panel"))
            update_admin_panel(ADMIN_ID, "🛍️ **Product Button Management**", markup)

        elif data == "adm_add_prod":
            update_admin_panel(ADMIN_ID, "✍️ **Enter New Button Name** (e.g., VIP Plan):", InlineKeyboardMarkup().row(InlineKeyboardButton("🔙 Cancel", callback_data="adm_prod_menu")))
            user_states[ADMIN_ID] = "ADM_ADD_PROD_NAME"

        elif data == "adm_prod_edit_list":
            markup = InlineKeyboardMarkup()
            for p in DB_STATE.get("products", []):
                markup.row(InlineKeyboardButton(f"✏️ {p['name']} (₹{p.get('price', 10)})", callback_data=f"adm_p_edit_{p['id']}"))
            markup.row(InlineKeyboardButton("🔙 Back", callback_data="adm_prod_menu"))
            update_admin_panel(ADMIN_ID, "📌 Select a product to edit:", markup)

        elif data.startswith("adm_p_edit_"):
            p_id = data.replace("adm_p_edit_", "")
            markup = InlineKeyboardMarkup()
            markup.row(InlineKeyboardButton("💰 Edit Price (INR)", callback_data=f"adm_ped_price_{p_id}"))
            markup.row(InlineKeyboardButton("🔗 Edit Delivery Link", callback_data=f"adm_ped_link_{p_id}"))
            markup.row(InlineKeyboardButton("🔙 Back", callback_data="adm_prod_edit_list"))
            update_admin_panel(ADMIN_ID, f"✏️ Editing product `{p_id}`:", markup)

        elif data.startswith("adm_ped_price_"):
            p_id = data.replace("adm_ped_price_", "")
            user_states[ADMIN_ID] = f"EDIT_P_PRICE_{p_id}"
            update_admin_panel(ADMIN_ID, "💰 Send product price in INR (e.g. `199`):", InlineKeyboardMarkup().row(InlineKeyboardButton("🔙 Back", callback_data=f"adm_p_edit_{p_id}")))

        elif data.startswith("adm_ped_link_"):
            p_id = data.replace("adm_ped_link_", "")
            user_states[ADMIN_ID] = f"EDIT_P_LINK_{p_id}"
            update_admin_panel(ADMIN_ID, "🔗 Send new delivery link:", InlineKeyboardMarkup().row(InlineKeyboardButton("🔙 Back", callback_data=f"adm_p_edit_{p_id}")))

        elif data == "adm_back_panel":
            show_main_admin_menu(ADMIN_ID)

@bot.message_handler(content_types=['photo', 'video', 'text', 'document'])
def handle_all_inputs(message):
    user_id = message.chat.id
    if user_id in DB_STATE.get("blocked_users", []):
        return

    state = user_states.get(user_id, "")
    if user_id == ADMIN_ID and state:
        if state == "ADM_ADD_PROD_NAME" and message.text:
            new_id = str(len(DB_STATE["products"]) + 1)
            DB_STATE["products"].append({
                "id": new_id,
                "name": message.text,
                "price": 100,
                "videos": [],
                "link": "https://example.com",
                "position": len(DB_STATE["products"]) + 1,
                "pay_msg": "",
                "crypto_msg": "",
            })
            save_db()
            user_states[user_id] = f"ADM_ADD_PROD_LINK_{new_id}"
            update_admin_panel(ADMIN_ID, f"✅ Created `{message.text}`. Now send delivery link:", None)
            return

        elif state.startswith("ADM_ADD_PROD_LINK_") and message.text:
            p_id = state.replace("ADM_ADD_PROD_LINK_", "")
            prod = next((p for p in DB_STATE["products"] if p["id"] == p_id), None)
            if prod:
                prod["link"] = message.text
                save_db()
            show_main_admin_menu(ADMIN_ID)
            return

        elif state.startswith("EDIT_P_PRICE_") and message.text:
            p_id = state.replace("EDIT_P_PRICE_", "")
            prod = next((p for p in DB_STATE["products"] if p["id"] == p_id), None)
            if prod:
                try:
                    prod["price"] = float(message.text.strip())
                    save_db()
                except ValueError:
                    pass
            show_main_admin_menu(ADMIN_ID)
            return

        elif state.startswith("EDIT_P_LINK_") and message.text:
            p_id = state.replace("EDIT_P_LINK_", "")
            prod = next((p for p in DB_STATE["products"] if p["id"] == p_id), None)
            if prod:
                prod["link"] = message.text
                save_db()
            show_main_admin_menu(ADMIN_ID)
            return

    if state.startswith("WAITING_SCREENSHOT_") and message.content_type == 'photo':
        parts = state.split("_")
        prod_id = parts[2]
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
