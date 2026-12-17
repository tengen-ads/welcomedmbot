import os
import asyncio
import logging
from aiohttp import web
from aiogram import Bot, Dispatcher, F, Router
from aiogram.types import (
    Update, Message, CallbackQuery, ChatJoinRequest, ChatMemberUpdated,
    ReplyKeyboardMarkup, KeyboardButton,
    InlineKeyboardMarkup, InlineKeyboardButton,
    MessageEntity
)
from aiogram.filters import CommandStart, ChatMemberUpdatedFilter, IS_MEMBER, IS_NOT_MEMBER
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup

import database as db

logging.basicConfig(level=logging.INFO)

MASTER_BOT_TOKEN = os.getenv("BOT_TOKEN")
OWNER_ID = int(os.getenv("OWNER_ID", "0"))
BASE_URL = os.getenv("RENDER_EXTERNAL_URL", "https://welcomedmbot.onrender.com").rstrip("/")

DEFAULT_GREETING = "Hlo {name} 👋 Bhai apka request channel me aa gya h. Thodi der me approve ho jayega ✅"

master_bot = Bot(token=MASTER_BOT_TOKEN)
master_dp = Dispatcher()
master_router = Router()
master_dp.include_router(master_router)

client_bots_cache = {}
client_dp = Dispatcher()
client_router = Router()
client_dp.include_router(client_router)

# Track which user is currently uploading directly to a client bot
pending_client_uploads = {}  # {user_id: {"bot_id": int, "msg_type": str}}

# --- FSM States ---
class MasterStates(StatesGroup):
    waiting_new_token = State()
    waiting_client_admin_id = State()
    waiting_intro = State()
    waiting_greeting_text = State()
    waiting_msg_content = State()
    waiting_msg_button_choice = State()
    waiting_msg_button_input = State()
    waiting_remove_pos = State()
    waiting_reorder = State()
    waiting_grant_admin = State()

# --- Safe Colored Button Helper ---
def make_btn(text: str, style: str = None):
    if style:
        try:
            return KeyboardButton(text=text, style=style)
        except Exception:
            pass
    return KeyboardButton(text=text)

def get_master_home_keyboard(is_owner: bool):
    buttons = [[make_btn("🤖 MY BOTS / MANAGE BOTS", "primary")]]
    if is_owner:
        buttons.insert(0, [make_btn("➕ ADD NEW CLIENT BOT", "success")])
    return ReplyKeyboardMarkup(keyboard=buttons, resize_keyboard=True)

def get_bot_panel_keyboard(pin_status: bool, greeting_on: bool, is_owner: bool):
    pin_text = "ON" if pin_status else "OFF"
    greet_text = "ON" if greeting_on else "OFF"
    kb = [
        [make_btn("⚠️ SET INTRO MSG", "primary"), make_btn(f"👤 AUTO GREETING: {greet_text}", "success" if greeting_on else "danger")],
        [make_btn("✍️ EDIT GREETING MSG", "primary")],
        [make_btn("➕ ADD MESSAGE", "success"), make_btn("🗑 REMOVE MESSAGE", "danger")],
        [make_btn("🔀 REORDER MESSAGE", "primary"), make_btn("📋 LIST MESSAGES", "primary")],
        [make_btn("✅ ADD APPROVAL MSG", "success"), make_btn("❌ REMOVE APPROVAL MSG", "danger")],
        [make_btn("🚪 ADD LEAVE MSG", "success"), make_btn("🗑 REMOVE LEAVE MSG", "danger")],
        [make_btn("📋 LIST APPROVAL MSGS", "primary"), make_btn("📋 LIST LEAVE MSGS", "primary")],
        [make_btn(f"📌 TOGGLE PIN MSG: {pin_text}", "primary")]
    ]
    if is_owner:
        kb.append([make_btn("👤 GIVE CLIENT ACCESS", "success"), make_btn("🗑 DELETE THIS BOT", "danger")])
    kb.append([make_btn("🔙 BACK TO ALL BOTS")])
    return ReplyKeyboardMarkup(keyboard=kb, resize_keyboard=True)

def get_yes_no_button_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="✅ YES (Add Button)", callback_data="add_btn:yes"),
            InlineKeyboardButton(text="❌ NO (Save Directly)", callback_data="add_btn:no")
        ]
    ])

