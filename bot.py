import os
import asyncio
import logging
from aiohttp import web
from aiogram import Bot, Dispatcher, F, Router
from aiogram.types import (
    Message, CallbackQuery, ChatJoinRequest, ChatMemberUpdated,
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

master_bot = Bot(token=MASTER_BOT_TOKEN)
master_dp = Dispatcher()
master_router = Router()
master_dp.include_router(master_router)

# Live running client bots registry: {bot_id: {"bot": Bot, "task": asyncio.Task}}
running_bots = {}

# --- FSM States ---
class MasterStates(StatesGroup):
    waiting_new_token = State()
    waiting_client_admin_id = State()
    waiting_intro = State()
    waiting_msg_content = State()
    waiting_msg_button = State()
    waiting_remove_pos = State()
    waiting_reorder = State()
    waiting_grant_admin = State()

# --- Keyboards ---
def get_master_home_keyboard(is_owner: bool):
    buttons = [[KeyboardButton(text="🤖 MY BOTS / MANAGE BOTS")]]
    if is_owner:
        buttons.insert(0, [KeyboardButton(text="➕ ADD NEW CLIENT BOT")])
    return ReplyKeyboardMarkup(keyboard=buttons, resize_keyboard=True)

def get_bot_panel_keyboard(pin_status: bool, is_owner: bool):
    pin_text = "ON" if pin_status else "OFF"
    kb = [
        [KeyboardButton(text="⚠️ SET INTRO MSG")],
        [KeyboardButton(text="➕ ADD MESSAGE"), KeyboardButton(text="🗑 REMOVE MESSAGE")],
        [KeyboardButton(text="🔀 REORDER MESSAGE"), KeyboardButton(text="📋 LIST MESSAGES")],
        [KeyboardButton(text="✅ ADD APPROVAL MSG"), KeyboardButton(text="❌ REMOVE APPROVAL MSG")],
        [KeyboardButton(text="🚪 ADD LEAVE MSG"), KeyboardButton(text="🗑 REMOVE LEAVE MSG")],
        [KeyboardButton(text="📋 LIST APPROVAL MSGS"), KeyboardButton(text="📋 LIST LEAVE MSGS")],
        [KeyboardButton(text=f"📌 TOGGLE PIN MSG: {pin_text}")]
    ]
    if is_owner:
        kb.append([KeyboardButton(text="👤 GIVE CLIENT ACCESS"), KeyboardButton(text="🗑 DELETE THIS BOT")])
    kb.append([KeyboardButton(text="🔙 BACK TO ALL BOTS")])
    return ReplyKeyboardMarkup(keyboard=kb, resize_keyboard=True)

# --- Message Serialization & Sending ---
def serialize_message(message: Message):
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

async def send_serialized_message(target_bot: Bot, user_id: int, msg_data: dict, pin: bool = False):
    entities = [
        MessageEntity(
            type=e["type"],
            offset=e["offset"],
            length=e["length"],
            url=e.get("url"),
            custom_emoji_id=e.get("custom_emoji_id")
        ) for e in msg_data.get("entities", [])
    ]
    markup = None
    if msg_data.get("button"):
        btn = msg_data["button"]
        markup = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=btn["text"], url=btn["url"])]])

    ctype = msg_data["content_type"]
    text = msg_data.get("text", "")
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
    except Exception as e:
        logging.error(f"Error sending DM to {user_id}: {e}")

