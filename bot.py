import os
import asyncio
import logging
from aiohttp import web
from aiogram import Bot, Dispatcher, F, Router
from aiogram.types import (
    Message, ChatJoinRequest, ChatMemberUpdated,
    ReplyKeyboardMarkup, KeyboardButton,
    InlineKeyboardMarkup, InlineKeyboardButton,
    MessageEntity
)
from aiogram.filters import CommandStart, ChatMemberUpdatedFilter, IS_MEMBER, IS_NOT_MEMBER
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup

import database as db

logging.basicConfig(level=logging.INFO)

BOT_TOKEN = os.getenv("BOT_TOKEN")
OWNER_ID = int(os.getenv("OWNER_ID", "0"))  # Tumhari numeric Telegram ID

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
router = Router()
dp.include_router(router)

# --- States for Adding/Removing Messages ---
class AdminStates(StatesGroup):
    waiting_intro = State()
    waiting_msg_content = State()
    waiting_msg_button = State()
    waiting_remove_pos = State()

# --- Exact Admin Panel Keyboard (Screenshot jaisa) ---
def get_admin_keyboard(pin_status: bool):
    pin_text = "ON" if pin_status else "OFF"
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="⚠️ SET INTRO MSG")],
            [KeyboardButton(text="➕ ADD MESSAGE"), KeyboardButton(text="🗑 REMOVE MESSAGE")],
            [KeyboardButton(text="📋 LIST MESSAGES")],
            [KeyboardButton(text="✅ ADD APPROVAL MSG"), KeyboardButton(text="❌ REMOVE APPROVAL MSG")],
            [KeyboardButton(text="🚪 ADD LEAVE MSG"), KeyboardButton(text="🗑 REMOVE LEAVE MSG")],
            [KeyboardButton(text=f"📌 TOGGLE PIN MSG: {pin_text}")]
        ],
        resize_keyboard=True
    )

# --- Helper: Extract Text, Media, Premium Emojis ---
def serialize_message(message: Message):
    data = {
        "content_type": message.content_type,
        "text": message.text or message.caption or "",
        "entities": [],
        "file_id": None,
        "button": None
    }
    
    # Capture Premium Emojis & Formatting Entities
    raw_entities = message.entities or message.caption_entities or []
    premium_count = 0
    for ent in raw_entities:
        ent_dict = {
            "type": ent.type,
            "offset": ent.offset,
            "length": ent.length,
            "url": ent.url,
            "custom_emoji_id": ent.custom_emoji_id
        }
        if ent.type == "custom_emoji":
            premium_count += 1
        data["entities"].append(ent_dict)

    # Media File IDs (APK, Photo, Video, Voice, Audio)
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

# --- Helper: Send Saved Message to User ---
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
        logging.error(f"Failed to send message to {user_id}: {e}")

# --- Admin Check ---
async def is_admin(user_id: int, bot_id: int):
    if user_id == OWNER_ID:
        return True
    cfg = await db.get_bot_config(bot_id)
    return user_id in cfg.get("admins", [])

# --- /start Handler ---
@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    me = await bot.get_me()
    cfg = await db.get_bot_config(me.id)
    if await is_admin(message.from_user.id, me.id):
        await message.answer(
            cfg["intro_msg"],
            reply_markup=get_admin_keyboard(cfg.get("pin_msg", False))
        )
    else:
        await message.answer("👋 Welcome! Channel join request bhejne par aapko saari details mil jayengi.")

# --- Admin Button Flows ---
@router.message(F.text.in_(["➕ ADD MESSAGE", "✅ ADD APPROVAL MSG", "🚪 ADD LEAVE MSG"]))
async def start_add_msg(message: Message, state: FSMContext):
    me = await bot.get_me()
    if not await is_admin(message.from_user.id, me.id):
        return
    
    mapping = {
        "➕ ADD MESSAGE": "join",
        "✅ ADD APPROVAL MSG": "approval",
        "🚪 ADD LEAVE MSG": "leave"
    }
    msg_type = mapping[message.text]
    await state.update_data(msg_type=msg_type)
    await state.set_state(AdminStates.waiting_msg_content)
    await message.answer(
        f"📩 Apna **{msg_type.upper()}** message bhejo (Text, Photo, APK, Video ya Voice note — Premium Emojis ke saath):"
    )

@router.message(AdminStates.waiting_msg_content)
async def capture_msg_content(message: Message, state: FSMContext):
    data = await state.get_data()
    msg_type = data["msg_type"]
    serialized, premium_count = serialize_message(message)
    
    await state.update_data(serialized=serialized, premium_count=premium_count)
    await state.set_state(AdminStates.waiting_msg_button)
    
    await message.answer(
        f"✅ **Message captured!**\n"
        f"✨ Premium emoji captured: **{premium_count}**\n\n"
        f"**Add a button?**\n"
        f"Agar button lagana hai to is format mein bhejo:\n"
        f"`Button Text - https://link.com`\n\n"
        f"Ya bina button ke save karne ke liye **`NO`** likh kar bhejo."
    )