# --- Dynamic Placeholders ({name}, {mention}, {username}) ---
def apply_user_variables(text: str, entities_data: list, user) -> tuple[str, list]:
    if not text:
        return text, []

    full_name = user.full_name or "Member"
    username = f"@{user.username}" if user.username else full_name

    replacements = {
        "{name}": full_name,
        "{username}": username,
        "{mention}": full_name
    }

    ents = [dict(e) for e in entities_data]
    new_text = text

    for placeholder, val in replacements.items():
        while placeholder in new_text:
            idx = new_text.index(placeholder)
            diff = len(val) - len(placeholder)
            new_text = new_text[:idx] + val + new_text[idx + len(placeholder):]

            for e in ents:
                if e["offset"] > idx:
                    e["offset"] += diff
                elif e["offset"] <= idx < e["offset"] + e["length"]:
                    e["length"] += diff

            if placeholder == "{mention}":
                ents.append({
                    "type": "text_mention",
                    "offset": idx,
                    "length": len(val),
                    "user": user
                })

    final_entities = []
    for e in ents:
        if e["type"] == "text_mention" and e.get("user"):
            final_entities.append(
                MessageEntity(type="text_mention", offset=e["offset"], length=e["length"], user=e["user"])
            )
        else:
            final_entities.append(
                MessageEntity(
                    type=e["type"],
                    offset=e["offset"],
                    length=e["length"],
                    url=e.get("url"),
                    custom_emoji_id=e.get("custom_emoji_id")
                )
            )
    return new_text, final_entities

# --- Extract Message & Premium Emojis Directly (NO Download Needed) ---
def extract_message_data(message: Message):
    data = {
        "content_type": message.content_type,
        "text": message.text or message.caption or "",
        "entities": [],
        "file_id": None,
        "button": None
    }
    raw_entities = message.entities or message.caption_entities or []
    premium_count = 0
    for ent in raw_entities:
        data["entities"].append({
            "type": ent.type,
            "offset": ent.offset,
            "length": ent.length,
            "url": ent.url,
            "custom_emoji_id": ent.custom_emoji_id
        })
        if ent.type == "custom_emoji":
            premium_count += 1

    if message.photo:
        data["file_id"] = message.photo[-1].file_id
    elif message.document:
        data["file_id"] = message.document.file_id
    elif message.video:
        data["file_id"] = message.video.file_id
    elif message.voice:
        data["file_id"] = message.voice.file_id
    elif message.audio:
        data["file_id"] = message.audio.file_id

    return data, premium_count

async def send_serialized_message(target_bot: Bot, user, msg_data: dict, pin: bool = False):
    user_id = user.id
    raw_text = msg_data.get("text", "")
    raw_ents = msg_data.get("entities", [])
    text, entities = apply_user_variables(raw_text, raw_ents, user)

    markup = None
    if msg_data.get("button"):
        btn = msg_data["button"]
        markup = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=btn["text"], url=btn["url"])]])

    ctype = msg_data["content_type"]
    file_id = msg_data.get("file_id")
    sent_msg = None

    try:
        if ctype == "text":
            sent_msg = await target_bot.send_message(user_id, text=text, entities=entities, reply_markup=markup, disable_web_page_preview=True)
        elif ctype == "photo":
            sent_msg = await target_bot.send_photo(user_id, photo=file_id, caption=text, caption_entities=entities, reply_markup=markup)
        elif ctype == "document":
            sent_msg = await target_bot.send_document(user_id, document=file_id, caption=text, caption_entities=entities, reply_markup=markup)
        elif ctype == "video":
            sent_msg = await target_bot.send_video(user_id, video=file_id, caption=text, caption_entities=entities, reply_markup=markup)
        elif ctype == "voice":
            sent_msg = await target_bot.send_voice(user_id, voice=file_id, caption=text, caption_entities=entities, reply_markup=markup)
        elif ctype == "audio":
            sent_msg = await target_bot.send_audio(user_id, audio=file_id, caption=text, caption_entities=entities, reply_markup=markup)

        if pin and sent_msg:
            await target_bot.pin_chat_message(chat_id=user_id, message_id=sent_msg.message_id)
        logging.info(f"✅ [SENT OK] Sent {ctype} to user {user_id}")
    except Exception as e:
        logging.error(f"❌ [SEND ERROR] Failed to send {ctype} to {user_id}: {e}")

# --- Shared Client Bot Handlers ---
@client_router.message(CommandStart())
async def client_bot_start(message: Message):
    me_info = await master_bot.get_me()
    await message.answer(
        f"👋 Hello <b>{message.from_user.full_name}</b>!\n"
        f"⚙️ Admin settings ke liye Master Bot (@{me_info.username}) open karein.",
        parse_mode="HTML"
    )