# --- Client Bot Worker (Fixed & Direct Bot Binding) ---
def create_client_dispatcher(bot_id: int, c_bot: Bot):
    cdp = Dispatcher()
    crouter = Router()
    cdp.include_router(crouter)

    @crouter.message(CommandStart())
    async def client_bot_start(message: Message):
        me_info = await master_bot.get_me()
        await message.answer(
            f"👋 Hello! Main ek Automated Channel Welcome Bot hoon.\n"
            f"⚙️ Admin settings ke liye Master Bot (@{me_info.username}) open karein."
        )

    @crouter.chat_join_request()
    async def handle_join_req(update: ChatJoinRequest):
        user_id = update.from_user.id
        logging.info(f"[JOIN REQUEST] Bot {bot_id} received request from user {user_id}")
        cfg = await db.get_bot_config(bot_id)
        if not cfg:
            return
        msgs = await db.get_sequence_messages(bot_id, "join")
        for idx, m in enumerate(msgs):
            pin_this = cfg.get("pin_msg", False) and (idx == len(msgs) - 1)
            await send_serialized_message(c_bot, user_id, m, pin=pin_this)
            await asyncio.sleep(0.5)

    @crouter.chat_member(ChatMemberUpdatedFilter(IS_NOT_MEMBER >> IS_MEMBER))
    async def handle_approved(event: ChatMemberUpdated):
        user_id = event.new_chat_member.user.id
        logging.info(f"[APPROVED/JOINED] Bot {bot_id} user {user_id}")
        msgs = await db.get_sequence_messages(bot_id, "approval")
        for m in msgs:
            await send_serialized_message(c_bot, user_id, m)
            await asyncio.sleep(0.5)

    @crouter.chat_member(ChatMemberUpdatedFilter(IS_MEMBER >> IS_NOT_MEMBER))
    async def handle_left(event: ChatMemberUpdated):
        user_id = event.old_chat_member.user.id
        logging.info(f"[LEFT] Bot {bot_id} user {user_id}")
        msgs = await db.get_sequence_messages(bot_id, "leave")
        for m in msgs:
            await send_serialized_message(c_bot, user_id, m)
            await asyncio.sleep(0.5)

    return cdp

async def start_client_bot_instance(token: str):
    c_bot = Bot(token=token)
    me = await c_bot.get_me()
    if me.id in running_bots:
        await stop_client_bot_instance(me.id)

    await c_bot.delete_webhook(drop_pending_updates=True)
    cdp = create_client_dispatcher(me.id, c_bot)
    task = asyncio.create_task(
        cdp.start_polling(c_bot, allowed_updates=["message", "chat_join_request", "chat_member"], handle_signals=False)
    )
    running_bots[me.id] = {"bot": c_bot, "task": task}
    logging.info(f"Started client bot @{me.username} ({me.id})")
    return me

async def stop_client_bot_instance(bot_id: int):
    entry = running_bots.pop(bot_id, None)
    if entry:
        entry["task"].cancel()
        await entry["bot"].session.close()

# --- Master Bot Handlers ---
@master_router.message(CommandStart())
async def master_start(message: Message, state: FSMContext):
    await state.clear()
    uid = message.from_user.id
    is_owner = (uid == OWNER_ID)
    bots = await db.get_user_accessible_bots(uid, OWNER_ID)

    if not is_owner and not bots:
        await message.answer("⛔ Aapke paas abhi kisi bot ka admin access nahi hai. Admin se sampark karein.")
        return

    await message.answer(
        "🎛 **MASTER BOT FACTORY — CONTROL PANEL**\n\n"
        "Yahan se aap apne aur apne clients ke saare Welcome Bots add aur manage kar sakte hain:",
        reply_markup=get_master_home_keyboard(is_owner)
    )

@master_router.message(F.text == "🔙 BACK TO ALL BOTS")
async def back_to_bots(message: Message, state: FSMContext):
    await state.clear()
    await show_my_bots(message)

@master_router.message(F.text == "🤖 MY BOTS / MANAGE BOTS")
async def show_my_bots(message: Message):
    uid = message.from_user.id
    bots = await db.get_user_accessible_bots(uid, OWNER_ID)
    if not bots:
        await message.answer("📭 Abhi koi client bot add nahi hai. **`➕ ADD NEW CLIENT BOT`** dabakar pehla bot jodein.")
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
        "👇 **Apna Bot select karein jise edit karna hai:**",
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
    await call.message.answer(
        f"✅ Selected Bot: **{cfg['first_name']}** (@{cfg['username']})\n\n"
        f"{cfg.get('intro_msg', '')}",
        reply_markup=get_bot_panel_keyboard(cfg.get("pin_msg", False), uid == OWNER_ID)
    )
    await call.answer()

