import os
from motor.motor_asyncio import AsyncIOMotorClient

MONGO_URI = os.getenv("MONGO_URI")
client = AsyncIOMotorClient(MONGO_URI)
db = client["welcome_bot_db"]

bots_col = db["bots_config"]
messages_col = db["bot_messages"]

async def get_bot_config(bot_id: int):
    config = await bots_col.find_one({"bot_id": bot_id})
    if not config:
        config = {
            "bot_id": bot_id,
            "intro_msg": "👋 Welcome to Admin Panel! Neeche diye gaye buttons se apna funnel set karein.",
            "pin_msg": False,
            "admins": []
        }
        await bots_col.insert_one(config)
    return config

async def update_bot_config(bot_id: int, update_data: dict):
    await bots_col.update_one({"bot_id": bot_id}, {"$set": update_data}, upsert=True)

async def add_sequence_message(bot_id: int, msg_type: str, msg_data: dict):
    # msg_type: 'join', 'approval', 'leave'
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
        # Baki messages ki position reorder karo
        msgs = await get_sequence_messages(bot_id, msg_type)
        for idx, m in enumerate(msgs, start=1):
            await messages_col.update_one({"_id": m["_id"]}, {"$set": {"position": idx}})
        return True
    return False