@client_router.message()
async def capture_direct_client_media(message: Message):
    uid = message.from_user.id
    pending = pending_client_uploads.get(uid)
    if not pending:
        return

    bot_id = pending["bot_id"]
    msg_type = pending["msg_type"]
    c_bot = message.bot

    if c_bot.id != bot_id:
        return

    data, premium_count = extract_message_data(message)
    pos = await db.add_sequence_message(bot_id, msg_type, data)
    pending_client_uploads.pop(uid, None)

    await message.answer(
        f"✅ <b>Saved Directly!</b>\n"
        f"<blockquote>Position <b>{pos}</b> ({msg_type.upper()}) saved!\n"
        f"✨ Premium emojis: <b>{premium_count}</b>\n"
        f"📦 Size limit: <b>Unlimited (Direct Save)</b></blockquote>",
        parse_mode="HTML"
    )

@client_router.chat_join_request()
async def handle_join_req(update: ChatJoinRequest):
    c_bot = update.bot
    bot_id = c_bot.id
    user = update.from_user
    logging.info(f"🔥 [JOIN REQUEST] Bot={bot_id} | User={user.id} ({user.full_name}) | Chat={update.chat.title}")
    
    cfg = await db.get_bot_config(bot_id)
    if not cfg:
        return

    # 1. Top Auto-Name Greeting (Always sent FIRST if enabled)
    if cfg.get("auto_greeting", True):
        greet_template = cfg.get("greeting_text", DEFAULT_GREETING)
        greet_text = greet_template.replace("{name}", user.full_name or "Member").replace("{username}", f"@{user.username}" if user.username else (user.full_name or "Member"))
        try:
            await c_bot.send_message(user.id, text=greet_text, disable_web_page_preview=True)
            await asyncio.sleep(0.3)
        except Exception as e:
            logging.error(f"❌ [GREETING ERROR] {e}")

    # 2. Sequence Messages (APKs, Videos, Voice Notes, Premium Emojis)
    msgs = await db.get_sequence_messages(bot_id, "join")
    for idx, m in enumerate(msgs):
        pin_this = cfg.get("pin_msg", False) and (idx == len(msgs) - 1)
        await send_serialized_message(c_bot, user, m, pin=pin_this)
        await asyncio.sleep(0.35)

@client_router.chat_member(ChatMemberUpdatedFilter(IS_NOT_MEMBER >> IS_MEMBER))
async def handle_approved(event: ChatMemberUpdated):
    c_bot = event.bot
    bot_id = c_bot.id
    user = event.new_chat_member.user
    msgs = await db.get_sequence_messages(bot_id, "approval")
    for m in msgs:
        await send_serialized_message(c_bot, user, m)
        await asyncio.sleep(0.35)

@client_router.chat_member(ChatMemberUpdatedFilter(IS_MEMBER >> IS_NOT_MEMBER))
async def handle_left(event: ChatMemberUpdated):
    c_bot = event.bot
    bot_id = c_bot.id
    user = event.old_chat_member.user
    msgs = await db.get_sequence_messages(bot_id, "leave")
    for m in msgs:
        await send_serialized_message(c_bot, user, m)
        await asyncio.sleep(0.35)

# --- Setup Webhook for any Client Bot ---
async def setup_client_bot_webhook(token: str):
    c_bot = Bot(token=token)
    me = await c_bot.get_me()
    webhook_url = f"{BASE_URL}/webhook/client/{me.id}"
    await c_bot.delete_webhook(drop_pending_updates=True)
    await c_bot.set_webhook(
        url=webhook_url,
        allowed_updates=["message", "chat_join_request", "chat_member", "my_chat_member"],
        drop_pending_updates=True
    )
    info = await c_bot.get_webhook_info()
    client_bots_cache[me.id] = c_bot
    logging.info(f"🌐 Webhook verified for @{me.username} ({me.id}) -> {info.url} | Err: {info.last_error_message}")
    return me

async def remove_client_bot_webhook(bot_id: int):
    c_bot = client_bots_cache.pop(bot_id, None)
    if c_bot:
        await c_bot.delete_webhook(drop_pending_updates=True)
        await c_bot.session.close()

# --- Master Bot Handlers ---
@master_router.message(CommandStart())
async def master_start(message: Message, state: FSMContext):
    await state.clear()
    pending_client_uploads.pop(message.from_user.id, None)
    uid = message.from_user.id
    is_owner = (uid == OWNER_ID)
    bots = await db.get_user_accessible_bots(uid, OWNER_ID)

    if not is_owner and not bots:
        await message.answer("⛔ Aapke paas abhi kisi bot ka admin access nahi hai. Admin se sampark karein.")
        return

    await message.answer(
        "🎛 <b>MASTER BOT FACTORY — CONTROL PANEL</b>\n\n"
        "<blockquote>Yahan se aap apne aur apne clients ke saare Welcome Bots add aur manage kar sakte hain.</blockquote>",
        parse_mode="HTML",
        reply_markup=get_master_home_keyboard(is_owner)
    )