# --- Add New Client Bot Flow ---
@master_router.message(F.text == "➕ ADD NEW CLIENT BOT")
async def ask_new_bot_token(message: Message, state: FSMContext):
    if message.from_user.id != OWNER_ID:
        return
    await state.set_state(MasterStates.waiting_new_token)
    await message.answer(
        "🔑 Client ke naye bot ka **BOT TOKEN** bhejo (jo `@BotFather` se mila hai):"
    )

@master_router.message(MasterStates.waiting_new_token)
async def receive_new_bot_token(message: Message, state: FSMContext):
    token = (message.text or "").strip()
    if ":" not in token:
        await message.answer("❌ Galat Bot Token! Sahi token bhejo (jaise `123456789:AAF...`).")
        return

    try:
        me = await start_client_bot_instance(token)
        await db.register_client_bot(me.id, token, me.username, me.first_name)
        await state.update_data(new_bot_id=me.id, selected_bot_id=me.id)
        await state.set_state(MasterStates.waiting_client_admin_id)
        await message.answer(
            f"🎉 **Bot Live Ho Gaya!**\n"
            f"🤖 Name: **{me.first_name}** (@{me.username})\n\n"
            f"👤 Kya aap kisi client ko is bot ka admin access dena chahte hain?\n"
            f"Client ki **Numeric Telegram ID** bhejo, ya khud manage karne ke liye **`SKIP`** likh kar bhejo."
        )
    except Exception as e:
        await message.answer(f"❌ Token invalid hai ya connect nahi ho paya:\n`{e}`")

@master_router.message(MasterStates.waiting_client_admin_id)
async def receive_client_admin(message: Message, state: FSMContext):
    data = await state.get_data()
    bot_id = data["new_bot_id"]
    txt = (message.text or "").strip()

    if txt.upper() != "SKIP":
        if txt.isdigit():
            await db.add_client_admin(bot_id, int(txt))
            await message.answer(f"✅ Client ID `{txt}` ko is bot ka access de diya gaya hai!")
        else:
            await message.answer("❌ Sirf numeric Telegram ID bhejo ya `SKIP` likho.")
            return

    cfg = await db.get_bot_config(bot_id)
    await state.set_state(None)
    await message.answer(
        f"⚙️ Ab neeche ke buttons se **@{cfg['username']}** ke welcome messages set karein:",
        reply_markup=get_bot_panel_keyboard(cfg.get("pin_msg", False), True)
    )

# --- Helper to verify selected bot ---
async def get_active_selected_bot(message: Message, state: FSMContext):
    data = await state.get_data()
    bot_id = data.get("selected_bot_id")
    if not bot_id:
        await message.answer("⚠️ Pehle **`🤖 MY BOTS / MANAGE BOTS`** se kisi bot ko select karein.")
        return None, None
    cfg = await db.get_bot_config(bot_id)
    uid = message.from_user.id
    if not cfg or (uid != OWNER_ID and uid not in cfg.get("admins", [])):
        await message.answer("⛔ Is bot par aapka access nahi hai.")
        return None, None
    return bot_id, cfg

# --- Bot Panel Actions (Add/Remove/Reorder/List/Intro/Pin) ---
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
        reply_markup=get_bot_panel_keyboard(cfg.get("pin_msg", False), message.from_user.id == OWNER_ID)
    )