@router.message(AdminStates.waiting_msg_button)
async def capture_msg_button(message: Message, state: FSMContext):
    me = await bot.get_me()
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

    pos = await db.add_sequence_message(me.id, msg_type, serialized)
    btn_count = 1 if serialized.get("button") else 0
    await state.clear()
    await message.answer(
        f"✅ **Saved!**\n"
        f"Position **{pos}** saved with **{btn_count}** button(s)."
    )

@router.message(F.text == "📋 LIST MESSAGES")
async def list_messages(message: Message):
    me = await bot.get_me()
    if not await is_admin(message.from_user.id, me.id):
        return
    msgs = await db.get_sequence_messages(me.id, "join")
    if not msgs:
        await message.answer("📭 Abhi koi Join Request message save nahi hai.")
        return
    text = "📋 **Saved Join Request Sequence:**\n\n"
    for m in msgs:
        preview = (m.get("text") or "[Media Only]")[:35].replace("\n", " ")
        btn = "🔗 Yes" if m.get("button") else "No"
        text += f"**{m['position']}.** [{m['content_type'].upper()}] `{preview}...` | Button: {btn}\n"
    await message.answer(text)

@router.message(F.text.in_(["🗑 REMOVE MESSAGE", "❌ REMOVE APPROVAL MSG", "🗑 REMOVE LEAVE MSG"]))
async def ask_remove_pos(message: Message, state: FSMContext):
    me = await bot.get_me()
    if not await is_admin(message.from_user.id, me.id):
        return
    mapping = {
        "🗑 REMOVE MESSAGE": "join",
        "❌ REMOVE APPROVAL MSG": "approval",
        "🗑 REMOVE LEAVE MSG": "leave"
    }
    await state.update_data(remove_type=mapping[message.text])
    await state.set_state(AdminStates.waiting_remove_pos)
    await message.answer("🔢 Kaunsi **Position** ka message delete karna hai? Number bhejo (e.g., `1`, `2`):")

@router.message(AdminStates.waiting_remove_pos)
async def execute_remove_pos(message: Message, state: FSMContext):
    if not message.text or not message.text.isdigit():
        await message.answer("❌ Sirf number bhejo bhai (jaise `1`).")
        return
    me = await bot.get_me()
    data = await state.get_data()
    ok = await db.remove_sequence_message(me.id, data["remove_type"], int(message.text))
    await state.clear()
    if ok:
        await message.answer(f"✅ Position **{message.text}** delete ho gaya aur baaki messages reorder ho gaye!")
    else:
        await message.answer("❌ Is position par koi message nahi mila.")

@router.message(F.text.startswith("📌 TOGGLE PIN MSG:"))
async def toggle_pin(message: Message):
    me = await bot.get_me()
    if not await is_admin(message.from_user.id, me.id):
        return
    cfg = await db.get_bot_config(me.id)
    new_status = not cfg.get("pin_msg", False)
    await db.update_bot_config(me.id, {"pin_msg": new_status})
    await message.answer(
        f"📌 Pin Message ab **{'ON' if new_status else 'OFF'}** ho gaya hai.",
        reply_markup=get_admin_keyboard(new_status)
    )

# --- CORE TRIGGER 1: Channel Join Request ---
@router.chat_join_request()
async def on_join_request(update: ChatJoinRequest):
    me = await bot.get_me()
    cfg = await db.get_bot_config(me.id)
    msgs = await db.get_sequence_messages(me.id, "join")
    
    for idx, m in enumerate(msgs):
        pin_this = cfg.get("pin_msg", False) and (idx == len(msgs) - 1)
        await send_serialized_message(bot, update.from_user.id, m, pin=pin_this)
        await asyncio.sleep(0.5)  # Sequence order maintain rakhne ke liye chhota delay

# --- CORE TRIGGER 2: Member Approved / Joined & Left ---
@router.chat_member(ChatMemberUpdatedFilter(IS_NOT_MEMBER >> IS_MEMBER))
async def on_user_approved(event: ChatMemberUpdated):
    me = await bot.get_me()
    msgs = await db.get_sequence_messages(me.id, "approval")
    for m in msgs:
        await send_serialized_message(bot, event.new_chat_member.user.id, m)
        await asyncio.sleep(0.5)

@router.chat_member(ChatMemberUpdatedFilter(IS_MEMBER >> IS_NOT_MEMBER))
async def on_user_left(event: ChatMemberUpdated):
    me = await bot.get_me()
    msgs = await db.get_sequence_messages(me.id, "leave")
    for m in msgs:
        await send_serialized_message(bot, event.old_chat_member.user.id, m)
        await asyncio.sleep(0.5)

# --- Keep-Alive Web Server for Cron-Job.org ---
async def health_check(request):
    return web.Response(text="Bot is alive and running 24/7!")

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
    await bot.delete_webhook(drop_pending_updates=True)
    # chat_join_request aur chat_member updates explicitly allow karna zaroori hai
    await dp.start_polling(bot, allowed_updates=["message", "chat_join_request", "chat_member"])

if __name__ == "__main__":
    asyncio.run(main())