@master_router.message(F.text == "🔙 BACK TO ALL BOTS")
async def back_to_bots(message: Message, state: FSMContext):
    await state.clear()
    pending_client_uploads.pop(message.from_user.id, None)
    await show_my_bots(message, state)

@master_router.message(F.text == "🤖 MY BOTS / MANAGE BOTS")
async def show_my_bots(message: Message, state: FSMContext):
    await state.set_state(None)
    pending_client_uploads.pop(message.from_user.id, None)
    uid = message.from_user.id
    bots = await db.get_user_accessible_bots(uid, OWNER_ID)
    if not bots:
        await message.answer("📭 Abhi koi client bot add nahi hai. <b>➕ ADD NEW CLIENT BOT</b> dabakar pehla bot jodein.", parse_mode="HTML")
        return

    inline_kb = []
    for b in bots:
        inline_kb.append([
            InlineKeyboardButton(
                text=f"🤖 {b['first_name']} (@{b['username']})",
                callback_data=f"select_bot:{b['bot_id']}"
            )
        ])
    await message.answer(
        "👇 <b>Apna Bot select karein jise edit karna hai:</b>",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=inline_kb)
    )

@master_router.callback_query(F.data.startswith("select_bot:"))
async def select_bot_callback(call: CallbackQuery, state: FSMContext):
    bot_id = int(call.data.split(":")[1])
    cfg = await db.get_bot_config(bot_id)
    if not cfg:
        await call.answer("Bot nahi mila!", show_alert=True)
        return

    uid = call.from_user.id
    if uid != OWNER_ID and uid not in cfg.get("admins", []):
        await call.answer("Access Denied!", show_alert=True)
        return

    await state.update_data(selected_bot_id=bot_id)
    await state.set_state(None)
    pending_client_uploads.pop(uid, None)
    await call.message.answer(
        f"✅ <b>Selected Bot: {cfg['first_name']} (@{cfg['username']})</b>\n"
        f"<blockquote>{cfg.get('intro_msg', 'Ready to edit!')}</blockquote>",
        parse_mode="HTML",
        reply_markup=get_bot_panel_keyboard(cfg.get("pin_msg", False), cfg.get("auto_greeting", True), uid == OWNER_ID)
    )
    await call.answer()

# --- Add New Client Bot Flow ---
@master_router.message(F.text == "➕ ADD NEW CLIENT BOT")
async def ask_new_bot_token(message: Message, state: FSMContext):
    if message.from_user.id != OWNER_ID:
        return
    await state.set_state(MasterStates.waiting_new_token)
    await message.answer(
        "🔑 Client ke naye bot ka <b>BOT TOKEN</b> bhejo (jo @BotFather se mila hai):",
        parse_mode="HTML"
    )

@master_router.message(MasterStates.waiting_new_token)
async def receive_new_bot_token(message: Message, state: FSMContext):
    token = (message.text or "").strip()
    if ":" not in token:
        await message.answer("❌ Galat Bot Token! Sahi token bhejo (jaise <code>123456789:AAF...</code>).", parse_mode="HTML")
        return

    try:
        me = await setup_client_bot_webhook(token)
        await db.register_client_bot(me.id, token, me.username, me.first_name)
        await state.update_data(new_bot_id=me.id, selected_bot_id=me.id)
        await state.set_state(MasterStates.waiting_client_admin_id)
        await message.answer(
            f"🎉 <b>Bot Live Ho Gaya (Webhook Active)!</b>\n"
            f"<blockquote>🤖 Name: <b>{me.first_name}</b> (@{me.username})</blockquote>\n"
            f"👤 Kya aap kisi client ko is bot ka admin access dena chahte hain?\n"
            f"Client ki <b>Numeric Telegram ID</b> bhejo, ya khud manage karne ke liye <b>SKIP</b> likh kar bhejo.",
            parse_mode="HTML"
        )
    except Exception as e:
        await message.answer(f"❌ Token invalid hai ya connect nahi ho paya:\n<code>{e}</code>", parse_mode="HTML")

@master_router.message(MasterStates.waiting_client_admin_id)
async def receive_client_admin(message: Message, state: FSMContext):
    data = await state.get_data()
    bot_id = data["new_bot_id"]
    txt = (message.text or "").strip()

    if txt.upper() != "SKIP":
        if txt.isdigit():
            await db.add_client_admin(bot_id, int(txt))
            await message.answer(f"✅ Client ID <code>{txt}</code> ko is bot ka access de diya gaya hai!", parse_mode="HTML")
        else:
            await message.answer("❌ Sirf numeric Telegram ID bhejo ya <b>SKIP</b> likho.", parse_mode="HTML")
            return

    cfg = await db.get_bot_config(bot_id)
    await state.set_state(None)
    await message.answer(
        f"⚙️ Ab neeche ke buttons se <b>@{cfg['username']}</b> ke welcome messages set karein:",
        parse_mode="HTML",
        reply_markup=get_bot_panel_keyboard(cfg.get("pin_msg", False), cfg.get("auto_greeting", True), True)
    )