@master_router.message(F.text.in_(["➕ ADD MESSAGE", "✅ ADD APPROVAL MSG", "🚪 ADD LEAVE MSG"]))
async def start_add_seq_msg(message: Message, state: FSMContext):
    bot_id, _ = await get_active_selected_bot(message, state)
    if not bot_id:
        return
    mapping = {
        "➕ ADD MESSAGE": "join",
        "✅ ADD APPROVAL MSG": "approval",
        "🚪 ADD LEAVE MSG": "leave"
    }
    await state.update_data(msg_type=mapping[message.text])
    await state.set_state(MasterStates.waiting_msg_content)
    await message.answer(
        f"📩 Apna **{mapping[message.text].upper()}** message bhejo (Text, Photo, APK, Video ya Voice note — Premium Emojis ke saath):"
    )

@master_router.message(MasterStates.waiting_msg_content)
async def capture_seq_content(message: Message, state: FSMContext):
    serialized, premium_count = serialize_message(message)
    await state.update_data(serialized=serialized)
    await state.set_state(MasterStates.waiting_msg_button)
    await message.answer(
        f"✅ **Message captured!**\n"
        f"✨ Premium emoji captured: **{premium_count}**\n\n"
        f"**Add a button?**\n"
        f"Format: `Button Text - https://link.com`\n"
        f"Ya bina button ke save karne ke liye **`NO`** likho."
    )

@master_router.message(MasterStates.waiting_msg_button)
async def capture_seq_button(message: Message, state: FSMContext):
    bot_id, cfg = await get_active_selected_bot(message, state)
    if not bot_id:
        return
    data = await state.get_data()
    serialized = data["serialized"]
    msg_type = data["msg_type"]

    if message.text and message.text.strip().upper() != "NO":
        if "-" in message.text:
            parts = message.text.split("-", 1)
            serialized["button"] = {"text": parts[0].strip(), "url": parts[1].strip()}
        else:
            await message.answer("❌ Format galat hai! Aise bhejo: `JOIN VIP GROUP - https://t.me/...` ya `NO` likho.")
            return

    pos = await db.add_sequence_message(bot_id, msg_type, serialized)
    btn_count = 1 if serialized.get("button") else 0
    await state.set_state(None)
    await message.answer(
        f"✅ **Saved for @{cfg['username']}!**\nPosition **{pos}** saved with **{btn_count}** button(s).",
        reply_markup=get_bot_panel_keyboard(cfg.get("pin_msg", False), message.from_user.id == OWNER_ID)
    )

@master_router.message(F.text.in_(["📋 LIST MESSAGES", "📋 LIST APPROVAL MSGS", "📋 LIST LEAVE MSGS"]))
async def list_seq_msgs(message: Message, state: FSMContext):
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
        await message.answer(f"📭 @{cfg['username']} ke liye abhi koi **{mtype.upper()}** message save nahi hai.")
        return
    out = f"📋 **@{cfg['username']} — {mtype.upper()} Sequence:**\n\n"
    for m in msgs:
        preview = (m.get("text") or "[Media Only]")[:35].replace("\n", " ")
        btn = "🔗 Yes" if m.get("button") else "No"
        out += f"**{m['position']}.** [{m['content_type'].upper()}] `{preview}...` | Button: {btn}\n"
    await message.answer(out)

@master_router.message(F.text.in_(["🗑 REMOVE MESSAGE", "❌ REMOVE APPROVAL MSG", "🗑 REMOVE LEAVE MSG"]))
async def ask_remove_seq(message: Message, state: FSMContext):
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
    await message.answer("🔢 Kaunsi **Position** delete karni hai? Number bhejo (e.g., `1`, `2`):")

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
            f"✅ Position **{message.text}** delete ho gaya!",
            reply_markup=get_bot_panel_keyboard(cfg.get("pin_msg", False), message.from_user.id == OWNER_ID)
        )
    else:
        await message.answer("❌ Is position par koi message nahi mila.")

