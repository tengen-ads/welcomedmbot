import os
from motor.motor_asyncio import AsyncIOMotorClient

MONGO_URI = os.getenv("MONGO_URI")
client = AsyncIOMotorClient(MONGO_URI)
db = client["welcome_bot_db"]

bots_col = db["managed_bots"]
messages_col = db["bot_messages"]

async def register_client_bot(bot_id: int, token: str, username: str, first_name: str, client_admin_id: int = None):
    existing = await bots_col.find_one({"bot_id": bot_id})
    admins = existing.get("admins", []) if existing else []
    if client_admin_id and client_admin_id not in admins:
        admins.append(client_admin_id)

    update_data = {
        "bot_id": bot_id,
        "token": token,
        "username": username,
        "first_name": first_name,
        "admins": admins,
        "active": True
    }
    if not existing:
        update_data["intro_msg"] = f"👋 Welcome to **{first_name}** (@{username}) Control Panel!"
        update_data["pin_msg"] = False

    await bots_col.update_one({"bot_id": bot_id}, {"$set": update_data}, upsert=True)
    return await bots_col.find_one({"bot_id": bot_id})

async def get_all_active_bots():
    cursor = bots_col.find({"active": True})
    return await cursor.to_list(length=200)

async def get_user_accessible_bots(user_id: int, owner_id: int):
    if user_id == owner_id:
        cursor = bots_col.find({"active": True})
    else:
        cursor = bots_col.find({"active": True, "admins": user_id})
    return await cursor.to_list(length=200)

async def get_bot_config(bot_id: int):
    return await bots_col.find_one({"bot_id": bot_id})

async def update_bot_config(bot_id: int, update_data: dict):
    await bots_col.update_one({"bot_id": bot_id}, {"$set": update_data})

async def add_client_admin(bot_id: int, admin_id: int):
    await bots_col.update_one({"bot_id": bot_id}, {"$addToSet": {"admins": admin_id}})

async def delete_client_bot(bot_id: int):
    await bots_col.delete_one({"bot_id": bot_id})
    await messages_col.delete_many({"bot_id": bot_id})

# --- Sequence Messages Functions ---
async def add_sequence_message(bot_id: int, msg_type: str, msg_data: dict):
    count = await messages_col.count_documents({"bot_id": bot_id, "type": msg_type})
    msg_data["bot_id"] = bot_id
    msg_data["type"] = msg_type
    msg_data["position"] = count + 1
    await messages_col.insert_one(msg_data)
    return count + 1

async def get_sequence_messages(bot_id: int, msg_type: str):
    cursor = messages_col.find({"bot_id": bot_id, "type": msg_type}).sort("position", 1)
    return await cursor.to_list(length=100)

async def remove_sequence_message(bot_id: int, msg_type: str, position: int):
    res = await messages_col.delete_one({"bot_id": bot_id, "type": msg_type, "position": position})
    if res.deleted_count > 0:
        msgs = await get_sequence_messages(bot_id, msg_type)
        for idx, m in enumerate(msgs, start=1):
            await messages_col.update_one({"_id": m["_id"]}, {"$set": {"position": idx}})
        return True
    return False

async def reorder_sequence_messages(bot_id: int, msg_type: str, old_pos: int, new_pos: int):
    msgs = await get_sequence_messages(bot_id, msg_type)
    if old_pos < 1 or old_pos > len(msgs) or new_pos < 1 or new_pos > len(msgs):
        return False
    item = msgs.pop(old_pos - 1)
    msgs.insert(new_pos - 1, item)
    for idx, m in enumerate(msgs, start=1):
        await messages_col.update_one({"_id": m["_id"]}, {"$set": {"position": idx}})
    return True