async def get_active_selected_bot(message: Message, state: FSMContext):
    data = await state.get_data()
    bot_id = data.get("selected_bot_id")
    if not bot_id:
        await message.answer("⚠️ Pehle <b>🤖 MY BOTS / MANAGE BOTS</b> se kisi bot ko select karein.", parse_mode="HTML")
        return None, None
    cfg = await db.get_bot_config(bot_id)
    uid = message.from_user.id
    if not cfg or (uid != OWNER_ID and uid not in cfg.get("admins", [])):
        await message.answer("⛔ Is bot par aapka access nahi hai.")
        return None, None
    return bot_id, cfg

# --- Auto-Greeting Toggle & Edit ---
@master_router.message(F.text.startswith("👤 AUTO GREETING:"))
async def toggle_auto_greeting(message: Message, state: FSMContext):
    await state.set_state(None)
    bot_id, cfg = await get_active_selected_bot(message, state)
    if not bot_id:
        return
    new_status = not cfg.get("auto_greeting", True)
    await db.update_bot_config(bot_id, {"auto_greeting": new_status})
    await message.answer(
        f"👤 @{cfg['username']} ke liye Auto-Name Greeting ab <b>{'ON' if new_status else 'OFF'}</b> hai.",
        parse_mode="HTML",
        reply_markup=get_bot_panel_keyboard(cfg.get("pin_msg", False), new_status, message.from_user.id == OWNER_ID)
    )

@master_router.message(F.text == "✍️ EDIT GREETING MSG")
async def ask_greeting_msg(message: Message, state: FSMContext):
    bot_id, cfg = await get_active_selected_bot(message, state)
    if not bot_id:
        return
    current = cfg.get("greeting_text", DEFAULT_GREETING)
    await state.set_state(MasterStates.waiting_greeting_text)
    await message.answer(
        f"✍️ <b>Naya Auto-Name Greeting likh kar bhejo:</b>\n\n"
        f"<blockquote>Current: <code>{current}</code>\n\n"
        f"💡 Naam ke liye <code>{{name}}</code> likhna!</blockquote>",
        parse_mode="HTML"
    )

@master_router.message(MasterStates.waiting_greeting_text)
async def save_greeting_msg(message: Message, state: FSMContext):
    bot_id, cfg = await get_active_selected_bot(message, state)
    if not bot_id:
        return
    await db.update_bot_config(bot_id, {"greeting_text": message.text or DEFAULT_GREETING})
    await state.set_state(None)
    await message.answer(
        "✅ Auto-Name Greeting update ho gaya!",
        reply_markup=get_bot_panel_keyboard(cfg.get("pin_msg", False), cfg.get("auto_greeting", True), message.from_user.id == OWNER_ID)
    )

@master_router.message(F.text == "⚠️ SET INTRO MSG")
async def ask_intro_msg(message: Message, state: FSMContext):
    bot_id, _ = await get_active_selected_bot(message, state)
    if not bot_id:
        return
    await state.set_state(MasterStates.waiting_intro)
    await message.answer("✍️ Naya Intro Message likh kar bhejo:")

@master_router.message(MasterStates.waiting_intro)
async def save_intro_msg(message: Message, state: FSMContext):
    bot_id, cfg = await get_active_selected_bot(message, state)
    if not bot_id:
        return
    await db.update_bot_config(bot_id, {"intro_msg": message.text or ""})
    await state.set_state(None)
    await message.answer(
        "✅ Intro message update ho gaya!",
        reply_markup=get_bot_panel_keyboard(cfg.get("pin_msg", False), cfg.get("auto_greeting", True), message.from_user.id == OWNER_ID)
    )

@master_router.message(F.text.in_(["➕ ADD MESSAGE", "✅ ADD APPROVAL MSG", "🚪 ADD LEAVE MSG"]))
async def start_add_seq_msg(message: Message, state: FSMContext):
    bot_id, cfg = await get_active_selected_bot(message, state)
    if not bot_id:
        return
    mapping = {
        "➕ ADD MESSAGE": "join",
        "✅ ADD APPROVAL MSG": "approval",
        "🚪 ADD LEAVE MSG": "leave"
    }
    msg_type = mapping[message.text]
    await state.update_data(msg_type=msg_type)
    pending_client_uploads[message.from_user.id] = {"bot_id": bot_id, "msg_type": msg_type}
    await state.set_state(MasterStates.waiting_msg_content)
    await message.answer(
        f"📩 Apna <b>{msg_type.upper()}</b> message bhejo:\n\n"
        f"<blockquote>• <b>Text message:</b> Yahan Master Bot mein bhej do.\n"
        f"• <b>Media / APK / 100MB+ Video / Voice:</b> Seedhe <b>@{cfg['username']}</b> ki chat mein bhej do — 1 second mein direct save ho jayega!</blockquote>",
        parse_mode="HTML"
    )