@master_router.message(F.text == "🔀 REORDER MESSAGE")
async def ask_reorder(message: Message, state: FSMContext):
    bot_id, _ = await get_active_selected_bot(message, state)
    if not bot_id:
        return
    await state.set_state(MasterStates.waiting_reorder)
    await message.answer("🔀 Kis position ko kahan bhejna hai? Format: `old new` (jaise `3 1` likhne se Position 3 sabse upar aa jayega):")

@master_router.message(MasterStates.waiting_reorder)
async def exec_reorder(message: Message, state: FSMContext):
    bot_id, cfg = await get_active_selected_bot(message, state)
    if not bot_id:
        return
    parts = (message.text or "").split()
    if len(parts) != 2 or not parts[0].isdigit() or not parts[1].isdigit():
        await message.answer("❌ Galat format! Aise bhejo: `3 1`")
        return
    ok = await db.reorder_sequence_messages(bot_id, "join", int(parts[0]), int(parts[1]))
    await state.set_state(None)
    if ok:
        await message.answer(
            f"✅ Position **{parts[0]}** ko **{parts[1]}** par move kar diya gaya!",
            reply_markup=get_bot_panel_keyboard(cfg.get("pin_msg", False), message.from_user.id == OWNER_ID)
        )
    else:
        await message.answer("❌ Invalid positions! `📋 LIST MESSAGES` check karo.")

@master_router.message(F.text.startswith("📌 TOGGLE PIN MSG:"))
async def toggle_bot_pin(message: Message, state: FSMContext):
    bot_id, cfg = await get_active_selected_bot(message, state)
    if not bot_id:
        return
    new_status = not cfg.get("pin_msg", False)
    await db.update_bot_config(bot_id, {"pin_msg": new_status})
    await message.answer(
        f"📌 @{cfg['username']} ke liye Pin Message ab **{'ON' if new_status else 'OFF'}** hai.",
        reply_markup=get_bot_panel_keyboard(new_status, message.from_user.id == OWNER_ID)
    )

@master_router.message(F.text == "👤 GIVE CLIENT ACCESS")
async def ask_grant_admin(message: Message, state: FSMContext):
    if message.from_user.id != OWNER_ID:
        return
    bot_id, _ = await get_active_selected_bot(message, state)
    if not bot_id:
        return
    await state.set_state(MasterStates.waiting_grant_admin)
    await message.answer("👤 Client ki **Numeric Telegram ID** bhejo jise is bot ka edit access dena hai:")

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
        f"✅ Client `{txt}` ko **@{cfg['username']}** ka admin access mil gaya hai!",
        reply_markup=get_bot_panel_keyboard(cfg.get("pin_msg", False), True)
    )

@master_router.message(F.text == "🗑 DELETE THIS BOT")
async def delete_selected_bot(message: Message, state: FSMContext):
    if message.from_user.id != OWNER_ID:
        return
    bot_id, cfg = await get_active_selected_bot(message, state)
    if not bot_id:
        return
    await stop_client_bot_instance(bot_id)
    await db.delete_client_bot(bot_id)
    await state.clear()
    await message.answer(
        f"🗑 Bot **@{cfg['username']}** ko system se hata diya gaya hai.",
        reply_markup=get_master_home_keyboard(True)
    )

# --- Keep-Alive Web Server ---
async def health_check(request):
    return web.Response(text=f"Master Bot Alive! Active Client Bots: {len(running_bots)}")

async def start_web_server():
    app = web.Application()
    app.router.add_get("/", health_check)
    app.router.add_get("/ping", health_check)
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.getenv("PORT", 8080))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()

async def main():
    await start_web_server()
    # Boot all saved client bots from MongoDB
    saved_bots = await db.get_all_active_bots()
    for b in saved_bots:
        try:
            await start_client_bot_instance(b["token"])
        except Exception as e:
            logging.error(f"Failed to boot saved bot {b.get('username')}: {e}")

    await master_bot.delete_webhook(drop_pending_updates=True)
    await master_dp.start_polling(master_bot, allowed_updates=["message", "callback_query"])

if __name__ == "__main__":
    asyncio.run(main())