@master_router.message(MasterStates.waiting_msg_content)
async def capture_seq_content(message: Message, state: FSMContext):
    # If user sent media to Master Bot by mistake, guide them gently
    if any([message.photo, message.document, message.video, message.voice, message.audio]):
        data = await state.get_data()
        bot_id = data.get("selected_bot_id")
        cfg = await db.get_bot_config(bot_id)
        if cfg:
            await message.answer(
                f"📦 <b>Media / Video / APK / Voice</b> ko seedhe <b>@{cfg['username']}</b> ki chat mein bhejo!\n"
                f"<blockquote>Wahan bhejte hi bina kisi size limit ke 1 second mein save ho jayega.</blockquote>",
                parse_mode="HTML"
            )
        return

    serialized, premium_count = extract_message_data(message)
    pending_client_uploads.pop(message.from_user.id, None)
    await state.update_data(serialized=serialized)
    await state.set_state(MasterStates.waiting_msg_button_choice)
    await message.answer(
        f"✔️ <b>Message captured!</b>\n"
        f"<blockquote>✨ Premium emoji captured: <b>{premium_count}</b>\n\n"
        f"<b>Add a button?</b>\n"
        f"Neeche <b>YES</b> ya <b>NO</b> dabao:</blockquote>",
        parse_mode="HTML",
        reply_markup=get_yes_no_button_keyboard()
    )

@master_router.callback_query(F.data.in_(["add_btn:yes", "add_btn:no"]))
async def handle_button_choice_callback(call: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    bot_id = data.get("selected_bot_id")
    serialized = data.get("serialized")
    msg_type = data.get("msg_type")

    if not bot_id or not serialized:
        await call.answer("⚠️ Session expire ho gaya, dobara message bhejo.", show_alert=True)
        return

    if call.data == "add_btn:yes":
        await state.set_state(MasterStates.waiting_msg_button_input)
        await call.message.edit_text(
            "🔗 <b>Button ka naam aur link is format mein bhejo:</b>\n"
            "<blockquote><code>JOIN VIP GROUP - https://t.me/your_link</code></blockquote>",
            parse_mode="HTML"
        )
        await call.answer()
        return

    cfg = await db.get_bot_config(bot_id)
    pos = await db.add_sequence_message(bot_id, msg_type, serialized)
    await state.set_state(None)

    await call.message.edit_text(
        f"✔️ <b>Saved</b>\n"
        f"<blockquote>Position <b>{pos}</b> saved with <b>0</b> button(s).</blockquote>\n"
        f"🐉 <b>Message Sequence</b>\n"
        f"<blockquote>These messages are sent automatically on {msg_type.upper()} event.</blockquote>",
        parse_mode="HTML"
    )
    await call.message.answer(
        f"⚙️ <b>@{cfg['username']}</b> — Agla action chunein:",
        parse_mode="HTML",
        reply_markup=get_bot_panel_keyboard(cfg.get("pin_msg", False), cfg.get("auto_greeting", True), call.from_user.id == OWNER_ID)
    )
    await call.answer("Saved without button!")

@master_router.message(MasterStates.waiting_msg_button_input)
async def capture_seq_button_text(message: Message, state: FSMContext):
    bot_id, cfg = await get_active_selected_bot(message, state)
    if not bot_id:
        return
    data = await state.get_data()
    serialized = data["serialized"]
    msg_type = data["msg_type"]

    if message.text and "-" in message.text:
        parts = message.text.split("-", 1)
        serialized["button"] = {"text": parts[0].strip(), "url": parts[1].strip()}
    else:
        await message.answer(
            "❌ Format galat hai! Aise bhejo:\n<code>JOIN VIP GROUP - https://t.me/...</code>",
            parse_mode="HTML"
        )
        return

    pos = await db.add_sequence_message(bot_id, msg_type, serialized)
    await state.set_state(None)
    await message.answer(
        f"✔️ <b>Saved</b>\n"
        f"<blockquote>Position <b>{pos}</b> saved with <b>1</b> button(s).</blockquote>\n"
        f"🐉 <b>Message Sequence</b>\n"
        f"<blockquote>These messages are sent automatically on {msg_type.upper()} event.</blockquote>",
        parse_mode="HTML",
        reply_markup=get_bot_panel_keyboard(cfg.get("pin_msg", False), cfg.get("auto_greeting", True), message.from_user.id == OWNER_ID)
    )

@master_router.message(F.text.in_(["📋 LIST MESSAGES", "📋 LIST APPROVAL MSGS", "📋 LIST LEAVE MSGS"]))
async def list_seq_msgs(message: Message, state: FSMContext):
    await state.set_state(None)
    pending_client_uploads.pop(message.from_user.id, None)
    bot_id, cfg = await get_active_selected_bot(message, state)
    if not bot_id:
        return
    mapping = {
        "📋 LIST MESSAGES": "join",
        "📋 LIST APPROVAL MSGS": "approval",
        "📋 LIST LEAVE MSGS": "leave"
    }
    mtype = mapping[message.text]
    msgs = await db.get_sequence_messages(bot_id, mtype)
    if not msgs:
        await message.answer(f"📭 @{cfg['username']} ke liye abhi koi <b>{mtype.upper()}</b> message save nahi hai.", parse_mode="HTML")
        return
    out = f"📋 <b>@{cfg['username']} — {mtype.upper()} Sequence:</b>\n<blockquote>"
    for m in msgs:
        preview = (m.get("text") or "[Media Only]")[:32].replace("\n", " ")
        btn = "🔗 Yes" if m.get("button") else "No"
        out += f"<b>{m['position']}.</b> [{m['content_type'].upper()}] {preview}... | Btn: {btn}\n"
    out += "</blockquote>"
    await message.answer(out, parse_mode="HTML")

@master_router.message(F.text.in_(["🗑 REMOVE MESSAGE", "❌ REMOVE APPROVAL MSG", "🗑 REMOVE LEAVE MSG"]))
async def ask_remove_seq(message: Message, state: FSMContext):
    pending_client_uploads.pop(message.from_user.id, None)
    bot_id, _ = await get_active_selected_bot(message, state)
    if not bot_id:
        return
    mapping = {
        "🗑 REMOVE MESSAGE": "join",
        "❌ REMOVE APPROVAL MSG": "approval",
        "🗑 REMOVE LEAVE MSG": "leave"
    }
    await state.update_data(remove_type=mapping[message.text])
    await state.set_state(MasterStates.waiting_remove_pos)
    await message.answer("🔢 Kaunsi <b>Position</b> delete karni hai? Number bhejo (e.g., <code>1</code>, <code>2</code>):", parse_mode="HTML")

@master_router.message(MasterStates.waiting_remove_pos)
async def exec_remove_seq(message: Message, state: FSMContext):
    bot_id, cfg = await get_active_selected_bot(message, state)
    if not bot_id:
        return
    if not message.text or not message.text.isdigit():
        await message.answer("❌ Sirf number bhejo bhai.")
        return
    data = await state.get_data()
    ok = await db.remove_sequence_message(bot_id, data["remove_type"], int(message.text))
    await state.set_state(None)
    if ok:
        await message.answer(
            f"✅ Position <b>{message.text}</b> delete ho gaya!",
            parse_mode="HTML",
            reply_markup=get_bot_panel_keyboard(cfg.get("pin_msg", False), cfg.get("auto_greeting", True), message.from_user.id == OWNER_ID)
        )
    else:
        await message.answer("❌ Is position par koi message nahi mila.")

@master_router.message(F.text == "🔀 REORDER MESSAGE")
async def ask_reorder(message: Message, state: FSMContext):
    pending_client_uploads.pop(message.from_user.id, None)
    bot_id, _ = await get_active_selected_bot(message, state)
    if not bot_id:
        return
    await state.set_state(MasterStates.waiting_reorder)
    await message.answer("🔀 Kis position ko kahan bhejna hai? Format: <code>old new</code> (jaise <code>3 1</code>):", parse_mode="HTML")

@master_router.message(MasterStates.waiting_reorder)
async def exec_reorder(message: Message, state: FSMContext):
    bot_id, cfg = await get_active_selected_bot(message, state)
    if not bot_id:
        return
    parts = (message.text or "").split()
    if len(parts) != 2 or not parts[0].isdigit() or not parts[1].isdigit():
        await message.answer("❌ Galat format! Aise bhejo: <code>3 1</code>", parse_mode="HTML")
        return
    ok = await db.reorder_sequence_messages(bot_id, "join", int(parts[0]), int(parts[1]))
    await state.set_state(None)
    if ok:
        await message.answer(
            f"✅ Position <b>{parts[0]}</b> ko <b>{parts[1]}</b> par move kar diya gaya!",
            parse_mode="HTML",
            reply_markup=get_bot_panel_keyboard(cfg.get("pin_msg", False), cfg.get("auto_greeting", True), message.from_user.id == OWNER_ID)
        )
    else:
        await message.answer("❌ Invalid positions! <b>📋 LIST MESSAGES</b> check karo.", parse_mode="HTML")

@master_router.message(F.text.startswith("📌 TOGGLE PIN MSG:"))
async def toggle_bot_pin(message: Message, state: FSMContext):
    await state.set_state(None)
    pending_client_uploads.pop(message.from_user.id, None)
    bot_id, cfg = await get_active_selected_bot(message, state)
    if not bot_id:
        return
    new_status = not cfg.get("pin_msg", False)
    await db.update_bot_config(bot_id, {"pin_msg": new_status})
    await message.answer(
        f"📌 @{cfg['username']} ke liye Pin Message ab <b>{'ON' if new_status else 'OFF'}</b> hai.",
        parse_mode="HTML",
        reply_markup=get_bot_panel_keyboard(new_status, cfg.get("auto_greeting", True), message.from_user.id == OWNER_ID)
    )

@master_router.message(F.text == "👤 GIVE CLIENT ACCESS")
async def ask_grant_admin(message: Message, state: FSMContext):
    if message.from_user.id != OWNER_ID:
        return
    bot_id, _ = await get_active_selected_bot(message, state)
    if not bot_id:
        return
    await state.set_state(MasterStates.waiting_grant_admin)
    await message.answer("👤 Client ki <b>Numeric Telegram ID</b> bhejo jise is bot ka edit access dena hai:", parse_mode="HTML")

@master_router.message(MasterStates.waiting_grant_admin)
async def exec_grant_admin(message: Message, state: FSMContext):
    if message.from_user.id != OWNER_ID:
        return
    bot_id, cfg = await get_active_selected_bot(message, state)
    if not bot_id:
        return
    txt = (message.text or "").strip()
    if not txt.isdigit():
        await message.answer("❌ Sirf numeric Telegram ID bhejo.")
        return
    await db.add_client_admin(bot_id, int(txt))
    await state.set_state(None)
    await message.answer(
        f"✅ Client <code>{txt}</code> ko <b>@{cfg['username']}</b> ka admin access mil gaya hai!",
        parse_mode="HTML",
        reply_markup=get_bot_panel_keyboard(cfg.get("pin_msg", False), cfg.get("auto_greeting", True), True)
    )

@master_router.message(F.text == "🗑 DELETE THIS BOT")
async def delete_selected_bot(message: Message, state: FSMContext):
    if message.from_user.id != OWNER_ID:
        return
    bot_id, cfg = await get_active_selected_bot(message, state)
    if not bot_id:
        return
    await remove_client_bot_webhook(bot_id)
    await db.delete_client_bot(bot_id)
    await state.clear()
    await message.answer(
        f"🗑 Bot <b>@{cfg['username']}</b> ko system se hata diya gaya hai.",
        parse_mode="HTML",
        reply_markup=get_master_home_keyboard(True)
    )

# --- Webhook Receiver Endpoint for Client Bots ---
async def handle_client_webhook(request: web.Request):
    bot_id = int(request.match_info["bot_id"])
    data = await request.json()
    logging.info(f"📩 [RAW WEBHOOK HIT] bot_id={bot_id} | keys={list(data.keys())}")
    
    c_bot = client_bots_cache.get(bot_id)
    if not c_bot:
        cfg = await db.get_bot_config(bot_id)
        if not cfg:
            return web.Response(status=404, text="Bot not found")
        c_bot = Bot(token=cfg["token"])
        client_bots_cache[bot_id] = c_bot

    try:
        update = Update.model_validate(data, context={"bot": c_bot})
        await client_dp.feed_update(c_bot, update)
    except Exception as e:
        logging.exception(f"❌ Webhook handler error for bot {bot_id}: {e}")
    return web.Response(text="OK")

# --- Keep-Alive Web Server ---
async def health_check(request):
    return web.Response(text=f"Master Bot & Webhooks Alive! Active Bots: {len(client_bots_cache)}")

async def main():
    app = web.Application()
    app.router.add_get("/", health_check)
    app.router.add_get("/ping", health_check)
    app.router.add_post("/webhook/client/{bot_id}", handle_client_webhook)

    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.getenv("PORT", 8080))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()

    saved_bots = await db.get_all_active_bots()
    for b in saved_bots:
        try:
            await setup_client_bot_webhook(b["token"])
        except Exception as e:
            logging.error(f"Failed to set webhook for {b.get('username')}: {e}")

    await master_bot.delete_webhook(drop_pending_updates=True)
    await master_dp.start_polling(master_bot, allowed_updates=["message", "callback_query"])

if __name__ == "__main__":
    asyncio.run(main())
