"""
Noxen — combines the Role Connections bot and the Ticket bot into a
single Discord application, sharing one bot process, one health-check
server, and one .env configuration.
"""

import os
import re
import json
import time
import uuid
import asyncio
import datetime as dt
import logging
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv
import aiohttp
from aiohttp import web

try:
    import motor.motor_asyncio
    MOTOR_AVAILABLE = True
except ImportError:
    MOTOR_AVAILABLE = False

# The Voice (Cedar Cove) subsystem has a hard dependency on motor — unlike
# the other two subsystems, it has no JSON fallback.
from motor.motor_asyncio import AsyncIOMotorClient


load_dotenv()
os.environ["AUTH_API_URL"] = "http://127.0.0.1:18082"

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
# Accepts either DISCORD_BOT_TOKEN or DISCORD_TOKEN so existing .env files
# from either original bot keep working without edits.
DISCORD_TOKEN = os.getenv("DISCORD_BOT_TOKEN") or os.getenv("DISCORD_TOKEN") or os.getenv("TOKEN")

MONGODB_URI = os.getenv("MONGODB_URI")
# All bot modules share this database; the verification server uses its separate authdb.
MONGODB_DB_NAME = (os.getenv("MONGODB_DATABASE") or "cedar_cove").strip() or "cedar_cove"
MONGODB_DB = MONGODB_DB_NAME  # all bot modules share the Cedar Cove database

PORT = int(os.getenv("PORT", "8080"))

DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
os.makedirs(DATA_DIR, exist_ok=True)

ROLE_CONNECTIONS_JSON_PATH = os.path.join(DATA_DIR, "role_connections.json")

logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("noxen")
ROLE_SYNC_LOG_LEVEL = logging.DEBUG

START_TIME = time.time()
# ---------------------------------------------------------------------------
# Storage — Role Connections subsystem
# ---------------------------------------------------------------------------
# Uses MongoDB automatically if MONGODB_URI is set and reachable, otherwise
# falls back to a local JSON file.

class RoleConnectionStorage:
    def __init__(self, mongo_uri: Optional[str], db_name: str, json_path: str):
        self._mongo_uri = mongo_uri
        self._db_name = db_name
        self._json_path = json_path
        self._use_mongo = False
        self._client = None
        self._db = None
        self._lock = asyncio.Lock()

    async def connect(self):
        if MOTOR_AVAILABLE and self._mongo_uri:
            try:
                self._client = motor.motor_asyncio.AsyncIOMotorClient(
                    self._mongo_uri, serverSelectionTimeoutMS=5000
                )
                await self._client.admin.command("ping")
                self._db = self._client[self._db_name]
                self._use_mongo = True
                logger.info("Connected to MongoDB successfully. Using MongoDB storage.")
                return
            except Exception as exc:
                logger.warning("Could not connect to MongoDB (%s). Falling back to JSON storage.", exc)
                self._use_mongo = False
                self._client = None
                self._db = None
        else:
            logger.info("MongoDB not configured or motor not installed. Using JSON storage.")

        if not self._use_mongo:
            self._ensure_json_file()

    def _ensure_json_file(self):
        if not os.path.exists(self._json_path):
            with open(self._json_path, "w", encoding="utf-8") as f:
                json.dump({"guilds": {}}, f, indent=2)

    def _read_json(self) -> dict:
        self._ensure_json_file()
        with open(self._json_path, "r", encoding="utf-8") as f:
            try:
                return json.load(f)
            except json.JSONDecodeError:
                return {"guilds": {}}

    def _write_json(self, data: dict):
        with open(self._json_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)

    def _get_guild_block(self, data: dict, guild_id: int) -> dict:
        gid = str(guild_id)
        if gid not in data["guilds"]:
            data["guilds"][gid] = {"connections": [], "settings": {"enabled": True}}
        return data["guilds"][gid]

    async def get_connections(self, guild_id: int) -> list:
        if self._use_mongo:
            cursor = self._db.connections.find({"guild_id": guild_id})
            docs = await cursor.to_list(length=None)
            for d in docs:
                d.pop("_id", None)
            return docs
        async with self._lock:
            data = self._read_json()
            block = self._get_guild_block(data, guild_id)
            return list(block["connections"])

    async def get_connection(self, guild_id: int, connection_id: str) -> Optional[dict]:
        conns = await self.get_connections(guild_id)
        for c in conns:
            if c["id"] == connection_id:
                return c
        return None

    async def create_connection(self, guild_id: int, name: str, main_role_id: int,
                                 connection_roles: list, combine_mode: str) -> str:
        connection_id = uuid.uuid4().hex[:8]
        doc = {
            "id": connection_id,
            "guild_id": guild_id,
            "name": name,
            "enabled": True,
            "main_role_id": main_role_id,
            "connection_roles": connection_roles,
            "combine_mode": combine_mode,
        }
        if self._use_mongo:
            await self._db.connections.insert_one(dict(doc))
            logger.info("MONGO SAVE | connections | action=create | guild=%s | connection=%s", guild_id, connection_id)
        else:
            async with self._lock:
                data = self._read_json()
                block = self._get_guild_block(data, guild_id)
                block["connections"].append(doc)
                self._write_json(data)
            logger.info("FILE SAVE | role_connections.json | action=create | guild=%s | connection=%s", guild_id, connection_id)
        return connection_id

    async def update_connection(self, guild_id: int, connection_id: str, updates: dict) -> bool:
        if self._use_mongo:
            result = await self._db.connections.update_one(
                {"guild_id": guild_id, "id": connection_id}, {"$set": updates}
            )
            logger.info("MONGO SAVE | connections | action=update | guild=%s | connection=%s | matched=%s", guild_id, connection_id, bool(result.matched_count))
            return result.matched_count > 0
        async with self._lock:
            data = self._read_json()
            block = self._get_guild_block(data, guild_id)
            for c in block["connections"]:
                if c["id"] == connection_id:
                    c.update(updates)
                    self._write_json(data)
                    return True
            return False

    async def delete_connection(self, guild_id: int, connection_id: str) -> bool:
        if self._use_mongo:
            result = await self._db.connections.delete_one(
                {"guild_id": guild_id, "id": connection_id}
            )
            logger.info("MONGO DELETE | connections | guild=%s | connection=%s | deleted=%s", guild_id, connection_id, bool(result.deleted_count))
            return result.deleted_count > 0
        async with self._lock:
            data = self._read_json()
            block = self._get_guild_block(data, guild_id)
            before = len(block["connections"])
            block["connections"] = [c for c in block["connections"] if c["id"] != connection_id]
            self._write_json(data)
            return len(block["connections"]) < before

    async def get_settings(self, guild_id: int) -> dict:
        if self._use_mongo:
            doc = await self._db.settings.find_one({"guild_id": guild_id})
            if doc:
                doc.pop("_id", None)
                return doc
            return {"guild_id": guild_id, "enabled": True}
        async with self._lock:
            data = self._read_json()
            block = self._get_guild_block(data, guild_id)
            return dict(block["settings"])

    async def update_settings(self, guild_id: int, updates: dict):
        if self._use_mongo:
            await self._db.settings.update_one(
                {"guild_id": guild_id}, {"$set": updates}, upsert=True
            )
        else:
            async with self._lock:
                data = self._read_json()
                block = self._get_guild_block(data, guild_id)
                block["settings"].update(updates)
                self._write_json(data)

    async def get_guild_links(self, guild_id: int) -> list:
        if self._use_mongo:
            cursor = self._db.guild_links.find(
                {"$or": [{"guild_a_id": guild_id}, {"guild_b_id": guild_id}]}
            )
            docs = await cursor.to_list(length=None)
            for d in docs:
                d.pop("_id", None)
            return docs
        async with self._lock:
            data = self._read_json()
            links = data.get("guild_links", [])
            return [l for l in links if l["guild_a_id"] == guild_id or l["guild_b_id"] == guild_id]

    async def get_all_guild_links(self) -> list:
        if self._use_mongo:
            cursor = self._db.guild_links.find({})
            docs = await cursor.to_list(length=None)
            for d in docs:
                d.pop("_id", None)
            return docs
        async with self._lock:
            data = self._read_json()
            return list(data.get("guild_links", []))

    async def create_guild_link(self, guild_a_id: int, guild_b_id: int) -> str:
        link_id = uuid.uuid4().hex[:8]
        doc = {
            "id": link_id,
            "guild_a_id": guild_a_id,
            "guild_b_id": guild_b_id,
            "enabled": True,
        }
        if self._use_mongo:
            await self._db.guild_links.insert_one(dict(doc))
        else:
            async with self._lock:
                data = self._read_json()
                data.setdefault("guild_links", []).append(doc)
                self._write_json(data)
        return link_id

    async def delete_guild_link(self, link_id: str) -> bool:
        if self._use_mongo:
            result = await self._db.guild_links.delete_one({"id": link_id})
            return result.deleted_count > 0
        async with self._lock:
            data = self._read_json()
            links = data.get("guild_links", [])
            before = len(links)
            data["guild_links"] = [l for l in links if l["id"] != link_id]
            self._write_json(data)
            return len(data["guild_links"]) < before


role_connections_storage = RoleConnectionStorage(MONGODB_URI, MONGODB_DB_NAME, ROLE_CONNECTIONS_JSON_PATH)


# ---------------------------------------------------------------------------
# Storage — Ticket subsystem
# ---------------------------------------------------------------------------
# JSON files by default, MongoDB automatically if MONGODB_URI is set. Shares
# the same MongoDB database as the Role Connections subsystem (different
# collections), and stores its JSON files under the same data/ directory.

class JSONStore:
    def __init__(self, path: str):
        self.path = path
        self._lock = asyncio.Lock()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if not os.path.exists(path):
            with open(path, "w") as f:
                json.dump({}, f)

    def _read(self) -> dict:
        with open(self.path, "r") as f:
            return json.load(f)

    def _write(self, data: dict):
        with open(self.path, "w") as f:
            json.dump(data, f, indent=2, default=str)

    async def get_all(self) -> dict:
        async with self._lock:
            return self._read()

    async def get(self, key, default=None):
        async with self._lock:
            return self._read().get(str(key), default)

    async def set(self, key, value):
        async with self._lock:
            data = self._read()
            data[str(key)] = value
            self._write(data)

    async def delete(self, key):
        async with self._lock:
            data = self._read()
            data.pop(str(key), None)
            self._write(data)

    async def find_one(self, predicate):
        async with self._lock:
            data = self._read()
        for k, v in data.items():
            if predicate(k, v):
                return k, v
        return None, None


class MongoStore:
    def __init__(self, collection):
        self._col = collection

    @staticmethod
    def _wrap(value):
        return dict(value) if isinstance(value, dict) else {"value": value}

    @staticmethod
    def _unwrap(doc):
        if doc is None:
            return None
        doc = dict(doc)
        doc.pop("_id", None)
        if set(doc.keys()) == {"value"}:
            return doc["value"]
        return doc

    async def get_all(self) -> dict:
        result = {}
        async for doc in self._col.find({}):
            result[doc["_id"]] = self._unwrap(doc)
        return result

    async def get(self, key, default=None):
        doc = await self._col.find_one({"_id": str(key)})
        return self._unwrap(doc) if doc is not None else default

    async def set(self, key, value):
        payload = self._wrap(value)
        payload["_id"] = str(key)
        await self._col.replace_one({"_id": str(key)}, payload, upsert=True)

    async def delete(self, key):
        await self._col.delete_one({"_id": str(key)})

    async def find_one(self, predicate):
        async for doc in self._col.find({}):
            key = doc["_id"]
            value = self._unwrap(doc)
            if predicate(key, value):
                return key, value
        return None, None


_mongo_db = None


def _get_mongo_db():
    global _mongo_db
    if _mongo_db is None:
        from motor.motor_asyncio import AsyncIOMotorClient
        _mongo_db = AsyncIOMotorClient(MONGODB_URI)[MONGODB_DB]
    return _mongo_db


def get_store(name: str):
    if MONGODB_URI:
        return MongoStore(_get_mongo_db()[name])
    return JSONStore(os.path.join(DATA_DIR, f"{name}.json"))


panels_store = get_store("panels")       # message_id -> panel config
tickets_store = get_store("tickets")     # channel_id -> ticket record
counters_store = get_store("counters")   # guild_id -> last ticket number

# In-memory scratch space for panels currently being built via /setup.
active_builders: dict[int, dict] = {}


# ---------------------------------------------------------------------------
# Storage — Voice (Cedar Cove) subsystem
# ---------------------------------------------------------------------------
# Unlike the other two subsystems, this one requires MongoDB — there's no
# JSON fallback. If MONGODB_URI isn't set, the bot will still start (the
# other subsystems work fine), but joining the lobby/creator channels will
# fail until a connection string is provided.

cedar_cove_mongo = AsyncIOMotorClient(MONGODB_URI, serverSelectionTimeoutMS=5000)
cedar_cove_db = cedar_cove_mongo[MONGODB_DB_NAME]

vc_guild_configs = cedar_cove_db["guilds"]
temp_channels = cedar_cove_db["temp_channels"]


async def migrate_legacy_mega_bot_data():
    if MONGODB_DB_NAME == "mega_bot":
        return
    legacy_db = cedar_cove_mongo["mega_bot"]
    collections = (
        "connections",
        "settings",
        "guild_links",
        "panels",
        "tickets",
        "counters",
        "staff_dashboard_configs",
        "staff_dashboard_audit",
        "role_nicknames",
        "staff_management_records",
    )
    try:
        existing_collections = set(await legacy_db.list_collection_names())
    except Exception as exc:
        logger.warning("Could not inspect legacy mega_bot database: %s", exc)
        return

    for name in collections:
        if name not in existing_collections:
            continue
        source = legacy_db[name]
        destination = cedar_cove_db[name]
        copied = 0
        try:
            async for document in source.find({}):
                if "_id" not in document:
                    continue
                exists = await destination.find_one({"_id": document["_id"]}, {"_id": 1})
                if exists is None:
                    await destination.insert_one(document)
                    copied += 1
            if copied:
                logger.info("Migrated %d documents from mega_bot.%s into %s.%s", copied, name, MONGODB_DB_NAME, name)
        except Exception as exc:
            logger.warning("Legacy migration for collection %s stopped safely: %s", name, exc)


async def check_cedar_cove_mongodb():
    try:
        await cedar_cove_mongo.server_info()
        logger.info("Cedar Cove: MongoDB connected using database %s.", MONGODB_DB_NAME)
        await migrate_legacy_mega_bot_data()
    except Exception as exc:
        logger.warning(
            "Cedar Cove: MongoDB connection failed (%s). Voice channel "
            "features (Join to Create / Lobby) will not work until "
            "MONGODB_URI is set correctly.", exc,
        )

# ---------------------------------------------------------------------------
# Health check server (single combined endpoint, e.g. for UptimeRobot)
# ---------------------------------------------------------------------------

async def health_handler(request: web.Request) -> web.Response:
    connected = bot.is_ready() and not bot.is_closed()
    payload = {
        "status": "ok" if connected else "degraded",
        "discord_connected": connected,
        "latency_ms": round(bot.latency * 1000) if connected else None,
        "guild_count": len(bot.guilds) if connected else 0,
        "uptime_seconds": round(time.time() - START_TIME, 1),
        "role_connections_storage": "mongodb" if role_connections_storage._use_mongo else "json",
        "ticket_storage": "mongodb" if MONGODB_URI else "json",
        "voice_storage": "mongodb" if MONGODB_URI else "not configured",
    }
    return web.json_response(payload, status=200 if connected else 503)


async def root_handler(request: web.Request) -> web.Response:
    return web.Response(text="Noxen is running.")


async def _verification_proxy(request: web.Request) -> web.StreamResponse:
    """Forward website authentication requests to the private verification API."""
    target = f"http://127.0.0.1:18082{request.rel_url}"
    headers = {
        key: value for key, value in request.headers.items()
        if key.lower() not in {
            "host", "connection", "keep-alive", "proxy-authenticate",
            "proxy-authorization", "te", "trailer", "transfer-encoding",
            "upgrade", "content-length",
        }
    }
    if request.remote:
        prior = request.headers.get("X-Forwarded-For")
        headers["X-Forwarded-For"] = f"{prior}, {request.remote}" if prior else request.remote
    headers["X-Forwarded-Proto"] = request.headers.get("X-Forwarded-Proto", "https")
    body = await request.read() if request.can_read_body else None
    try:
        async with request.app["verification_http"].request(
            request.method, target, headers=headers, data=body, allow_redirects=False
        ) as upstream:
            payload = await upstream.read()
            response_headers = {
                key: value for key, value in upstream.headers.items()
                if key.lower() not in {
                    "connection", "keep-alive", "proxy-authenticate",
                    "proxy-authorization", "te", "trailer",
                    "transfer-encoding", "upgrade", "content-length",
                }
            }
            return web.Response(
                body=payload, status=upstream.status, headers=response_headers
            )
    except Exception:
        logger.exception("Verification API proxy failed for %s", request.path)
        return web.json_response(
            {"error": "Verification service is temporarily unavailable."}, status=502
        )


async def _start_verification_api():
    os.environ.setdefault("CLIENT_IP_HEADER", "x-forwarded-for")
    import uvicorn
    import verification_server

    config = uvicorn.Config(
        verification_server.app,
        host="127.0.0.1",
        port=18082,
        log_level="info",
        proxy_headers=False,
        access_log=False,
    )
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve(), name="noxen-verification-api")
    for _ in range(300):
        if server.started:
            logger.info("Verification API listening privately on 127.0.0.1:18082")
            return server, task
        if task.done():
            await task
            raise RuntimeError("Verification API stopped before startup completed.")
        await asyncio.sleep(0.05)
    server.should_exit = True
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    raise RuntimeError("Verification API did not become ready.")


async def start_health_server() -> web.AppRunner:
    app = web.Application(client_max_size=30 * 1024 * 1024)
    async def _open_verification_http(application):
        application["verification_http"] = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=30)
        )
    async def _close_verification_http(application):
        session = application.get("verification_http")
        if session and not session.closed:
            await session.close()
    app.on_startup.append(_open_verification_http)
    app.on_cleanup.append(_close_verification_http)
    app.router.add_route("*", "/api/auth/{tail:.*}", _verification_proxy)
    app.router.add_route("*", "/api/internal/staff/{tail:.*}", _verification_proxy)
    app.router.add_get("/", root_handler)
    app.router.add_get("/health", health_handler)
    register_staff_routes(app)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    logger.info("Health check server listening on port %d (/, /health)", PORT)
    return runner
# ---------------------------------------------------------------------------
# Intents (union of what both original bots needed)
# ---------------------------------------------------------------------------

intents = discord.Intents.default()
intents.members = True
intents.guilds = True
intents.message_content = True
intents.voice_states = True  # required by the Voice (Cedar Cove) subsystem
# ---------------------------------------------------------------------------
# Permission helpers — Role Connections subsystem
# ---------------------------------------------------------------------------

def is_admin(interaction: discord.Interaction) -> bool:
    return isinstance(interaction.user, discord.Member) and interaction.user.guild_permissions.administrator


async def require_admin(interaction: discord.Interaction) -> bool:
    if not is_admin(interaction):
        message = "🚫 You need the **Administrator** permission to use this."
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)
        return False
    return True


# ---------------------------------------------------------------------------
# Permission & naming helpers — Ticket subsystem
# ---------------------------------------------------------------------------

def _slugify(text: str) -> str:
    """Turn a ticket type label into a valid, tidy Discord channel name segment."""
    text = text.lower().strip()
    text = re.sub(r"[^a-z0-9\s-]", "", text)
    text = re.sub(r"[\s_-]+", "-", text).strip("-")
    return text[:80] or "ticket"


def ticket_setup_admin_check():
    async def predicate(interaction: discord.Interaction) -> bool:
        if interaction.user.guild_permissions.administrator:
            return True
        await interaction.response.send_message(
            "You need Administrator permission to do this.", ephemeral=True
        )
        return False
    return app_commands.check(predicate)


def _is_support(member: discord.Member, role_id) -> bool:
    if member.guild_permissions.administrator:
        return True
    role_ids = role_id if isinstance(role_id, (list, tuple, set)) else [role_id]
    valid_ids = {int(value) for value in role_ids if str(value or "").isdigit()}
    return any(role.id in valid_ids for role in member.roles)


# ---------------------------------------------------------------------------
# Ticket creation / lifecycle helpers
# ---------------------------------------------------------------------------



# ---------------------------------------------------------------------------
# Domain logic, embeds, and interactive views — Role Connections subsystem
# ---------------------------------------------------------------------------

CONDITION_OPTIONS = [
    discord.SelectOption(label="Member HAS this role", value="has", emoji="✅"),
    discord.SelectOption(label="Member does NOT have this role", value="not_has", emoji="🚫"),
]

COMBINE_MODE_OPTIONS = [
    discord.SelectOption(label="ALL of these must be true (AND)", value="and", emoji="🔗"),
    discord.SelectOption(label="ANY ONE of these can be true (OR)", value="or", emoji="🔀"),
]


def condition_label(value: str) -> str:
    return "Has this role" if value == "has" else "Doesn't have this role"


def combine_mode_label(value: str) -> str:
    return "ALL must be true (AND)" if value == "and" else "ANY can be true (OR)"


def connection_roles_qualify(connection: dict, role_ids: set) -> bool:
    conditions = connection.get("connection_roles", [])
    if not conditions:
        return False
    results = []
    for c in conditions:
        in_set = c["role_id"] in role_ids
        results.append(in_set if c.get("condition", "has") == "has" else not in_set)
    if connection.get("combine_mode", "and") == "and":
        return all(results)
    return any(results)


def compute_role_target_states(connections: list, role_ids: set) -> dict:
    targets = {}
    for conn in connections:
        if not conn.get("enabled", True):
            continue
        qualifies = connection_roles_qualify(conn, role_ids)
        rid = conn["main_role_id"]
        targets[rid] = targets.get(rid, False) or qualifies
    return targets


def build_dashboard_embed(guild: discord.Guild) -> discord.Embed:
    embed = discord.Embed(
        title="🔗 Role Connections",
        description=(
            "Automatically grant or remove a role based on other roles a member has.\n\n"
            "**Connection Role(s)** are the roles a member already has that get checked. "
            "**Main Role** is the single role that gets automatically added or removed "
            "based on those.\n\n"
            "Use the buttons below to manage this server's role connections."
        ),
        color=discord.Color.blurple(),
    )
    embed.set_footer(text=f"{guild.name} • Role Connections")
    return embed


def build_connection_roles_text(guild: discord.Guild, connection: dict) -> str:
    conditions = connection.get("connection_roles", [])
    lines = []
    for c in conditions:
        role = guild.get_role(c["role_id"])
        role_text = role.mention if role else "*(deleted role)*"
        lines.append(f"{role_text} — {condition_label(c.get('condition', 'has'))}")
    if not lines:
        return "*None set*"
    text = "\n".join(lines)
    if len(conditions) > 1:
        text += f"\n**Combine:** {combine_mode_label(connection.get('combine_mode', 'and'))}"
    return text


def build_connections_list_embed(guild: discord.Guild, connections: list) -> discord.Embed:
    embed = discord.Embed(
        title="📋 Configured Role Connections",
        color=discord.Color.blurple(),
    )
    if not connections:
        embed.description = "No role connections have been configured yet."
        return embed

    for conn in connections:
        main_role = guild.get_role(conn["main_role_id"])
        main_role_text = main_role.mention if main_role else "*(deleted role)*"
        status = "🟢 Enabled" if conn.get("enabled", True) else "🔴 Disabled"
        connection_roles_text = build_connection_roles_text(guild, conn)

        embed.add_field(
            name=f"{conn['name']}  (`{conn['id']}`)",
            value=(
                f"**Status:** {status}\n"
                f"**Connection Role(s):**\n{connection_roles_text}\n"
                f"**Main Role (granted/removed):** {main_role_text}"
            ),
            inline=False,
        )
    return embed


def build_settings_embed(guild: discord.Guild, settings: dict) -> discord.Embed:
    status = "🟢 Enabled" if settings.get("enabled", True) else "🔴 Disabled"
    embed = discord.Embed(
        title="⚙️ Role Connections Settings",
        description=(
            f"**System Status:** {status}\n\n"
            "When disabled, no automatic role syncing will occur anywhere in this "
            "server, even if individual connections are enabled."
        ),
        color=discord.Color.blurple(),
    )
    return embed


def build_edit_embed(guild: discord.Guild, connection: dict) -> discord.Embed:
    main_role = guild.get_role(connection["main_role_id"])
    status = "🟢 Enabled" if connection.get("enabled", True) else "🔴 Disabled"
    connection_roles_text = build_connection_roles_text(guild, connection)

    embed = discord.Embed(
        title=f"✏️ Editing: {connection['name']}",
        color=discord.Color.blurple(),
    )
    embed.add_field(name="Status", value=status, inline=False)
    embed.add_field(name="Connection Role(s)", value=connection_roles_text, inline=False)
    embed.add_field(
        name="Main Role (granted/removed)",
        value=main_role.mention if main_role else "*(deleted)*",
        inline=False,
    )
    embed.set_footer(text=f"Connection ID: {connection['id']}")
    return embed


def build_manage_connection_roles_embed(guild: discord.Guild, connection: dict) -> discord.Embed:
    connection_roles_text = build_connection_roles_text(guild, connection)
    embed = discord.Embed(
        title=f"🔗 Connection Roles — {connection['name']}",
        description=connection_roles_text,
        color=discord.Color.blurple(),
    )
    return embed


class ConnectionNameModal(discord.ui.Modal):
    def __init__(self):
        super().__init__(title="Create Role Connection")
        self.name_input = discord.ui.TextInput(
            label="Connection Name",
            placeholder="e.g. Staff via Admin",
            max_length=100,
            required=True,
        )
        self.add_item(self.name_input)

    async def on_submit(self, interaction: discord.Interaction):
        name = self.name_input.value.strip()
        view = ConnectionRoleBuilderView(name)
        await interaction.response.send_message(embed=view.build_embed(), view=view, ephemeral=True)


class RenameConnectionModal(discord.ui.Modal):
    def __init__(self, connection_id: str, current_name: str):
        super().__init__(title="Rename Connection")
        self.connection_id = connection_id
        self.name_input = discord.ui.TextInput(
            label="New Connection Name",
            default=current_name,
            max_length=100,
            required=True,
        )
        self.add_item(self.name_input)

    async def on_submit(self, interaction: discord.Interaction):
        new_name = self.name_input.value.strip()
        await role_connections_storage.update_connection(interaction.guild_id, self.connection_id, {"name": new_name})
        embed = discord.Embed(
            description=f"✅ Connection renamed to **{new_name}**.",
            color=discord.Color.green(),
        )
        await interaction.response.edit_message(embed=embed, view=None)


class ConnectionRoleBuilderView(discord.ui.View):
    def __init__(self, name: str):
        super().__init__(timeout=600)
        self.name = name
        self.roles: list = []
        self.staged_role: Optional[discord.Role] = None
        self.staged_condition: Optional[str] = None
        self.combine_mode = "and"

    def build_embed(self) -> discord.Embed:
        lines = [f"{r['role'].mention} — {condition_label(r['condition'])}" for r in self.roles]
        added_text = "\n".join(lines) if lines else "*None added yet*"

        staged_role_text = self.staged_role.mention if self.staged_role else "*(not selected)*"
        staged_cond_text = condition_label(self.staged_condition) if self.staged_condition else "*(not selected)*"

        embed = discord.Embed(
            title="Step 2 of 3 — Connection Role(s)",
            description=(
                "These are the role(s) a member must already have (or not have) to trigger this connection.\n\n"
                f"**Currently staged:** {staged_role_text} — {staged_cond_text}\n\n"
                "Pick a role **and** a condition below, then click **Add Role**. Repeat for each "
                "connection role. If you add more than one, choose AND/OR to decide how they combine.\n\n"
                f"**Added so far:**\n{added_text}\n\n"
                f"**Combine mode (only matters with 2+ roles):** {combine_mode_label(self.combine_mode)}"
            ),
            color=discord.Color.blurple(),
        )
        return embed

    @discord.ui.select(cls=discord.ui.RoleSelect, placeholder="Pick a connection role...",
                        min_values=1, max_values=1, row=0)
    async def pick_role(self, interaction: discord.Interaction, select: discord.ui.RoleSelect):
        if not await require_admin(interaction):
            return
        self.staged_role = select.values[0]
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    @discord.ui.select(placeholder="Condition...", min_values=1, max_values=1, row=1, options=CONDITION_OPTIONS)
    async def pick_condition(self, interaction: discord.Interaction, select: discord.ui.Select):
        if not await require_admin(interaction):
            return
        self.staged_condition = select.values[0]
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    @discord.ui.button(label="Add Role", style=discord.ButtonStyle.primary, emoji="➕", row=2)
    async def add_role(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await require_admin(interaction):
            return
        missing = []
        if not self.staged_role:
            missing.append("a **role**")
        if not self.staged_condition:
            missing.append("a **condition**")
        if missing:
            await interaction.response.send_message(
                f"⚠️ Please select {' and '.join(missing)} before clicking Add Role.", ephemeral=True
            )
            return

        for r in self.roles:
            if r["role"].id == self.staged_role.id:
                r["condition"] = self.staged_condition
                break
        else:
            self.roles.append({"role": self.staged_role, "condition": self.staged_condition})

        self.staged_role = None
        self.staged_condition = None
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    @discord.ui.select(placeholder="Combine mode (AND/OR)...", min_values=1, max_values=1,
                        row=3, options=COMBINE_MODE_OPTIONS)
    async def pick_combine_mode(self, interaction: discord.Interaction, select: discord.ui.Select):
        if not await require_admin(interaction):
            return
        self.combine_mode = select.values[0]
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    @discord.ui.button(label="Next: Main Role", style=discord.ButtonStyle.success, row=4)
    async def next_step(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await require_admin(interaction):
            return
        if not self.roles:
            await interaction.response.send_message(
                "⚠️ Add at least one connection role before continuing.", ephemeral=True
            )
            return
        view = MainRoleSelectView(self.name, self.roles, self.combine_mode)
        await interaction.response.edit_message(embed=view.build_embed(), view=view)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.danger, emoji="✖️", row=4)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        embed = discord.Embed(description="❌ Connection creation cancelled.", color=discord.Color.red())
        await interaction.response.edit_message(embed=embed, view=None)

    async def on_timeout(self):
        for item in self.children:
            item.disabled = True


class MainRoleSelectView(discord.ui.View):
    def __init__(self, name: str, connection_roles: list, combine_mode: str):
        super().__init__(timeout=300)
        self.name = name
        self.connection_roles = connection_roles
        self.combine_mode = combine_mode
        self.main_role: Optional[discord.Role] = None

    def build_embed(self) -> discord.Embed:
        lines = [f"{r['role'].mention} — {condition_label(r['condition'])}" for r in self.connection_roles]
        roles_text = "\n".join(lines)
        combine_text = f"\n**Combine:** {combine_mode_label(self.combine_mode)}" if len(self.connection_roles) > 1 else ""
        main_text = self.main_role.mention if self.main_role else "*(not selected)*"

        embed = discord.Embed(
            title="Step 3 of 3 — Main Role",
            description=(
                f"**Connection Role(s):**\n{roles_text}{combine_text}\n\n"
                f"**Main Role to grant/remove:** {main_text}\n\n"
                "Pick the single role that should be automatically added when the condition "
                "above is met, and removed when it's no longer met."
            ),
            color=discord.Color.blurple(),
        )
        return embed

    @discord.ui.select(cls=discord.ui.RoleSelect, placeholder="Select the main role...",
                        min_values=1, max_values=1, row=0)
    async def pick_main_role(self, interaction: discord.Interaction, select: discord.ui.RoleSelect):
        if not await require_admin(interaction):
            return
        chosen = select.values[0]
        if any(r["role"].id == chosen.id for r in self.connection_roles):
            await interaction.response.send_message(
                "⚠️ The main role can't be the same as one of the connection roles.", ephemeral=True
            )
            return
        self.main_role = chosen
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    @discord.ui.button(label="Save Connection", style=discord.ButtonStyle.success, emoji="💾", row=1)
    async def save(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await require_admin(interaction):
            return
        if not self.main_role:
            await interaction.response.send_message("⚠️ Please select a main role first.", ephemeral=True)
            return

        connection_roles = [{"role_id": r["role"].id, "condition": r["condition"]} for r in self.connection_roles]
        connection_id = await role_connections_storage.create_connection(
            guild_id=interaction.guild_id,
            name=self.name,
            main_role_id=self.main_role.id,
            connection_roles=connection_roles,
            combine_mode=self.combine_mode,
        )
        embed = discord.Embed(
            description=f"✅ Connection **{self.name}** (`{connection_id}`) has been created!",
            color=discord.Color.green(),
        )
        await interaction.response.edit_message(embed=embed, view=None)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.danger, emoji="✖️", row=1)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        embed = discord.Embed(description="❌ Connection creation cancelled.", color=discord.Color.red())
        await interaction.response.edit_message(embed=embed, view=None)

    async def on_timeout(self):
        for item in self.children:
            item.disabled = True


class ConnectionPickerSelect(discord.ui.Select):
    def __init__(self, connections: list, mode: str):
        self.picker_mode = mode
        options = [
            discord.SelectOption(
                label=c["name"][:100],
                description=f"ID: {c['id']} • {'Enabled' if c.get('enabled', True) else 'Disabled'}",
                value=c["id"],
            )
            for c in connections
        ]
        placeholder = "Choose a connection to edit..." if mode == "edit" else "Choose a connection to delete..."
        super().__init__(placeholder=placeholder, min_values=1, max_values=1, options=options)

    async def callback(self, interaction: discord.Interaction):
        if not await require_admin(interaction):
            return
        connection_id = self.values[0]
        connection = await role_connections_storage.get_connection(interaction.guild_id, connection_id)
        if not connection:
            await interaction.response.edit_message(
                content="⚠️ That connection no longer exists.", embed=None, view=None
            )
            return

        if self.picker_mode == "edit":
            embed = build_edit_embed(interaction.guild, connection)
            view = EditConnectionView(connection_id)
            await interaction.response.edit_message(embed=embed, view=view)
        else:
            embed = discord.Embed(
                title="⚠️ Confirm Deletion",
                description=(
                    f"Are you sure you want to delete the connection **{connection['name']}**?\n"
                    "This action cannot be undone."
                ),
                color=discord.Color.red(),
            )
            view = ConfirmDeleteView(connection_id, connection["name"])
            await interaction.response.edit_message(embed=embed, view=view)


class ConnectionPickerView(discord.ui.View):
    def __init__(self, connections: list, mode: str):
        super().__init__(timeout=180)
        self.add_item(ConnectionPickerSelect(connections, mode))

    async def on_timeout(self):
        for item in self.children:
            item.disabled = True


class ConfirmDeleteView(discord.ui.View):
    def __init__(self, connection_id: str, name: str):
        super().__init__(timeout=180)
        self.connection_id = connection_id
        self.name = name

    @discord.ui.button(label="Delete", style=discord.ButtonStyle.danger, emoji="🗑️")
    async def confirm_delete(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await require_admin(interaction):
            return
        deleted = await role_connections_storage.delete_connection(interaction.guild_id, self.connection_id)
        if deleted:
            embed = discord.Embed(
                description=f"🗑️ Connection **{self.name}** has been deleted.",
                color=discord.Color.green(),
            )
        else:
            embed = discord.Embed(
                description="⚠️ That connection could not be found (it may have already been deleted).",
                color=discord.Color.orange(),
            )
        await interaction.response.edit_message(embed=embed, view=None)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary, emoji="✖️")
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        embed = discord.Embed(description="❌ Deletion cancelled.", color=discord.Color.blurple())
        await interaction.response.edit_message(embed=embed, view=None)

    async def on_timeout(self):
        for item in self.children:
            item.disabled = True


class ChangeMainRoleView(discord.ui.View):
    def __init__(self, connection_id: str):
        super().__init__(timeout=300)
        self.connection_id = connection_id

    @discord.ui.select(cls=discord.ui.RoleSelect, placeholder="Select the new main role...",
                        min_values=1, max_values=1)
    async def select_role(self, interaction: discord.Interaction, select: discord.ui.RoleSelect):
        if not await require_admin(interaction):
            return
        new_role = select.values[0]
        connection = await role_connections_storage.get_connection(interaction.guild_id, self.connection_id)
        if connection and any(c["role_id"] == new_role.id for c in connection.get("connection_roles", [])):
            await interaction.response.send_message(
                "⚠️ The main role can't be the same as one of the connection roles.", ephemeral=True
            )
            return
        await role_connections_storage.update_connection(interaction.guild_id, self.connection_id, {"main_role_id": new_role.id})
        connection = await role_connections_storage.get_connection(interaction.guild_id, self.connection_id)
        embed = build_edit_embed(interaction.guild, connection)
        embed.description = f"✅ Main role updated to {new_role.mention}."
        await interaction.response.edit_message(embed=embed, view=EditConnectionView(self.connection_id))

    async def on_timeout(self):
        for item in self.children:
            item.disabled = True


class ManageConnectionRolesView(discord.ui.View):
    def __init__(self, connection_id: str):
        super().__init__(timeout=300)
        self.connection_id = connection_id

    @discord.ui.button(label="Add Role", style=discord.ButtonStyle.success, emoji="➕", row=0)
    async def add_role(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await require_admin(interaction):
            return
        view = AddConnectionRoleView(self.connection_id)
        await interaction.response.edit_message(embed=view.build_embed(), view=view)

    @discord.ui.button(label="Remove Role", style=discord.ButtonStyle.danger, emoji="➖", row=0)
    async def remove_role(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await require_admin(interaction):
            return
        connection = await role_connections_storage.get_connection(interaction.guild_id, self.connection_id)
        if not connection or not connection.get("connection_roles"):
            await interaction.response.send_message("ℹ️ There are no connection roles to remove.", ephemeral=True)
            return
        embed = discord.Embed(
            title="Remove Connection Role(s)",
            description="Select the role(s) to remove from this connection.",
            color=discord.Color.blurple(),
        )
        view = RemoveConnectionRoleView(self.connection_id, interaction.guild, connection["connection_roles"])
        await interaction.response.edit_message(embed=embed, view=view)

    @discord.ui.button(label="Toggle AND/OR", style=discord.ButtonStyle.primary, emoji="🔁", row=0)
    async def toggle_combine_mode(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await require_admin(interaction):
            return
        connection = await role_connections_storage.get_connection(interaction.guild_id, self.connection_id)
        if not connection:
            await interaction.response.send_message("⚠️ Connection not found.", ephemeral=True)
            return
        new_mode = "or" if connection.get("combine_mode", "and") == "and" else "and"
        await role_connections_storage.update_connection(interaction.guild_id, self.connection_id, {"combine_mode": new_mode})
        connection["combine_mode"] = new_mode
        embed = build_manage_connection_roles_embed(interaction.guild, connection)
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="Back", style=discord.ButtonStyle.gray, emoji="⬅️", row=1)
    async def back(self, interaction: discord.Interaction, button: discord.ui.Button):
        connection = await role_connections_storage.get_connection(interaction.guild_id, self.connection_id)
        embed = build_edit_embed(interaction.guild, connection)
        await interaction.response.edit_message(embed=embed, view=EditConnectionView(self.connection_id))

    async def on_timeout(self):
        for item in self.children:
            item.disabled = True


class AddConnectionRoleView(discord.ui.View):
    def __init__(self, connection_id: str):
        super().__init__(timeout=300)
        self.connection_id = connection_id
        self.role: Optional[discord.Role] = None
        self.condition: Optional[str] = None

    def build_embed(self) -> discord.Embed:
        role_text = self.role.mention if self.role else "*(not selected)*"
        cond_text = condition_label(self.condition) if self.condition else "*(not selected)*"
        embed = discord.Embed(
            title="Add Connection Role",
            description=(
                f"**Role:** {role_text}\n"
                f"**Condition:** {cond_text}\n\n"
                "Pick a role **and** a condition, then click Confirm."
            ),
            color=discord.Color.blurple(),
        )
        return embed

    @discord.ui.select(cls=discord.ui.RoleSelect, placeholder="Pick a role...",
                        min_values=1, max_values=1, row=0)
    async def pick_role(self, interaction: discord.Interaction, select: discord.ui.RoleSelect):
        if not await require_admin(interaction):
            return
        self.role = select.values[0]
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    @discord.ui.select(placeholder="Condition...", min_values=1, max_values=1, row=1, options=CONDITION_OPTIONS)
    async def pick_condition(self, interaction: discord.Interaction, select: discord.ui.Select):
        if not await require_admin(interaction):
            return
        self.condition = select.values[0]
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    @discord.ui.button(label="Confirm Add", style=discord.ButtonStyle.success, row=2)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await require_admin(interaction):
            return
        missing = []
        if not self.role:
            missing.append("a **role**")
        if not self.condition:
            missing.append("a **condition**")
        if missing:
            await interaction.response.send_message(
                f"⚠️ Please select {' and '.join(missing)} before confirming.", ephemeral=True
            )
            return
        connection = await role_connections_storage.get_connection(interaction.guild_id, self.connection_id)
        if not connection:
            await interaction.response.send_message("⚠️ Connection not found.", ephemeral=True)
            return
        if self.role.id == connection["main_role_id"]:
            await interaction.response.send_message(
                "⚠️ This role can't be the same as the main role.", ephemeral=True
            )
            return

        connection_roles = connection.get("connection_roles", [])
        for entry in connection_roles:
            if entry["role_id"] == self.role.id:
                entry["condition"] = self.condition
                break
        else:
            connection_roles.append({"role_id": self.role.id, "condition": self.condition})

        await role_connections_storage.update_connection(interaction.guild_id, self.connection_id,
                                         {"connection_roles": connection_roles})
        connection["connection_roles"] = connection_roles
        embed = build_manage_connection_roles_embed(interaction.guild, connection)
        await interaction.response.edit_message(embed=embed, view=ManageConnectionRolesView(self.connection_id))

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.gray, row=2)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        connection = await role_connections_storage.get_connection(interaction.guild_id, self.connection_id)
        embed = build_manage_connection_roles_embed(interaction.guild, connection)
        await interaction.response.edit_message(embed=embed, view=ManageConnectionRolesView(self.connection_id))

    async def on_timeout(self):
        for item in self.children:
            item.disabled = True


class RemoveConnectionRoleSelect(discord.ui.Select):
    def __init__(self, connection_id: str, options: list):
        self.connection_id = connection_id
        super().__init__(placeholder="Select role(s) to remove...", min_values=1,
                          max_values=len(options), options=options)

    async def callback(self, interaction: discord.Interaction):
        if not await require_admin(interaction):
            return
        connection = await role_connections_storage.get_connection(interaction.guild_id, self.connection_id)
        if not connection:
            await interaction.response.edit_message(content="⚠️ Connection not found.", embed=None, view=None)
            return
        remove_ids = {int(v) for v in self.values}
        connection["connection_roles"] = [
            e for e in connection.get("connection_roles", []) if e["role_id"] not in remove_ids
        ]
        await role_connections_storage.update_connection(interaction.guild_id, self.connection_id,
                                         {"connection_roles": connection["connection_roles"]})
        embed = build_manage_connection_roles_embed(interaction.guild, connection)
        await interaction.response.edit_message(embed=embed, view=ManageConnectionRolesView(self.connection_id))


class RemoveConnectionRoleView(discord.ui.View):
    def __init__(self, connection_id: str, guild: discord.Guild, pairs: list):
        super().__init__(timeout=180)
        self.connection_id = connection_id
        options = []
        for p in pairs:
            role = guild.get_role(p["role_id"])
            role_name = role.name if role else f"Unknown Role ({p['role_id']})"
            cond = "Has" if p.get("condition", "has") == "has" else "Doesn't have"
            options.append(discord.SelectOption(label=f"{role_name} — {cond}"[:100], value=str(p["role_id"])))
        self.add_item(RemoveConnectionRoleSelect(connection_id, options))

    @discord.ui.button(label="Back", style=discord.ButtonStyle.gray, emoji="⬅️", row=1)
    async def back(self, interaction: discord.Interaction, button: discord.ui.Button):
        connection = await role_connections_storage.get_connection(interaction.guild_id, self.connection_id)
        embed = build_manage_connection_roles_embed(interaction.guild, connection)
        await interaction.response.edit_message(embed=embed, view=ManageConnectionRolesView(self.connection_id))

    async def on_timeout(self):
        for item in self.children:
            item.disabled = True


class EditConnectionView(discord.ui.View):
    def __init__(self, connection_id: str):
        super().__init__(timeout=300)
        self.connection_id = connection_id

    @discord.ui.button(label="Rename", style=discord.ButtonStyle.secondary, emoji="✏️", row=0)
    async def rename(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await require_admin(interaction):
            return
        connection = await role_connections_storage.get_connection(interaction.guild_id, self.connection_id)
        if not connection:
            await interaction.response.send_message("⚠️ Connection not found.", ephemeral=True)
            return
        await interaction.response.send_modal(RenameConnectionModal(self.connection_id, connection["name"]))

    @discord.ui.button(label="Connection Roles", style=discord.ButtonStyle.secondary, emoji="🔗", row=0)
    async def manage_connection_roles(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await require_admin(interaction):
            return
        connection = await role_connections_storage.get_connection(interaction.guild_id, self.connection_id)
        if not connection:
            await interaction.response.send_message("⚠️ Connection not found.", ephemeral=True)
            return
        embed = build_manage_connection_roles_embed(interaction.guild, connection)
        view = ManageConnectionRolesView(self.connection_id)
        await interaction.response.edit_message(embed=embed, view=view)

    @discord.ui.button(label="Change Main Role", style=discord.ButtonStyle.secondary, emoji="🎯", row=0)
    async def change_main_role(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await require_admin(interaction):
            return
        embed = discord.Embed(
            title="Select a new Main Role",
            description="Choose the single role that should be granted/removed by this connection.",
            color=discord.Color.blurple(),
        )
        view = ChangeMainRoleView(self.connection_id)
        await interaction.response.edit_message(embed=embed, view=view)

    @discord.ui.button(label="Toggle Enabled", style=discord.ButtonStyle.primary, emoji="🔁", row=1)
    async def toggle_enabled(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await require_admin(interaction):
            return
        connection = await role_connections_storage.get_connection(interaction.guild_id, self.connection_id)
        if not connection:
            await interaction.response.send_message("⚠️ Connection not found.", ephemeral=True)
            return
        new_state = not connection.get("enabled", True)
        await role_connections_storage.update_connection(interaction.guild_id, self.connection_id, {"enabled": new_state})
        connection["enabled"] = new_state
        embed = build_edit_embed(interaction.guild, connection)
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="Back", style=discord.ButtonStyle.gray, emoji="⬅️", row=1)
    async def back(self, interaction: discord.Interaction, button: discord.ui.Button):
        embed = build_dashboard_embed(interaction.guild)
        await interaction.response.edit_message(embed=embed, view=DashboardView())

    async def on_timeout(self):
        for item in self.children:
            item.disabled = True


class SettingsView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=180)

    @discord.ui.button(label="Toggle System", style=discord.ButtonStyle.primary, emoji="🔁")
    async def toggle_system(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await require_admin(interaction):
            return
        settings = await role_connections_storage.get_settings(interaction.guild_id)
        new_state = not settings.get("enabled", True)
        await role_connections_storage.update_settings(interaction.guild_id, {"enabled": new_state})
        settings["enabled"] = new_state
        embed = build_settings_embed(interaction.guild, settings)
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="Back", style=discord.ButtonStyle.gray, emoji="⬅️")
    async def back(self, interaction: discord.Interaction, button: discord.ui.Button):
        embed = build_dashboard_embed(interaction.guild)
        await interaction.response.edit_message(embed=embed, view=DashboardView())

    async def on_timeout(self):
        for item in self.children:
            item.disabled = True


def build_cross_server_list_embed(bot_user_guild_pairs: list) -> discord.Embed:
    embed = discord.Embed(
        title="🌐 Cross-Server Role Sync",
        color=discord.Color.blurple(),
    )
    if not bot_user_guild_pairs:
        embed.description = "No cross-server connections have been set up yet."
        return embed
    lines = []
    for link, other_guild_name in bot_user_guild_pairs:
        status = "🟢 Enabled" if link.get("enabled", True) else "🔴 Disabled"
        lines.append(f"**{other_guild_name}** — {status}  (`{link['id']}`)")
    embed.description = "\n".join(lines)
    embed.set_footer(text="Roles with matching names sync automatically between linked servers.")
    return embed


class CrossServerGuildSelect(discord.ui.Select):
    def __init__(self, guilds: list):
        options = [
            discord.SelectOption(label=g.name[:100], value=str(g.id))
            for g in guilds
        ]
        super().__init__(placeholder="Choose a server to connect to...", min_values=1, max_values=1, options=options)

    async def callback(self, interaction: discord.Interaction):
        if not await require_admin(interaction):
            return
        target_guild_id = int(self.values[0])
        target_guild = bot.get_guild(target_guild_id)
        if not target_guild:
            await interaction.response.edit_message(content="⚠️ That server is no longer available.", embed=None, view=None)
            return
        embed = discord.Embed(
            title="Confirm Cross-Server Connection",
            description=(
                f"Connect **{interaction.guild.name}** ↔ **{target_guild.name}**?\n\n"
                "Once connected, any role with a matching name in both servers will be "
                "automatically given or removed together — if a member gains or loses "
                "a role in one server, the same-named role syncs in the other."
            ),
            color=discord.Color.gold(),
        )
        view = ConfirmCrossServerView(target_guild_id, target_guild.name)
        await interaction.response.edit_message(embed=embed, view=view)


class CrossServerSelectView(discord.ui.View):
    def __init__(self, guilds: list):
        super().__init__(timeout=180)
        self.add_item(CrossServerGuildSelect(guilds))

    async def on_timeout(self):
        for item in self.children:
            item.disabled = True


class ConfirmCrossServerView(discord.ui.View):
    def __init__(self, target_guild_id: int, target_guild_name: str):
        super().__init__(timeout=180)
        self.target_guild_id = target_guild_id
        self.target_guild_name = target_guild_name

    @discord.ui.button(label="Connect", style=discord.ButtonStyle.success, emoji="🌐")
    async def connect(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await require_admin(interaction):
            return
        existing_links = await role_connections_storage.get_guild_links(interaction.guild_id)
        for link in existing_links:
            other_id = link["guild_b_id"] if link["guild_a_id"] == interaction.guild_id else link["guild_a_id"]
            if other_id == self.target_guild_id:
                embed = discord.Embed(
                    description=f"ℹ️ This server is already connected to **{self.target_guild_name}**.",
                    color=discord.Color.orange(),
                )
                await interaction.response.edit_message(embed=embed, view=None)
                return

        await role_connections_storage.create_guild_link(interaction.guild_id, self.target_guild_id)
        embed = discord.Embed(
            description=(
                f"✅ Connected to **{self.target_guild_name}**! Matching role names will "
                "now sync automatically between both servers."
            ),
            color=discord.Color.green(),
        )
        await interaction.response.edit_message(embed=embed, view=None)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.danger, emoji="✖️")
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        embed = discord.Embed(description="❌ Cross-server connection cancelled.", color=discord.Color.red())
        await interaction.response.edit_message(embed=embed, view=None)

    async def on_timeout(self):
        for item in self.children:
            item.disabled = True


class RemoveCrossServerSelect(discord.ui.Select):
    def __init__(self, options: list):
        super().__init__(placeholder="Select a connection to remove...", min_values=1, max_values=1, options=options)

    async def callback(self, interaction: discord.Interaction):
        if not await require_admin(interaction):
            return
        link_id = self.values[0]
        deleted = await role_connections_storage.delete_guild_link(link_id)
        if deleted:
            embed = discord.Embed(description="🗑️ Cross-server connection removed.", color=discord.Color.green())
        else:
            embed = discord.Embed(description="⚠️ That connection could not be found.", color=discord.Color.orange())
        await interaction.response.edit_message(embed=embed, view=None)


class RemoveCrossServerView(discord.ui.View):
    def __init__(self, options: list):
        super().__init__(timeout=180)
        self.add_item(RemoveCrossServerSelect(options))

    async def on_timeout(self):
        for item in self.children:
            item.disabled = True


class CrossServerManageView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=180)

    @discord.ui.button(label="Connect a Server", style=discord.ButtonStyle.success, emoji="➕", row=0)
    async def connect_server(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await require_admin(interaction):
            return
        mutual_guilds = []
        for g in bot.guilds:
            if g.id == interaction.guild_id:
                continue
            member = g.get_member(interaction.user.id)
            if member and member.guild_permissions.administrator:
                mutual_guilds.append(g)
        if not mutual_guilds:
            await interaction.response.send_message(
                "ℹ️ No other mutual servers found where you're also an Administrator and this bot is present.",
                ephemeral=True,
            )
            return
        embed = discord.Embed(
            title="Cross-Server Connect",
            description="What server should we connect to?",
            color=discord.Color.blurple(),
        )
        view = CrossServerSelectView(mutual_guilds)
        await interaction.response.edit_message(embed=embed, view=view)

    @discord.ui.button(label="Remove a Connection", style=discord.ButtonStyle.danger, emoji="➖", row=0)
    async def remove_connection(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await require_admin(interaction):
            return
        links = await role_connections_storage.get_guild_links(interaction.guild_id)
        if not links:
            await interaction.response.send_message("ℹ️ No cross-server connections to remove.", ephemeral=True)
            return
        options = []
        for link in links:
            other_id = link["guild_b_id"] if link["guild_a_id"] == interaction.guild_id else link["guild_a_id"]
            other_guild = bot.get_guild(other_id)
            other_name = other_guild.name if other_guild else f"Unknown Server ({other_id})"
            options.append(discord.SelectOption(label=other_name[:100], value=link["id"]))
        embed = discord.Embed(
            title="Remove a Cross-Server Connection",
            description="Select which connection to remove.",
            color=discord.Color.red(),
        )
        view = RemoveCrossServerView(options)
        await interaction.response.edit_message(embed=embed, view=view)

    @discord.ui.button(label="Back", style=discord.ButtonStyle.gray, emoji="⬅️", row=1)
    async def back(self, interaction: discord.Interaction, button: discord.ui.Button):
        embed = build_dashboard_embed(interaction.guild)
        await interaction.response.edit_message(embed=embed, view=DashboardView())

    async def on_timeout(self):
        for item in self.children:
            item.disabled = True


class DashboardView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Create Connection", style=discord.ButtonStyle.success,
                        emoji="➕", custom_id="rc_dashboard_create")
    async def create_connection(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await require_admin(interaction):
            return
        await interaction.response.send_modal(ConnectionNameModal())

    @discord.ui.button(label="Edit Connection", style=discord.ButtonStyle.primary,
                        emoji="✏️", custom_id="rc_dashboard_edit")
    async def edit_connection(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await require_admin(interaction):
            return
        connections = await role_connections_storage.get_connections(interaction.guild_id)
        if not connections:
            await interaction.response.send_message(
                "ℹ️ There are no role connections to edit yet. Create one first!", ephemeral=True
            )
            return
        view = ConnectionPickerView(connections, mode="edit")
        await interaction.response.send_message(
            "Select a connection to edit:", view=view, ephemeral=True
        )

    @discord.ui.button(label="Delete Connection", style=discord.ButtonStyle.danger,
                        emoji="🗑️", custom_id="rc_dashboard_delete")
    async def delete_connection(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await require_admin(interaction):
            return
        connections = await role_connections_storage.get_connections(interaction.guild_id)
        if not connections:
            await interaction.response.send_message(
                "ℹ️ There are no role connections to delete yet.", ephemeral=True
            )
            return
        view = ConnectionPickerView(connections, mode="delete")
        await interaction.response.send_message(
            "Select a connection to delete:", view=view, ephemeral=True
        )

    @discord.ui.button(label="View Connections", style=discord.ButtonStyle.secondary,
                        emoji="📋", custom_id="rc_dashboard_view")
    async def view_connections(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await require_admin(interaction):
            return
        connections = await role_connections_storage.get_connections(interaction.guild_id)
        embed = build_connections_list_embed(interaction.guild, connections)
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @discord.ui.button(label="Settings", style=discord.ButtonStyle.secondary,
                        emoji="⚙️", custom_id="rc_dashboard_settings")
    async def settings(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await require_admin(interaction):
            return
        settings = await role_connections_storage.get_settings(interaction.guild_id)
        embed = build_settings_embed(interaction.guild, settings)
        await interaction.response.send_message(embed=embed, view=SettingsView(), ephemeral=True)

    @discord.ui.button(label="Cross-Server", style=discord.ButtonStyle.secondary,
                        emoji="🌐", custom_id="rc_dashboard_cross_server", row=1)
    async def cross_server(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await require_admin(interaction):
            return
        links = await role_connections_storage.get_guild_links(interaction.guild_id)
        pairs = []
        for link in links:
            other_id = link["guild_b_id"] if link["guild_a_id"] == interaction.guild_id else link["guild_a_id"]
            other_guild = bot.get_guild(other_id)
            other_name = other_guild.name if other_guild else f"Unknown Server ({other_id})"
            pairs.append((link, other_name))
        embed = build_cross_server_list_embed(pairs)
        await interaction.response.send_message(embed=embed, view=CrossServerManageView(), ephemeral=True)




# ---------------------------------------------------------------------------
# Domain logic, embeds, and interactive views — Ticket subsystem
# ---------------------------------------------------------------------------

async def next_ticket_number(guild_id: int) -> int:
    current = await counters_store.get(guild_id, 0)
    current += 1
    await counters_store.set(guild_id, current)
    return current


async def get_ticket_record(channel_id: int):
    return await tickets_store.get(channel_id)


async def open_ticket_for(interaction: discord.Interaction, panel: dict, option: dict):
    # Caller (button/select callback) must already have deferred before
    # reaching this point — don't defer again here.
    guild = interaction.guild
    user = interaction.user

    try:
        existing_key, existing = await tickets_store.find_one(
            lambda k, v: v.get("guild_id") == guild.id
            and v.get("opener_id") == user.id
            and v.get("status") == "open"
        )
        if existing:
            channel = guild.get_channel(int(existing_key))
            if channel:
                await interaction.followup.send(
                    f"You already have an open ticket: {channel.mention}", ephemeral=True
                )
                return

        category_id = option.get("category_id") or panel.get("category_id")
        category = guild.get_channel(category_id) if category_id else None
        role_ids = option.get("role_ids") or panel.get("role_ids") or ([option.get("role_id") or panel.get("role_id")] if (option.get("role_id") or panel.get("role_id")) else [])
        roles = [guild.get_role(int(value)) for value in role_ids if str(value or "").isdigit()]
        roles = [role for role in roles if role is not None]
        role = roles[0] if roles else None

        number = await next_ticket_number(guild.id)
        option_label = option.get("label", "General")
        name_format = option.get("channel_name_format") or panel.get("channel_name_format") or "{username}-{number}"
        safe_name = name_format.replace("{username}", _slugify(user.name)).replace("{displayname}", _slugify(user.display_name)).replace("{type}", _slugify(option_label)).replace("{number}", f"{number:04d}")
        channel_name = re.sub(r"-{2,}", "-", re.sub(r"[^a-zA-Z0-9_-]", "-", safe_name)).strip("-_")[:90] or f"ticket-{number:04d}"

        overwrites = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            user: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True),
            guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, manage_channels=True),
        }
        for support_role in roles:
            overwrites[support_role] = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True)

        try:
            channel = await guild.create_text_channel(
                channel_name,
                category=category if isinstance(category, discord.CategoryChannel) else None,
                overwrites=overwrites,
                reason=f"Ticket opened by {user}",
            )
        except discord.Forbidden:
            await interaction.followup.send(
                "I don't have permission to create the ticket channel. "
                "I need **Manage Channels** and **Manage Roles**, and my role must be "
                "positioned above the support role in Server Settings → Roles.",
                ephemeral=True,
            )
            return
        except discord.HTTPException as e:
            await interaction.followup.send(f"Couldn't create the ticket channel: {e}", ephemeral=True)
            return

        custom_message = option.get("ticket_message") or panel.get("ticket_message")
        if custom_message:
            body = custom_message.replace("{user}", user.display_name).replace("{username}", user.display_name).replace("{display_name}", user.display_name).replace("{member}", user.display_name).replace("{mention}", user.mention).replace("{user_mention}", user.mention).replace("{member_mention}", user.mention).replace("{type}", option_label).replace("{server}", guild.name)
        else:
            body = "Thank you for contacting support.\nPlease describe your issue and wait for a response."

        ticket_heading = f"🎫 New Ticket — {guild.name} · #{number:04d}"
        body_lines = [line for line in body.splitlines() if line.strip() != ticket_heading]
        ticket_text = ticket_heading + "\n\n" + "\n".join(body_lines).strip()
        msg = await channel.send(
            content=(" ".join(support_role.mention for support_role in roles) + "\n" if roles else "") + ticket_text,
            view=TicketControlView(),
            allowed_mentions=discord.AllowedMentions(roles=True, users=False, everyone=False),
        )

        await tickets_store.set(channel.id, {
            "guild_id": guild.id,
            "opener_id": user.id,
            "claimed_by": None,
            "status": "open",
            "panel_message_id": panel.get("message_id"),
            "option_label": option_label,
            "role_id": role.id if role else None,
            "role_ids": [support_role.id for support_role in roles],
            "message_id": msg.id,
            "number": number,
        })

        await interaction.followup.send(f"Ticket created: {channel.mention}", ephemeral=True)

    except Exception as e:
        import traceback
        print("=== ERROR IN open_ticket_for ===")
        traceback.print_exc()
        try:
            await interaction.followup.send(
                f"Something went wrong creating your ticket: `{type(e).__name__}: {e}`\n"
                "This has been logged — please tell an admin.",
                ephemeral=True,
            )
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Persistent views (survive bot restarts because custom_id is fixed)
# ---------------------------------------------------------------------------

class LoggingView(discord.ui.View):
    """Base view that logs any unhandled exception from a button/select
    callback instead of letting it fail silently."""

    async def on_error(self, interaction: discord.Interaction, error: Exception, item):
        import traceback
        print(f"=== VIEW ERROR ({item}) ===")
        traceback.print_exc()
        message = f"Something went wrong: `{type(error).__name__}: {error}`"
        try:
            if interaction.response.is_done():
                await interaction.followup.send(message, ephemeral=True)
            else:
                await interaction.response.send_message(message, ephemeral=True)
        except Exception:
            pass


class TicketOpenView(LoggingView):
    def __init__(self, label: str = "Open Ticket", emoji: str | None = None):
        super().__init__(timeout=None)
        self.children[0].label = label
        if emoji:
            self.children[0].emoji = emoji

    @discord.ui.button(label="Open Ticket", style=discord.ButtonStyle.blurple, custom_id="persistent:ticket_open_btn")
    async def open_ticket(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        panel = await panels_store.get(interaction.message.id)
        if not panel:
            await interaction.followup.send("This panel is no longer configured.", ephemeral=True)
            return
        await open_ticket_for(interaction, panel, panel["options"][0])


class TicketSelectView(LoggingView):
    def __init__(self, options: list[dict] | None = None):
        super().__init__(timeout=None)
        if options:
            self.children[0].options = [
                discord.SelectOption(
                    label=opt["label"],
                    description=opt.get("description") or None,
                    emoji=opt.get("emoji") or None,
                    value=str(i),
                )
                for i, opt in enumerate(options)
            ]

    @discord.ui.select(
        placeholder="Select a ticket type...",
        custom_id="persistent:ticket_select_menu",
        options=[discord.SelectOption(label="placeholder")],
    )
    async def select_ticket_type(self, interaction: discord.Interaction, select: discord.ui.Select):
        await interaction.response.defer(ephemeral=True, thinking=True)
        panel = await panels_store.get(interaction.message.id)
        if not panel:
            await interaction.followup.send("This panel is no longer configured.", ephemeral=True)
            return
        index = int(select.values[0])
        option = panel["options"][index]
        await open_ticket_for(interaction, panel, option)


class TicketControlView(LoggingView):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="🙋 Claim", style=discord.ButtonStyle.green, custom_id="persistent:ticket_claim")
    async def claim(self, interaction: discord.Interaction, button: discord.ui.Button):
        await handle_claim(interaction)

    @discord.ui.button(label="🔒 Close", style=discord.ButtonStyle.red, custom_id="persistent:ticket_close")
    async def close(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(TicketCloseReasonModal())


class TicketClaimedView(LoggingView):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="🔓 Unclaim", style=discord.ButtonStyle.gray, custom_id="persistent:ticket_unclaim")
    async def unclaim(self, interaction: discord.Interaction, button: discord.ui.Button):
        await handle_unclaim(interaction)

    @discord.ui.button(label="🔒 Close", style=discord.ButtonStyle.red, custom_id="persistent:ticket_close2")
    async def close(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(TicketCloseReasonModal())


class TicketClosedView(LoggingView):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="🔓 Reopen", style=discord.ButtonStyle.green, custom_id="persistent:ticket_reopen")
    async def reopen(self, interaction: discord.Interaction, button: discord.ui.Button):
        await handle_reopen(interaction)

    @discord.ui.button(label="🗑️ Delete", style=discord.ButtonStyle.red, custom_id="persistent:ticket_delete")
    async def delete(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message("Only admins can delete tickets.", ephemeral=True)
            return
        await interaction.response.send_message("Deleting channel in 3 seconds...")
        await interaction.channel.delete(reason=f"Ticket deleted by {interaction.user}")
        await tickets_store.delete(interaction.channel.id)


# ---------------------------------------------------------------------------
# Claim / close / reopen logic (shared by buttons and slash commands)
# ---------------------------------------------------------------------------

async def handle_claim(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True, thinking=True)
    record = await get_ticket_record(interaction.channel.id)
    if not record:
        await interaction.followup.send("This isn't a ticket channel.", ephemeral=True)
        return
    if record["status"] != "open":
        await interaction.followup.send("This ticket is closed.", ephemeral=True)
        return
    if not _is_support(interaction.user, record.get("role_id")):
        await interaction.followup.send("Only support staff can claim tickets.", ephemeral=True)
        return
    if record.get("claimed_by"):
        claimer = interaction.guild.get_member(record["claimed_by"])
        await interaction.followup.send(
            f"Already claimed by {claimer.mention if claimer else 'someone'}.", ephemeral=True
        )
        return

    record["claimed_by"] = interaction.user.id
    record["claimed_by_name"] = interaction.user.display_name
    await tickets_store.set(interaction.channel.id, record)

    role = interaction.guild.get_role(record.get("role_id")) if record.get("role_id") else None
    if role:
        await interaction.channel.set_permissions(role, view_channel=True, send_messages=False, read_message_history=True)
    await interaction.channel.set_permissions(interaction.user, view_channel=True, send_messages=True, read_message_history=True)

    await interaction.channel.send(f"🙋 Ticket claimed by {interaction.user.mention}.", view=TicketClaimedView())
    await interaction.followup.send("Ticket claimed.", ephemeral=True)


async def handle_unclaim(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True, thinking=True)
    record = await get_ticket_record(interaction.channel.id)
    if not record:
        await interaction.followup.send("This isn't a ticket channel.", ephemeral=True)
        return
    if record.get("claimed_by") != interaction.user.id and not interaction.user.guild_permissions.administrator:
        await interaction.followup.send("Only the claimer or an admin can unclaim this.", ephemeral=True)
        return

    record["claimed_by"] = None
    await tickets_store.set(interaction.channel.id, record)

    role = interaction.guild.get_role(record.get("role_id")) if record.get("role_id") else None
    if role:
        await interaction.channel.set_permissions(role, view_channel=True, send_messages=True, read_message_history=True)

    await interaction.channel.send("🔓 Ticket unclaimed and reopened to the support team.", view=TicketControlView())
    await interaction.followup.send("Ticket unclaimed.", ephemeral=True)


class TicketCloseReasonModal(discord.ui.Modal, title="Close ticket"):
    reason = discord.ui.TextInput(
        label="Reason for closing",
        placeholder="Explain why this ticket is being closed...",
        style=discord.TextStyle.paragraph,
        min_length=1,
        max_length=1000,
        required=True,
    )

    async def on_submit(self, interaction: discord.Interaction):
        await handle_close(interaction, reason=str(self.reason.value).strip())


async def handle_close(interaction: discord.Interaction, reason: str = ""):
    if not interaction.response.is_done():
        await interaction.response.defer(ephemeral=True, thinking=True)
    record = await get_ticket_record(interaction.channel.id)
    if not record:
        await interaction.followup.send("This isn't a ticket channel.", ephemeral=True)
        return
    if record.get("status") == "closed":
        await interaction.followup.send("This ticket is already closed.", ephemeral=True)
        return
    reason = (reason or "").strip()
    if not reason:
        await interaction.followup.send("A closure reason is required.", ephemeral=True)
        return

    opener_id = int(record.get("opener_id") or 0)
    claimer_id = int(record.get("claimed_by") or 0)
    opener = interaction.guild.get_member(opener_id) if opener_id else None
    if opener is None and opener_id:
        try:
            opener = await interaction.guild.fetch_member(opener_id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            opener = None
    claimer = interaction.guild.get_member(claimer_id) if claimer_id else None
    claimer_name = claimer.display_name if claimer else (str(record.get("claimed_by_name") or "Unknown") if claimer_id else "Unclaimed")
    ticket_name = interaction.channel.name
    number = record.get("number", 0)

    record["status"] = "closed"
    record["closed_by"] = interaction.user.id
    record["closed_by_name"] = interaction.user.display_name
    record["close_reason"] = reason
    record["closed_at"] = int(time.time())
    await tickets_store.delete(interaction.channel.id)

    if opener:
        try:
            await interaction.channel.set_permissions(opener, view_channel=True, send_messages=False, read_message_history=True)
        except (discord.Forbidden, discord.HTTPException):
            pass

    try:
        await interaction.channel.edit(name=f"closed-{number:04d}")
    except discord.HTTPException:
        pass

    await interaction.channel.send(
        f"🔒 Ticket closed by {interaction.user.mention}.\n"
        f"Ticket: {ticket_name}\nClaimed by: {claimer_name}\nReason: {reason}",
        view=TicketClosedView(),
        allowed_mentions=discord.AllowedMentions.none(),
    )

    if opener:
        try:
            await opener.send(
                f"🔒 Your **{ticket_name}** ticket in **{interaction.guild.name}** was closed.\n"
                f"Ticket: {ticket_name}\nClaimed by: {claimer_name}\n"
                f"Closed by: {interaction.user.display_name}\nReason: {reason}"
            )
        except (discord.Forbidden, discord.HTTPException):
            pass

    await interaction.followup.send("Ticket closed.", ephemeral=True)


async def handle_reopen(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True, thinking=True)
    record = await get_ticket_record(interaction.channel.id)
    if not record:
        await interaction.followup.send("This isn't a ticket channel.", ephemeral=True)
        return

    record["status"] = "open"
    await tickets_store.set(interaction.channel.id, record)

    opener = interaction.guild.get_member(record["opener_id"])
    if opener:
        await interaction.channel.set_permissions(opener, view_channel=True, send_messages=True, read_message_history=True)

    number = record.get("number", 0)
    label = _slugify(record.get("option_label", "ticket"))
    try:
        await interaction.channel.edit(name=f"{label}-{number:04d}")
    except discord.HTTPException:
        pass

    await interaction.channel.send(f"🔓 Ticket reopened by {interaction.user.mention}.", view=TicketControlView())
    await interaction.followup.send("Ticket reopened.", ephemeral=True)


async def handle_transfer(interaction: discord.Interaction, target: discord.Member):
    await interaction.response.defer(ephemeral=True, thinking=True)
    record = await get_ticket_record(interaction.channel.id)
    if not record:
        await interaction.followup.send("This isn't a ticket channel.", ephemeral=True)
        return
    if record["status"] != "open":
        await interaction.followup.send("This ticket is closed.", ephemeral=True)
        return
    ticket_support_roles = record.get("role_ids") or record.get("role_id")
    if not _is_support(interaction.user, ticket_support_roles):
        await interaction.followup.send("Only support staff can transfer tickets.", ephemeral=True)
        return
    if not _is_support(target, ticket_support_roles):
        await interaction.followup.send(
            f"{target.mention} isn't part of any support role approved for this ticket, so they can't be assigned it.",
            ephemeral=True,
        )
        return
    if record.get("claimed_by") == target.id:
        await interaction.followup.send(f"{target.mention} already has this ticket.", ephemeral=True)
        return

    old_claimer_id = record.get("claimed_by")
    record["claimed_by"] = target.id
    record["claimed_by_name"] = target.display_name
    await tickets_store.set(interaction.channel.id, record)

    if old_claimer_id and old_claimer_id != target.id:
        old_member = interaction.guild.get_member(old_claimer_id)
        if old_member:
            try:
                await interaction.channel.set_permissions(old_member, overwrite=None)
            except discord.HTTPException:
                pass

    support_role_ids = record.get("role_ids") or ([record.get("role_id")] if record.get("role_id") else [])
    for support_role_id in support_role_ids:
        role = interaction.guild.get_role(int(support_role_id)) if str(support_role_id or "").isdigit() else None
        if role:
            await interaction.channel.set_permissions(role, view_channel=True, send_messages=False, read_message_history=True)
    await interaction.channel.set_permissions(target, view_channel=True, send_messages=True, read_message_history=True)

    await interaction.channel.send(
        f"{target.mention}\n🔁 Ticket transferred to {target.mention} by {interaction.user.mention}.",
        view=TicketClaimedView(),
        allowed_mentions=discord.AllowedMentions(users=True),
    )
    await interaction.followup.send(f"Transferred to {target.mention}.", ephemeral=True)


async def handle_add_user(interaction: discord.Interaction, target: discord.Member):
    await interaction.response.defer(ephemeral=True, thinking=True)
    record = await get_ticket_record(interaction.channel.id)
    if not record:
        await interaction.followup.send("This isn't a ticket channel.", ephemeral=True)
        return
    if not _is_support(interaction.user, record.get("role_id")):
        await interaction.followup.send("Only support staff can add people to a ticket.", ephemeral=True)
        return

    # Target can be ANY server member, not just support staff — e.g. a
    # witness, another department, or a colleague of the ticket opener.
    try:
        await interaction.channel.set_permissions(
            target, view_channel=True, send_messages=True, read_message_history=True
        )
    except discord.Forbidden:
        await interaction.followup.send("I don't have permission to edit this channel's permissions.", ephemeral=True)
        return

    await interaction.channel.send(f"➕ {target.mention} was added to this ticket by {interaction.user.mention}.")
    await interaction.followup.send(f"Added {target.mention} to the ticket.", ephemeral=True)


async def handle_remove_user(interaction: discord.Interaction, target: discord.Member):
    await interaction.response.defer(ephemeral=True, thinking=True)
    record = await get_ticket_record(interaction.channel.id)
    if not record:
        await interaction.followup.send("This isn't a ticket channel.", ephemeral=True)
        return
    if not _is_support(interaction.user, record.get("role_id")):
        await interaction.followup.send("Only support staff can remove people from a ticket.", ephemeral=True)
        return
    if target.id == record.get("opener_id"):
        await interaction.followup.send(
            "You can't remove the person who opened the ticket — use /close instead.", ephemeral=True
        )
        return

    try:
        await interaction.channel.set_permissions(target, overwrite=None)
    except discord.Forbidden:
        await interaction.followup.send("I don't have permission to edit this channel's permissions.", ephemeral=True)
        return

    await interaction.channel.send(f"➖ {target.mention} was removed from this ticket by {interaction.user.mention}.")
    await interaction.followup.send(f"Removed {target.mention} from the ticket.", ephemeral=True)


class RequestCloseView(LoggingView):
    """Stateless persistent view — looks the ticket up by channel each time
    so it keeps working after a bot restart."""

    def __init__(self):
        super().__init__(timeout=None)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        record = await get_ticket_record(interaction.channel.id)
        if not record:
            await interaction.response.send_message("This isn't a ticket channel.", ephemeral=True)
            return False
        if interaction.user.id != record.get("opener_id") and not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message(
                "Only the person who opened this ticket can respond to this request.", ephemeral=True
            )
            return False
        return True

    @discord.ui.button(label="✅ Yes, close it", style=discord.ButtonStyle.red, custom_id="persistent:requestclose_yes")
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(TicketCloseReasonModal())

    @discord.ui.button(label="❌ No, keep open", style=discord.ButtonStyle.gray, custom_id="persistent:requestclose_no")
    async def deny(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(
            content=f"❌ {interaction.user.mention} chose to keep this ticket open.", embed=None, view=None
        )


async def handle_request_close(interaction: discord.Interaction):
    record = await get_ticket_record(interaction.channel.id)
    if not record:
        await interaction.response.send_message("This isn't a ticket channel.", ephemeral=True)
        return
    if record["status"] != "open":
        await interaction.response.send_message("This ticket is already closed.", ephemeral=True)
        return
    if not _is_support(interaction.user, record.get("role_id")):
        await interaction.response.send_message("Only support staff can request a close.", ephemeral=True)
        return

    opener = interaction.guild.get_member(record["opener_id"])
    await interaction.response.send_message(
        content=(opener.mention + "\\n" if opener else "") +
        f"🔒 {interaction.user.mention} has requested to close this ticket. Do you want to close it now?",
        view=RequestCloseView(),
        allowed_mentions=discord.AllowedMentions(users=True),
    )


# ---------------------------------------------------------------------------
# /setup — panel builder UI
# ---------------------------------------------------------------------------

class SetupChoiceView(discord.ui.View):
    def __init__(self, author_id: int):
        super().__init__(timeout=180)
        self.author_id = author_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("This setup session isn't yours.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="🔘 Single Panel", style=discord.ButtonStyle.blurple)
    async def single(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(SinglePanelModal())

    @discord.ui.button(label="🔳 Multi-Panel (Dropdown)", style=discord.ButtonStyle.blurple)
    async def multi(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(MultiPanelModal())


class SinglePanelModal(discord.ui.Modal, title="Create Single Panel"):
    panel_title = discord.ui.TextInput(label="Panel Title", placeholder="Support Tickets", max_length=256)
    panel_message = discord.ui.TextInput(label="Message above the panel (optional)", style=discord.TextStyle.paragraph, required=False, max_length=1000)
    description = discord.ui.TextInput(
        label="Panel Embed Description", style=discord.TextStyle.paragraph,
        placeholder="Click below to open a ticket", max_length=1000,
    )
    channel_name_format = discord.ui.TextInput(label="Ticket Channel Name Format", default="{username}-{number}", placeholder="{username}-{number} or ticket-{number}", max_length=90)
    button_label = discord.ui.TextInput(label="Button Label", default="Open Ticket", max_length=80)
    button_emoji = discord.ui.TextInput(label="Button Emoji (optional)", required=False, max_length=10)
    ticket_message = discord.ui.TextInput(
        label="Ticket Welcome Message (optional)",
        style=discord.TextStyle.paragraph,
        placeholder="Use {user} and {type} as placeholders. Leave blank for the default message.",
        required=False,
        max_length=1000,
    )

    async def on_submit(self, interaction: discord.Interaction):
        builder = {
            "type": "single",
            "title": str(self.panel_title),
            "panel_message": str(self.panel_message) if self.panel_message.value else None,
            "description": str(self.description),
            "channel_name_format": str(self.channel_name_format),
            "ticket_message": str(self.ticket_message) if self.ticket_message.value else None,
            "options": [{
                "label": str(self.button_label),
                "emoji": str(self.button_emoji) if self.button_emoji.value else None,
            }],
        }
        view = DestinationView(builder)
        await interaction.response.send_message(
            "Choose where to post the panel and which category/role tickets should use:",
            view=view, ephemeral=True,
        )


class MultiPanelModal(discord.ui.Modal, title="Create Multi-Panel"):
    panel_title = discord.ui.TextInput(label="Panel Title", placeholder="Need Help?", max_length=256)
    panel_message = discord.ui.TextInput(label="Message above the panel (optional)", style=discord.TextStyle.paragraph, required=False, max_length=1000)
    description = discord.ui.TextInput(
        label="Panel Embed Description", style=discord.TextStyle.paragraph,
        placeholder="Select a category below to open a ticket", max_length=1000,
    )
    channel_name_format = discord.ui.TextInput(label="Default Ticket Channel Name Format", default="{username}-{number}", placeholder="{username}-{number} or ticket-{number}", max_length=90)
    ticket_message = discord.ui.TextInput(
        label="Default Ticket Welcome Message",
        style=discord.TextStyle.paragraph,
        placeholder="Use {user} and {type} as placeholders. Leave blank for the default message. Each ticket type can override this.",
        required=False,
        max_length=1000,
    )

    async def on_submit(self, interaction: discord.Interaction):
        builder = {
            "type": "multi",
            "title": str(self.panel_title),
            "panel_message": str(self.panel_message) if self.panel_message.value else None,
            "description": str(self.description),
            "channel_name_format": str(self.channel_name_format),
            "ticket_message": str(self.ticket_message) if self.ticket_message.value else None,
            "options": [],
        }
        active_builders[interaction.user.id] = builder
        await interaction.response.send_message(
            embed=build_manage_embed(builder),
            view=ManageMultiPanelView(interaction.user.id),
            ephemeral=True,
        )


def build_manage_embed(builder: dict) -> discord.Embed:
    embed = discord.Embed(title=f"Building: {builder['title']}", color=discord.Color.blurple())
    embed.description = builder["description"]
    if not builder["options"]:
        embed.add_field(name="Ticket Types", value="_None yet — click Add Option_", inline=False)
    else:
        lines = [f"{i+1}. **{o['label']}**" + (f" — {o['description']}" if o.get("description") else "") for i, o in enumerate(builder["options"])]
        embed.add_field(name="Ticket Types", value="\n".join(lines), inline=False)
    dest = "Not set" if "channel_id" not in builder else f"<#{builder['channel_id']}>"
    embed.add_field(name="Post to channel", value=dest, inline=True)
    return embed


class ManageMultiPanelView(discord.ui.View):
    def __init__(self, author_id: int):
        super().__init__(timeout=600)
        self.author_id = author_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("This setup session isn't yours.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="➕ Add Option", style=discord.ButtonStyle.blurple)
    async def add_option(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(AddOptionModal(self.author_id))

    @discord.ui.button(label="📍 Set Destination", style=discord.ButtonStyle.gray)
    async def set_destination(self, interaction: discord.Interaction, button: discord.ui.Button):
        builder = active_builders.get(self.author_id)
        if builder is None:
            await interaction.response.send_message("Session expired, please run /setup again.", ephemeral=True)
            return
        view = MultiDestinationPickView(self.author_id)
        await interaction.response.send_message(
            "Choose the channel to post in and the category tickets should be created under:",
            view=view, ephemeral=True,
        )

    @discord.ui.button(label="✅ Save & Post", style=discord.ButtonStyle.green)
    async def save(self, interaction: discord.Interaction, button: discord.ui.Button):
        builder = active_builders.get(self.author_id)
        if not builder or not builder["options"]:
            await interaction.response.send_message("Add at least one ticket type first.", ephemeral=True)
            return
        if "channel_id" not in builder:
            await interaction.response.send_message("Set a destination channel first.", ephemeral=True)
            return

        channel = interaction.guild.get_channel(builder["channel_id"])
        panel_text = "\\n\\n".join(part for part in [builder.get("panel_message") or "", builder["title"], builder["description"]] if part).strip()
        msg = await channel.send(content=panel_text[:2000] or "🎫 Open a ticket below.", view=TicketSelectView(builder["options"]))

        builder["message_id"] = msg.id
        await panels_store.set(msg.id, builder)
        active_builders.pop(self.author_id, None)

        await interaction.response.edit_message(content=f"✅ Panel posted in {channel.mention}!", embed=None, view=None)

    @discord.ui.button(label="❌ Cancel", style=discord.ButtonStyle.red)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        active_builders.pop(self.author_id, None)
        await interaction.response.edit_message(content="Cancelled.", embed=None, view=None)


class AddOptionModal(discord.ui.Modal, title="Add Ticket Type"):
    def __init__(self, author_id: int):
        super().__init__()
        self.author_id = author_id

    label = discord.ui.TextInput(label="Option Label", placeholder="Billing Issue", max_length=80)
    description = discord.ui.TextInput(label="Description (optional)", required=False, max_length=100)
    emoji = discord.ui.TextInput(label="Emoji (optional)", required=False, max_length=10)
    ticket_message = discord.ui.TextInput(
        label="Custom Welcome Message (optional)",
        style=discord.TextStyle.paragraph,
        placeholder="Overrides the panel default for this ticket type. {user} and {type} work here too.",
        required=False,
        max_length=1000,
    )

    async def on_submit(self, interaction: discord.Interaction):
        builder = active_builders.get(self.author_id)
        if builder is None:
            await interaction.response.send_message("Session expired, please run /setup again.", ephemeral=True)
            return

        option = {
            "label": str(self.label),
            "description": str(self.description) if self.description.value else None,
            "emoji": str(self.emoji) if self.emoji.value else None,
            "ticket_message": str(self.ticket_message) if self.ticket_message.value else None,
            "category_id": None,
            "role_id": None,
        }

        view = OptionRoleView(self.author_id, option)
        await interaction.response.send_message(
            f"Optionally pick a support role for **{option['label']}** (or skip to use the panel default):",
            view=view, ephemeral=True,
        )


class OptionRoleView(discord.ui.View):
    def __init__(self, author_id: int, option: dict):
        super().__init__(timeout=300)
        self.author_id = author_id
        self.option = option

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.author_id

    @discord.ui.select(cls=discord.ui.RoleSelect, placeholder="Support role for this ticket type")
    async def role_select(self, interaction: discord.Interaction, select: discord.ui.RoleSelect):
        self.option["role_id"] = select.values[0].id
        await self._finish(interaction)

    @discord.ui.button(label="Skip", style=discord.ButtonStyle.gray)
    async def skip(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._finish(interaction)

    async def _finish(self, interaction: discord.Interaction):
        builder = active_builders.get(self.author_id)
        if builder is None:
            await interaction.response.edit_message(content="Session expired, please run /setup again.", view=None)
            return
        builder["options"].append(self.option)
        await interaction.response.edit_message(
            content=f"Added **{self.option['label']}**. Return to your setup message to add more or save.",
            view=None,
        )


class DestinationView(discord.ui.View):
    def __init__(self, builder: dict):
        super().__init__(timeout=300)
        self.builder = builder
        self.channel_id = None
        self.category_id = None
        self.role_id = None

    @discord.ui.select(cls=discord.ui.ChannelSelect, channel_types=[discord.ChannelType.text], placeholder="Channel to post the panel in", row=0)
    async def channel_select(self, interaction: discord.Interaction, select: discord.ui.ChannelSelect):
        self.channel_id = select.values[0].id
        await interaction.response.defer()

    @discord.ui.select(cls=discord.ui.ChannelSelect, channel_types=[discord.ChannelType.category], placeholder="Category for ticket channels", row=1)
    async def category_select(self, interaction: discord.Interaction, select: discord.ui.ChannelSelect):
        self.category_id = select.values[0].id
        await interaction.response.defer()

    @discord.ui.select(cls=discord.ui.RoleSelect, placeholder="Support role", row=2)
    async def role_select(self, interaction: discord.Interaction, select: discord.ui.RoleSelect):
        self.role_id = select.values[0].id
        await interaction.response.defer()

    @discord.ui.button(label="✅ Confirm & Post", style=discord.ButtonStyle.green, row=3)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not (self.channel_id and self.category_id and self.role_id):
            await interaction.response.send_message("Please select a channel, category, and role first.", ephemeral=True)
            return

        self.builder["channel_id"] = self.channel_id
        self.builder["category_id"] = self.category_id
        self.builder["role_id"] = self.role_id

        channel = interaction.guild.get_channel(self.channel_id)
        opt = self.builder["options"][0]
        panel_text = "\\n\\n".join(part for part in [self.builder["title"], self.builder["description"]] if part).strip()
        msg = await channel.send(content=panel_text[:2000] or "🎫 Open a ticket below.", view=TicketOpenView(opt["label"], opt.get("emoji")))

        self.builder["message_id"] = msg.id
        await panels_store.set(msg.id, self.builder)

        await interaction.response.edit_message(content=f"✅ Panel posted in {channel.mention}!", view=None)


class MultiDestinationPickView(discord.ui.View):
    def __init__(self, author_id: int):
        super().__init__(timeout=300)
        self.author_id = author_id
        self.channel_id = None
        self.category_id = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.author_id

    @discord.ui.select(cls=discord.ui.ChannelSelect, channel_types=[discord.ChannelType.text], placeholder="Channel to post the panel in", row=0)
    async def channel_select(self, interaction: discord.Interaction, select: discord.ui.ChannelSelect):
        self.channel_id = select.values[0].id
        await interaction.response.defer()

    @discord.ui.select(cls=discord.ui.ChannelSelect, channel_types=[discord.ChannelType.category], placeholder="Default category for ticket channels", row=1)
    async def category_select(self, interaction: discord.Interaction, select: discord.ui.ChannelSelect):
        self.category_id = select.values[0].id
        await interaction.response.defer()

    @discord.ui.button(label="✅ Set", style=discord.ButtonStyle.green, row=2)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not (self.channel_id and self.category_id):
            await interaction.response.send_message("Please select both a channel and a category.", ephemeral=True)
            return
        builder = active_builders.get(self.author_id)
        if builder is None:
            await interaction.response.edit_message(content="Session expired, please run /setup again.", view=None)
            return
        builder["channel_id"] = self.channel_id
        builder["category_id"] = self.category_id
        await interaction.response.edit_message(content="Destination set. Return to your setup message to save & post.", view=None)




# ---------------------------------------------------------------------------
# Domain logic and interactive views — Voice (Cedar Cove) subsystem
# ---------------------------------------------------------------------------


class LobbyChannelSelect(discord.ui.ChannelSelect):

    def __init__(self):
        super().__init__(
            placeholder="Select the lobby voice channel...",
            channel_types=[discord.ChannelType.voice],
            min_values=1,
            max_values=1,
            row=0
        )

    async def callback(
        self,
        interaction: discord.Interaction
    ):
        self.view.lobby_channel = self.values[0].id
        print(f"Selected lobby: {self.values[0].id}")

        await interaction.response.defer()


class DestinationChannelSelect(discord.ui.ChannelSelect):

    def __init__(self):
        super().__init__(
            placeholder="Select destination voice channels...",
            channel_types=[discord.ChannelType.voice],
            min_values=1,
            max_values=25,
            row=1
        )

    async def callback(
        self,
        interaction: discord.Interaction
    ):
        self.view.destination_channels = [
            channel.id for channel in self.values
        ]
        print(f"Selected destinations: {[c.id for c in self.values]}")

        await interaction.response.defer()


class LobbySetupView(discord.ui.View):

    def __init__(self):
        super().__init__(
            timeout=None
        )

        self.lobby_channel = None
        self.destination_channels = []

        self.add_item(
            LobbyChannelSelect()
        )

        self.add_item(
            DestinationChannelSelect()
        )

    @discord.ui.button(
        label="Save",
        style=discord.ButtonStyle.green,
        emoji="✅",
        row=2
    )
    async def save(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button
    ):

        try:
            print("Save button clicked!")
            print(f"Lobby: {self.lobby_channel}")
            print(f"Destinations: {self.destination_channels}")

            if self.lobby_channel is None:
                print("No lobby channel selected")
                await interaction.response.send_message(
                    "Please select a lobby voice channel.",
                    ephemeral=True
                )
                return

            if len(self.destination_channels) == 0:
                print("No destination channels selected")
                await interaction.response.send_message(
                    "Please select destination channels.",
                    ephemeral=True
                )
                return

            # Acknowledge immediately, before any I/O, so we never
            # miss Discord's 3-second interaction response window.
            await interaction.response.defer()

            print("Saving to MongoDB...")

            await vc_guild_configs.update_one(
                {
                    "_id": interaction.guild.id
                },
                {
                    "$set": {
                        "lobby_channel": self.lobby_channel,
                        "destination_channels": self.destination_channels
                    }
                },
                upsert=True
            )

            print("Saved successfully!")

            embed = discord.Embed(
                title="Lobby Saved",
                description="Your lobby system has been configured.",
                color=discord.Color.green()
            )

            await interaction.edit_original_response(
                embed=embed,
                view=None
            )

        except Exception as e:
            print(f"SAVE ERROR: {e}")
            import traceback
            traceback.print_exc()

            if not interaction.response.is_done():
                await interaction.response.send_message(
                    f"Error: {e}",
                    ephemeral=True
                )
            else:
                await interaction.followup.send(
                    f"Error: {e}",
                    ephemeral=True
                )

    @discord.ui.button(
        label="Cancel",
        style=discord.ButtonStyle.red,
        emoji="❌",
        row=2
    )
    async def cancel(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button
    ):

        await interaction.response.edit_message(
            content="Lobby setup cancelled.",
            embed=None,
            view=None
        )


async def get_temp_channel(member: discord.Member):
    if not member.voice or not member.voice.channel:
        return None, None

    channel = member.voice.channel

    doc = await temp_channels.find_one(
        {
            "channel_id": channel.id
        }
    )

    return channel, doc


async def claim_channel(channel: discord.VoiceChannel, member: discord.Member):
    await temp_channels.update_one(
        {
            "channel_id": channel.id
        },
        {
            "$set": {
                "owner": member.id
            }
        }
    )

    try:
        await channel.set_permissions(
            member,
            connect=True,
            manage_channels=True,
            move_members=True,
            reason="New channel owner"
        )
    except discord.HTTPException:
        pass


class RenameModal(discord.ui.Modal, title="Rename Channel"):

    name = discord.ui.TextInput(
        label="New channel name",
        max_length=100
    )

    def __init__(self, channel: discord.VoiceChannel):
        super().__init__()
        self.channel = channel

    async def on_submit(self, interaction: discord.Interaction):
        try:
            await self.channel.edit(
                name=str(self.name),
                reason="Renamed via control panel"
            )
            await interaction.response.send_message(
                f"📛 Channel renamed to **{self.name}**.",
                ephemeral=True
            )
        except discord.HTTPException as e:
            await interaction.response.send_message(
                f"Couldn't rename the channel: {e}",
                ephemeral=True
            )


class LimitModal(discord.ui.Modal, title="Set User Limit"):

    limit = discord.ui.TextInput(
        label="User limit (0 = unlimited, max 99)",
        max_length=2
    )

    def __init__(self, channel: discord.VoiceChannel):
        super().__init__()
        self.channel = channel

    async def on_submit(self, interaction: discord.Interaction):
        try:
            value = int(str(self.limit))
        except ValueError:
            await interaction.response.send_message(
                "Please enter a whole number.",
                ephemeral=True
            )
            return

        value = max(0, min(value, 99))

        try:
            await self.channel.edit(
                user_limit=value,
                reason="Limit changed via control panel"
            )
            await interaction.response.send_message(
                f"🔢 User limit set to {'unlimited' if value == 0 else value}.",
                ephemeral=True
            )
        except discord.HTTPException as e:
            await interaction.response.send_message(
                f"Couldn't set the limit: {e}",
                ephemeral=True
            )


class UserActionSelect(discord.ui.UserSelect):

    def __init__(self, channel: discord.VoiceChannel, action: str):
        super().__init__(
            placeholder=f"Select a member to {action}...",
            min_values=1,
            max_values=1
        )
        self.channel = channel
        self.action = action

    async def callback(self, interaction: discord.Interaction):
        target = self.values[0]
        channel = self.channel
        action = self.action
        guild = interaction.guild

        if action == "trust":
            await temp_channels.update_one(
                {"channel_id": channel.id},
                {"$addToSet": {"trusted": target.id}}
            )
            await channel.set_permissions(
                target, connect=True, speak=True,
                reason="Trusted via control panel"
            )
            msg = f"🤝 {target.mention} is now trusted."

        elif action == "untrust":
            await temp_channels.update_one(
                {"channel_id": channel.id},
                {"$pull": {"trusted": target.id}}
            )
            await channel.set_permissions(
                target, overwrite=None,
                reason="Untrusted via control panel"
            )
            msg = f"🚫 {target.mention} is no longer trusted."

        elif action == "kick":
            member = guild.get_member(target.id)
            if member and member.voice and member.voice.channel and member.voice.channel.id == channel.id:
                await member.move_to(None, reason="Kicked via control panel")
                msg = f"👢 {target.mention} was removed from the channel."
            else:
                msg = f"{target.mention} isn't in the channel."

        elif action == "block":
            await temp_channels.update_one(
                {"channel_id": channel.id},
                {"$addToSet": {"blocked": target.id}}
            )
            await channel.set_permissions(
                target, connect=False,
                reason="Blocked via control panel"
            )
            member = guild.get_member(target.id)
            if member and member.voice and member.voice.channel and member.voice.channel.id == channel.id:
                await member.move_to(None, reason="Blocked via control panel")
            msg = f"⛔ {target.mention} has been blocked."

        elif action == "unblock":
            await temp_channels.update_one(
                {"channel_id": channel.id},
                {"$pull": {"blocked": target.id}}
            )
            await channel.set_permissions(
                target, overwrite=None,
                reason="Unblocked via control panel"
            )
            msg = f"✅ {target.mention} has been unblocked."

        elif action == "transfer":
            member = guild.get_member(target.id)
            if not member or not member.voice or not member.voice.channel or member.voice.channel.id != channel.id:
                await interaction.response.edit_message(
                    content=f"{target.mention} needs to be in the channel to receive ownership.",
                    view=None
                )
                return
            await claim_channel(channel, member)
            msg = f"🔁 Ownership transferred to {target.mention}."

        else:
            msg = "Unknown action."

        await interaction.response.edit_message(content=msg, view=None)


class UserActionView(discord.ui.View):

    def __init__(self, channel: discord.VoiceChannel, action: str):
        super().__init__(timeout=60)
        self.add_item(UserActionSelect(channel, action))

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        item: discord.ui.Item
    ):
        print(f"USER ACTION ERROR on {item}: {error}")
        import traceback
        traceback.print_exc()

        try:
            if not interaction.response.is_done():
                await interaction.response.send_message(
                    f"Something went wrong: {error}",
                    ephemeral=True
                )
            else:
                await interaction.followup.send(
                    f"Something went wrong: {error}",
                    ephemeral=True
                )
        except discord.HTTPException:
            pass


class RegionSelect(discord.ui.Select):

    def __init__(self, channel: discord.VoiceChannel):
        options = [
            discord.SelectOption(label="Automatic", value="auto"),
            discord.SelectOption(label="US East", value="us-east"),
            discord.SelectOption(label="US West", value="us-west"),
            discord.SelectOption(label="US Central", value="us-central"),
            discord.SelectOption(label="Europe", value="rotterdam"),
            discord.SelectOption(label="Singapore", value="singapore"),
            discord.SelectOption(label="Japan", value="japan"),
            discord.SelectOption(label="Sydney", value="sydney"),
            discord.SelectOption(label="India", value="india"),
            discord.SelectOption(label="Brazil", value="brazil"),
        ]
        super().__init__(
            placeholder="Choose a region...",
            options=options,
            min_values=1,
            max_values=1
        )
        self.channel = channel

    async def callback(self, interaction: discord.Interaction):
        value = self.values[0]
        region = None if value == "auto" else value

        try:
            await self.channel.edit(
                rtc_region=region,
                reason="Region changed via control panel"
            )
            label = next(
                (o.label for o in self.options if o.value == value),
                value
            )
            await interaction.response.edit_message(
                content=f"🌍 Region set to **{label}**.",
                view=None
            )
        except discord.HTTPException as e:
            await interaction.response.edit_message(
                content=f"Couldn't change the region: {e}",
                view=None
            )


class RegionSelectView(discord.ui.View):

    def __init__(self, channel: discord.VoiceChannel):
        super().__init__(timeout=60)
        self.add_item(RegionSelect(channel))

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        item: discord.ui.Item
    ):
        print(f"REGION SELECT ERROR on {item}: {error}")
        import traceback
        traceback.print_exc()

        try:
            if not interaction.response.is_done():
                await interaction.response.send_message(
                    f"Something went wrong: {error}",
                    ephemeral=True
                )
            else:
                await interaction.followup.send(
                    f"Something went wrong: {error}",
                    ephemeral=True
                )
        except discord.HTTPException:
            pass


class VoicePanelView(discord.ui.View):

    def __init__(self):
        super().__init__(timeout=None)

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        item: discord.ui.Item
    ):
        print(f"VOICE PANEL ERROR on {item}: {error}")
        import traceback
        traceback.print_exc()

        try:
            if not interaction.response.is_done():
                await interaction.response.send_message(
                    f"Something went wrong: {error}",
                    ephemeral=True
                )
            else:
                await interaction.followup.send(
                    f"Something went wrong: {error}",
                    ephemeral=True
                )
        except discord.HTTPException:
            pass

    async def _require_temp_channel(self, interaction: discord.Interaction):
        channel, doc = await get_temp_channel(interaction.user)

        if not channel or not doc:
            await interaction.response.send_message(
                "You need to be in a temporary voice channel to use this.",
                ephemeral=True
            )
            return None, None

        return channel, doc

    async def _require_owner(self, interaction: discord.Interaction):
        channel, doc = await self._require_temp_channel(interaction)

        if not channel:
            return None, None

        if doc.get("owner") != interaction.user.id:
            await interaction.response.send_message(
                "Only the channel owner can do that.",
                ephemeral=True
            )
            return None, None

        return channel, doc

    @discord.ui.button(label="Name", emoji="📛", style=discord.ButtonStyle.secondary, custom_id="vcpanel:name", row=0)
    async def btn_name(self, interaction: discord.Interaction, button: discord.ui.Button):
        channel, doc = await self._require_owner(interaction)
        if not channel:
            return
        await interaction.response.send_modal(RenameModal(channel))

    @discord.ui.button(label="Limit", emoji="🔢", style=discord.ButtonStyle.secondary, custom_id="vcpanel:limit", row=0)
    async def btn_limit(self, interaction: discord.Interaction, button: discord.ui.Button):
        channel, doc = await self._require_owner(interaction)
        if not channel:
            return
        await interaction.response.send_modal(LimitModal(channel))

    @discord.ui.button(label="Privacy", emoji="🔒", style=discord.ButtonStyle.secondary, custom_id="vcpanel:privacy", row=0)
    async def btn_privacy(self, interaction: discord.Interaction, button: discord.ui.Button):
        channel, doc = await self._require_owner(interaction)
        if not channel:
            return

        locked = not doc.get("locked", False)
        overwrite = channel.overwrites_for(interaction.guild.default_role)
        overwrite.connect = not locked

        await channel.set_permissions(
            interaction.guild.default_role,
            overwrite=overwrite,
            reason="Privacy toggled via control panel"
        )
        await temp_channels.update_one(
            {"channel_id": channel.id},
            {"$set": {"locked": locked}}
        )
        await interaction.response.send_message(
            f"🔒 Channel is now {'locked' if locked else 'unlocked'}.",
            ephemeral=True
        )

    @discord.ui.button(label="Waiting R.", emoji="⏱️", style=discord.ButtonStyle.secondary, custom_id="vcpanel:waiting", row=0)
    async def btn_waiting(self, interaction: discord.Interaction, button: discord.ui.Button):
        channel, doc = await self._require_owner(interaction)
        if not channel:
            return

        waiting = not doc.get("waiting_room", False)
        overwrite = channel.overwrites_for(interaction.guild.default_role)
        overwrite.connect = not waiting
        overwrite.view_channel = True

        await channel.set_permissions(
            interaction.guild.default_role,
            overwrite=overwrite,
            reason="Waiting room toggled via control panel"
        )
        await temp_channels.update_one(
            {"channel_id": channel.id},
            {"$set": {"waiting_room": waiting}}
        )
        await interaction.response.send_message(
            f"⏱️ Waiting room {'enabled' if waiting else 'disabled'}. "
            f"{'New joiners will need you to give them access.' if waiting else 'Anyone can join freely again.'}",
            ephemeral=True
        )

    @discord.ui.button(label="Chat", emoji="💬", style=discord.ButtonStyle.secondary, custom_id="vcpanel:chat", row=0)
    async def btn_chat(self, interaction: discord.Interaction, button: discord.ui.Button):
        channel, doc = await self._require_owner(interaction)
        if not channel:
            return

        chat_locked = not doc.get("chat_locked", False)
        overwrite = channel.overwrites_for(interaction.guild.default_role)
        overwrite.send_messages = not chat_locked

        await channel.set_permissions(
            interaction.guild.default_role,
            overwrite=overwrite,
            reason="Chat toggled via control panel"
        )
        await temp_channels.update_one(
            {"channel_id": channel.id},
            {"$set": {"chat_locked": chat_locked}}
        )
        await interaction.response.send_message(
            f"💬 Text chat is now {'locked' if chat_locked else 'unlocked'}.",
            ephemeral=True
        )

    @discord.ui.button(label="Trust", emoji="🤝", style=discord.ButtonStyle.secondary, custom_id="vcpanel:trust", row=1)
    async def btn_trust(self, interaction: discord.Interaction, button: discord.ui.Button):
        channel, doc = await self._require_owner(interaction)
        if not channel:
            return
        await interaction.response.send_message(
            "Select a member to trust:",
            view=UserActionView(channel, "trust"),
            ephemeral=True
        )

    @discord.ui.button(label="Untrust", emoji="🚷", style=discord.ButtonStyle.secondary, custom_id="vcpanel:untrust", row=1)
    async def btn_untrust(self, interaction: discord.Interaction, button: discord.ui.Button):
        channel, doc = await self._require_owner(interaction)
        if not channel:
            return
        await interaction.response.send_message(
            "Select a member to untrust:",
            view=UserActionView(channel, "untrust"),
            ephemeral=True
        )

    @discord.ui.button(label="Invite", emoji="📨", style=discord.ButtonStyle.secondary, custom_id="vcpanel:invite", row=1)
    async def btn_invite(self, interaction: discord.Interaction, button: discord.ui.Button):
        channel, doc = await self._require_temp_channel(interaction)
        if not channel:
            return
        try:
            invite = await channel.create_invite(
                max_age=3600,
                reason="Temp voice channel invite"
            )
            await interaction.response.send_message(
                f"📨 Invite link (expires in 1 hour): {invite.url}",
                ephemeral=True
            )
        except discord.Forbidden:
            await interaction.response.send_message(
                "I don't have permission to create an invite for this channel.",
                ephemeral=True
            )

    @discord.ui.button(label="Kick", emoji="👢", style=discord.ButtonStyle.secondary, custom_id="vcpanel:kick", row=1)
    async def btn_kick(self, interaction: discord.Interaction, button: discord.ui.Button):
        channel, doc = await self._require_owner(interaction)
        if not channel:
            return
        await interaction.response.send_message(
            "Select a member to remove from the channel:",
            view=UserActionView(channel, "kick"),
            ephemeral=True
        )

    @discord.ui.button(label="Region", emoji="🌍", style=discord.ButtonStyle.secondary, custom_id="vcpanel:region", row=1)
    async def btn_region(self, interaction: discord.Interaction, button: discord.ui.Button):
        channel, doc = await self._require_owner(interaction)
        if not channel:
            return
        await interaction.response.send_message(
            "Choose a voice region:",
            view=RegionSelectView(channel),
            ephemeral=True
        )

    @discord.ui.button(label="Block", emoji="⛔", style=discord.ButtonStyle.secondary, custom_id="vcpanel:block", row=2)
    async def btn_block(self, interaction: discord.Interaction, button: discord.ui.Button):
        channel, doc = await self._require_owner(interaction)
        if not channel:
            return
        await interaction.response.send_message(
            "Select a member to block:",
            view=UserActionView(channel, "block"),
            ephemeral=True
        )

    @discord.ui.button(label="Unblock", emoji="✅", style=discord.ButtonStyle.secondary, custom_id="vcpanel:unblock", row=2)
    async def btn_unblock(self, interaction: discord.Interaction, button: discord.ui.Button):
        channel, doc = await self._require_owner(interaction)
        if not channel:
            return
        await interaction.response.send_message(
            "Select a member to unblock:",
            view=UserActionView(channel, "unblock"),
            ephemeral=True
        )

    @discord.ui.button(label="Claim", emoji="👑", style=discord.ButtonStyle.secondary, custom_id="vcpanel:claim", row=2)
    async def btn_claim(self, interaction: discord.Interaction, button: discord.ui.Button):
        channel, doc = await self._require_temp_channel(interaction)
        if not channel:
            return

        owner_id = doc.get("owner")
        owner_member = interaction.guild.get_member(owner_id) if owner_id else None
        owner_present = bool(
            owner_member and owner_member.voice
            and owner_member.voice.channel
            and owner_member.voice.channel.id == channel.id
        )

        if owner_present:
            await interaction.response.send_message(
                "The current owner is still in the channel.",
                ephemeral=True
            )
            return

        await claim_channel(channel, interaction.user)
        await interaction.response.send_message(
            f"👑 You are now the owner of {channel.mention}.",
            ephemeral=True
        )

    @discord.ui.button(label="Transfer", emoji="🔁", style=discord.ButtonStyle.secondary, custom_id="vcpanel:transfer", row=2)
    async def btn_transfer(self, interaction: discord.Interaction, button: discord.ui.Button):
        channel, doc = await self._require_owner(interaction)
        if not channel:
            return
        await interaction.response.send_message(
            "Select a member to transfer ownership to:",
            view=UserActionView(channel, "transfer"),
            ephemeral=True
        )

    @discord.ui.button(label="Delete", emoji="🗑️", style=discord.ButtonStyle.danger, custom_id="vcpanel:delete", row=2)
    async def btn_delete(self, interaction: discord.Interaction, button: discord.ui.Button):
        channel, doc = await self._require_owner(interaction)
        if not channel:
            return

        await interaction.response.send_message(
            "Channel will be deleted.",
            ephemeral=True
        )
        await temp_channels.delete_one({"channel_id": channel.id})
        try:
            await channel.delete(reason="Deleted via control panel")
        except discord.HTTPException:
            pass


def build_panel_embed() -> discord.Embed:
    return discord.Embed(
        title="TempVoice Controls",
        description=(
            "This interface can be used to manage temporary voice channels.\n"
            "More options are available with `/vc` commands."
        ),
        color=discord.Color.dark_theme()
    )


# ---------------------------------------------------------------------------
# Bot + slash commands
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Bot
# ---------------------------------------------------------------------------

class MegaBot(commands.Bot):
    def __init__(self):
        super().__init__(command_prefix=commands.when_mentioned_or("!"), intents=intents)
        self.owner_id = None
        self._health_runner: Optional[web.AppRunner] = None
        self._verification_server = None
        self._verification_task = None
        self._temporary_ban_task = None

    async def setup_hook(self):
        try:
            application = await self.application_info()
            application_owner = application.owner
            if application.team and application.team.owner:
                application_owner = application.team.owner
            self.owner_id = application_owner.id if application_owner else None
            if self.owner_id:
                logger.info("Owner-only !stop command enabled.")
            else:
                logger.warning("Could not identify the application owner; !stop is disabled.")
        except Exception:
            logger.exception("Could not identify the application owner; !stop is disabled.")
            self.owner_id = None

        try:
            await self.appeal_tokens_collection.create_index("token", unique=True)
            await self.temp_bans_collection.create_index([("active", 1), ("expiresAt", 1)])
        except Exception:
            logger.exception("Could not initialize moderation indexes")

        try:
            await self.community_events_collection.create_index([("guild_id", 1), ("status", 1), ("starts_at", 1)])
        except Exception:
            logger.exception("Could not initialize community event indexes")
        from community_events import setup_community_events
        setup_community_events(self)
        from report_system import setup_report_system
        await setup_report_system(self, cedar_cove_db)
        from global_staff_roles import setup_global_staff_roles
        setup_global_staff_roles(self, cedar_cove_db)
        from self_roles import setup_self_roles
        await setup_self_roles(self, cedar_cove_db)
        from giveaway import setup_giveaway
        await setup_giveaway(self, cedar_cove_db)
        if not self._temporary_ban_task:
            self._temporary_ban_task = asyncio.create_task(temporary_ban_expiry_loop(self))

        # Start periodic role nickname syncing only after Discord's event loop is running.
        if not getattr(self, "_role_nickname_sync_task", None):
            from staff_dashboard import _role_nickname_sync_loop
            self._role_nickname_sync_task = asyncio.create_task(_role_nickname_sync_loop(self))

        # Role Connections storage needs an explicit connect step (it pings
        # MongoDB to decide whether to use it or fall back to JSON).
        try:
            await role_connections_storage.connect()
        except Exception:
            logger.exception("Storage failed to initialize; falling back to in-memory defaults where possible")

        # Cedar Cove (voice) storage has no fallback, so this just logs a
        # warning rather than blocking startup if MongoDB isn't reachable.
        await check_cedar_cove_mongodb()

        # Re-register every persistent (timeout=None) view so buttons/selects
        # created before a restart keep working.
        self.add_view(DashboardView())
        self.add_view(TicketOpenView())
        self.add_view(TicketSelectView())
        self.add_view(TicketControlView())
        self.add_view(TicketClaimedView())
        self.add_view(TicketClosedView())
        self.add_view(RequestCloseView())
        self.add_view(VoicePanelView())
        self.add_view(RoleplayJoinView())

        try:
            self._verification_server, self._verification_task = await _start_verification_api()
        except Exception:
            logger.exception("Failed to start the verification API")
            raise

        try:
            self._health_runner = await start_health_server()
        except Exception:
            logger.exception("Failed to start the health check server")
            self._verification_server.should_exit = True
            if self._verification_task:
                await asyncio.gather(self._verification_task, return_exceptions=True)
            raise

        try:
            synced = await self.tree.sync()
            logger.info("Synced %d command(s) globally.", len(synced))
        except Exception:
            logger.exception(
                "Failed to sync application commands. The bot will still start, "
                "but slash commands may not appear until this is resolved."
            )

    async def on_message(self, message):
        if message.author.bot:
            return

        if message.content.strip().casefold() == "!stop":
            if self.owner_id is None or message.author.id != self.owner_id:
                return
            try:
                await message.reply("Owner shutdown accepted. Noxen is disconnecting now.")
            except discord.HTTPException:
                pass
            logger.warning("Owner requested shutdown with !stop.")
            await self.close()
            return

        # Relay source-channel messages immediately; bot/webhook messages are ignored
        # above, preventing relay loops between connected servers.
        try:
            link = await cross_server_channel_links.find_one({
                "_id": message.channel.id, "source_guild_id": message.guild.id, "enabled": True
            }) if message.guild else None
            if link:
                destination = bot.get_channel(int(link.get("target_channel_id", 0)))
                if destination is None:
                    destination = await bot.fetch_channel(int(link.get("target_channel_id", 0)))
                display_name = getattr(message.author, "display_name", message.author.name)
                avatar_url = message.author.display_avatar.url
                content = (message.content or "").strip()
                embed = discord.Embed(
                    description=content[:4096] if content else None,
                    color=discord.Color.blurple(),
                    timestamp=message.created_at
                )
                embed.set_author(name=display_name, icon_url=avatar_url)
                embed.set_footer(text=f"{message.guild.name} · #{message.channel.name}")
                if message.attachments:
                    files_text = "\\n".join(f"[{attachment.filename}]({attachment.url})" for attachment in message.attachments)
                    embed.add_field(name="Attachments", value=files_text[:1024], inline=False)
                if message.embeds and not content and not message.attachments:
                    embed.description = "Shared an embed or rich message."
                await destination.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        except discord.NotFound:
            logger.warning("Cross-server relay destination channel no longer exists for source %s", message.channel.id)
        except discord.Forbidden:
            logger.warning("Missing permission to relay from source channel %s to its destination", message.channel.id)
        except Exception:
            logger.exception("Cross-server channel relay failed for message %s", message.id)

        await self.process_commands(message)

    async def close(self):
        if self._health_runner:
            await self._health_runner.cleanup()
        if self._verification_server:
            self._verification_server.should_exit = True
        if self._verification_task and not self._verification_task.done():
            await asyncio.gather(self._verification_task, return_exceptions=True)
        await super().close()

    async def _sync_dashboard_guild_cache(self):
        collection = cedar_cove_db["dashboard_bot_guilds"]
        documents = [
            {"_id": str(guild.id), "name": guild.name, "icon": guild.icon.key if guild.icon else None}
            for guild in self.guilds
        ]
        await collection.delete_many({})
        if documents:
            await collection.insert_many(documents)

    async def _capture_dashboard_inviter(self, guild, retries=1):
        if not self.user:
            return
        for attempt in range(retries):
            me = guild.me
            if not me or not me.guild_permissions.view_audit_log:
                logger.warning("Grant Cedar Cove View Audit Log in %s so it can identify who invited it.", guild.name)
                return
            try:
                async for entry in guild.audit_logs(limit=100, action=discord.AuditLogAction.bot_add):
                    target = getattr(entry, "target", None)
                    if target and target.id == self.user.id and entry.user:
                        await cedar_cove_db["dashboard_guild_access"].update_one(
                            {"_id": str(guild.id)},
                            {"$set": {"inviter_id": str(entry.user.id), "inviter_captured_at": dt.datetime.now(dt.timezone.utc)}},
                            upsert=True,
                        )
                        logger.info("Recorded dashboard inviter for guild %s.", guild.id)
                        return
            except discord.Forbidden:
                logger.warning("Cedar Cove needs View Audit Log in %s to identify who invited it.", guild.name)
                return
            except discord.HTTPException:
                logger.exception("Could not read the invite audit log for %s.", guild.name)
            if attempt + 1 < retries:
                await asyncio.sleep(2)

    async def on_ready(self):
        logger.info("Logged in as %s (ID: %s)", self.user, self.user.id)
        logger.info("Connected to %d guild(s).", len(self.guilds))
        try:
            await self._sync_dashboard_guild_cache()
        except Exception:
            logger.exception("Could not refresh the dashboard server list")
        for guild in self.guilds:
            try:
                existing = await cedar_cove_db["dashboard_guild_access"].find_one({"_id": str(guild.id)}, {"inviter_id": 1})
                if not existing or not existing.get("inviter_id"):
                    await self._capture_dashboard_inviter(guild, retries=1)
            except Exception:
                logger.exception("Could not backfill dashboard inviter for %s", guild.id)

    async def on_guild_join(self, guild):
        try:
            await cedar_cove_db["dashboard_bot_guilds"].replace_one(
                {"_id": str(guild.id)},
                {"_id": str(guild.id), "name": guild.name, "icon": guild.icon.key if guild.icon else None},
                upsert=True,
            )
            await self._capture_dashboard_inviter(guild, retries=4)
        except Exception:
            logger.exception("Could not add a server to the dashboard server list")

    async def on_guild_remove(self, guild):
        try:
            await cedar_cove_db["dashboard_bot_guilds"].delete_one({"_id": str(guild.id)})
        except Exception:
            logger.exception("Could not remove a server from the dashboard server list")


bot = MegaBot()
bot.appeal_tokens_collection = cedar_cove_db["appeal_tokens"]
bot.temp_bans_collection = cedar_cove_db["temporary_bans"]
bot.community_events_collection = cedar_cove_db["community_events"]
bot.appeal_ticket_store = tickets_store
bot.ticket_control_view_cls = TicketControlView
bot.ticket_open_view_cls = TicketOpenView
bot.ticket_select_view_cls = TicketSelectView

bot.roleplay_sessions_collection = cedar_cove_db["roleplay_sessions"]


class RoleplayJoinView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="I am in", style=discord.ButtonStyle.success, emoji="🙋", custom_id="roleplay:join")
    async def join_session(self, interaction: discord.Interaction, button: discord.ui.Button):
        collection = bot.roleplay_sessions_collection
        session = await collection.find_one({
            "_id": interaction.guild_id,
            "message_id": interaction.message.id,
            "status": "gathering",
        })
        if not session:
            await interaction.response.send_message("This roleplay session is no longer accepting players.", ephemeral=True)
            return

        await collection.update_one(
            {"_id": interaction.guild_id, "message_id": interaction.message.id, "status": "gathering"},
            {"$addToSet": {"joiners": interaction.user.id}},
        )
        updated = await collection.find_one({"_id": interaction.guild_id, "message_id": interaction.message.id})
        if not updated or updated.get("status") != "gathering":
            await interaction.response.send_message("This roleplay session has already been decided.", ephemeral=True)
            return

        count = len(updated.get("joiners", []))
        required = int(updated["required"])
        announcement_text = updated.get("announcement_text", interaction.message.content or "")
        if count >= required:
            finished = await collection.find_one_and_update(
                {"_id": interaction.guild_id, "message_id": interaction.message.id, "status": "gathering"},
                {"$set": {"status": "started", "finished_at": dt.datetime.now(dt.timezone.utc)}},
                return_document=True,
            )
            if finished:
                await interaction.message.edit(
                    content=f"{announcement_text}\n\n🎲✨ **THE ROLEPLAY SESSION IS STARTING!**\n🙋 **Players: {count}/{required}**",
                    view=None,
                )
                await interaction.response.send_message("🎲 We have enough players! The session is starting!", ephemeral=True)
                return

        await interaction.message.edit(
            content=f"{announcement_text}\n\n🙋 **Joining: {count}/{required}**",
            view=self,
        )
        await interaction.response.send_message(
            f"🙋 You're on the list! **{count}/{required}** players have joined.",
            ephemeral=True,
        )


async def expire_roleplay_signup(guild_id: int, message_id: int):
    await asyncio.sleep(300)
    collection = bot.roleplay_sessions_collection
    session = await collection.find_one_and_update(
        {"_id": guild_id, "message_id": message_id, "status": "gathering"},
        {"$set": {"status": "failed", "finished_at": dt.datetime.now(dt.timezone.utc)}},
        return_document=True,
    )
    if not session:
        return

    count = len(session.get("joiners", []))
    required = int(session.get("required", 1))
    guild = bot.get_guild(guild_id)
    channel = guild.get_channel(session.get("channel_id")) if guild else None
    if channel:
        try:
            message = await channel.fetch_message(message_id)
            announcement_text = session.get("announcement_text", message.content)
            await message.edit(
                content=f"{announcement_text}\n\n⏳ **SESSION FAILED — NOT ENOUGH PLAYERS**\n🙋 **Players: {count}/{required}**\nThe roleplay session will not start.",
                view=None,
            )
        except discord.HTTPException:
            logger.exception("Could not update expired roleplay announcement for guild %s", guild_id)


rp_group = app_commands.Group(name="rp", description="Roleplay session commands")
rp_start_group = app_commands.Group(name="start", description="Start a roleplay activity")
session_group = app_commands.Group(name="session", description="Roleplay session controls")


def roleplay_staff_check():
    async def predicate(interaction: discord.Interaction) -> bool:
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            return False
        staff_role_names = {"owner", "co-owner", "admin", "mod", "trial staff"}
        return (
            interaction.user.guild_permissions.administrator
            or interaction.user.guild_permissions.manage_events
            or any(role.name.casefold() in staff_role_names for role in interaction.user.roles)
        )
    return app_commands.check(predicate)


@rp_start_group.command(name="session", description="Announce a roleplay session and gather players")
@app_commands.describe(number="How many players are needed for the session")
@roleplay_staff_check()
async def rp_start_session(interaction: discord.Interaction, number: app_commands.Range[int, 1, 100]):
    if not interaction.guild:
        await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
        return
    collection = bot.roleplay_sessions_collection
    existing = await collection.find_one({"_id": interaction.guild_id, "status": "gathering"})
    if existing:
        await interaction.response.send_message(
            "A roleplay session is already gathering players. End it with /session end first.",
            ephemeral=True,
        )
        return

    role = discord.utils.find(
        lambda item: item.name.casefold() == "campaign/roleplay announcements",
        interaction.guild.roles,
    )
    announcement_channel = discord.utils.find(
        lambda item: item.name.casefold() in {"roleplay-announcements", "roleplay-announcement", "rp-announcements"},
        interaction.guild.text_channels,
    ) or (interaction.channel if isinstance(interaction.channel, discord.TextChannel) else None)
    if announcement_channel is None:
        await interaction.response.send_message(
            "I couldn't find a roleplay announcements channel. Please create #roleplay-announcements.",
            ephemeral=True,
        )
        return

    await interaction.response.defer(ephemeral=True, thinking=True)
    message_text = (
        f"👋✨ Hey {role.mention if role else '@Campaign/Roleplay Announcements'}! Calling all OOC and IC players!\n"
        "It’s almost time for our next roleplay session! Whether you’re hanging out OOC or already getting into character, "
        "start getting ready and gather up. Drop a reaction below so we know you're hyped, and get ready to jump into the story soon! 🎲💬"
    )
    sent = await announcement_channel.send(
        content=message_text,
        view=RoleplayJoinView(),
        allowed_mentions=discord.AllowedMentions(roles=True, users=False, everyone=False),
    )
    created_at = dt.datetime.now(dt.timezone.utc)
    await collection.replace_one(
        {"_id": interaction.guild_id},
        {
            "_id": interaction.guild_id,
            "guild_id": interaction.guild_id,
            "channel_id": announcement_channel.id,
            "message_id": sent.id,
            "required": int(number),
            "announcement_text": message_text,
            "joiners": [],
            "status": "gathering",
            "started_by": interaction.user.id,
            "created_at": created_at,
            "deadline": created_at + dt.timedelta(minutes=5),
        },
        upsert=True,
    )
    asyncio.create_task(expire_roleplay_signup(interaction.guild_id, sent.id))
    await interaction.followup.send(
        f"📣 Roleplay announcement posted in {announcement_channel.mention}. **{number}** players are needed.",
        ephemeral=True,
    )


@session_group.command(name="end", description="Check attendance and end the roleplay signup")
@roleplay_staff_check()
async def end_roleplay_session(interaction: discord.Interaction):
    if not interaction.guild:
        await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
        return
    collection = bot.roleplay_sessions_collection
    session = await collection.find_one_and_update(
        {"_id": interaction.guild_id, "status": "gathering"},
        {"$set": {"status": "checking", "ended_at": dt.datetime.now(dt.timezone.utc)}},
        return_document=True,
    )
    if not session:
        await interaction.response.send_message("There isn't an active roleplay signup right now.", ephemeral=True)
        return

    joiners = session.get("joiners", [])
    count = len(joiners)
    required = int(session.get("required", 1))
    channel = interaction.guild.get_channel(session.get("channel_id"))
    if count >= required:
        result = (
            f"🎲✨ **The roleplay session is starting!**\n"
            f"**Players:** {count}/{required}\n"
            + " ".join(f"<@{user_id}>" for user_id in joiners)
        )
        if channel:
            await channel.send(result, allowed_mentions=discord.AllowedMentions(users=False))
        await interaction.response.send_message(f"✅ Enough players joined ({count}/{required}). The session can start!", ephemeral=True)
    else:
        await collection.update_one({"_id": interaction.guild_id}, {"$set": {"status": "cancelled"}})
        result = (
            f"⏳ **Roleplay session not started.**\n"
            f"Only **{count}/{required}** players joined, so there weren't enough people."
        )
        if channel:
            await channel.send(result)
        await interaction.response.send_message(f"❌ Not enough players ({count}/{required}). The session will not start.", ephemeral=True)
    await collection.delete_one({"_id": interaction.guild_id})


rp_group.add_command(rp_start_group)
bot.tree.add_command(rp_group)
bot.tree.add_command(session_group)

from staff_dashboard import setup_staff, register_staff_routes  # noqa: E402
bot.auth_db = cedar_cove_mongo.get_default_database("authdb")
setup_staff(bot, get_store, logger)
bot.role_connections_storage = role_connections_storage

_processing_members: set[tuple[int, int]] = set()


@bot.event
async def on_interaction(interaction: discord.Interaction):
    logger.debug("Interaction received: %s", interaction.type)
    await bot.tree._from_interaction(interaction)


# ---------------------------------------------------------------------------
# Slash commands — Role Connections subsystem
# ---------------------------------------------------------------------------

# Role Connections are managed from the dashboard's Role Manager tab.

@bot.tree.error
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    command_name = interaction.command.qualified_name if interaction.command else "unknown"
    logger.error(
        "Unhandled application command error | command=%s | guild=%s | user=%s",
        command_name,
        interaction.guild_id,
        interaction.user.id if interaction.user else None,
        exc_info=(type(error), error, error.__traceback__),
    )
    message = (
        "⚠️ Something went wrong while finishing that command. "
        "If it already made the change you requested, the action may have completed."
    )
    try:
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)
    except discord.HTTPException:
        logger.warning(
            "Could not send command error notice | command=%s | interaction=%s",
            command_name,
            interaction.id,
            exc_info=True,
        )




# Security controls: channel lockdown + anti-raid
security_settings = cedar_cove_db["security_settings"]
lockdown_states = cedar_cove_db["lockdown_states"]
LOCKDOWN_PERMISSION_FIELDS = ("send_messages", "add_reactions", "send_messages_in_threads", "create_public_threads", "create_private_threads")

async def _lock_text_channel(channel, reason):
    everyone = channel.guild.default_role
    overwrite = channel.overwrites_for(everyone)
    snapshot = {field: getattr(overwrite, field) for field in LOCKDOWN_PERMISSION_FIELDS}
    await lockdown_states.update_one({"guild_id": channel.guild.id, "channel_id": channel.id},
        {"$set": {"guild_id": channel.guild.id, "channel_id": channel.id, "original": snapshot, "locked_at": time.time(), "reason": reason}}, upsert=True)
    for field in LOCKDOWN_PERMISSION_FIELDS:
        setattr(overwrite, field, False)
    await channel.set_permissions(everyone, overwrite=overwrite, reason=reason)

async def _unlock_text_channel(channel, reason):
    state = await lockdown_states.find_one({"guild_id": channel.guild.id, "channel_id": channel.id})
    if not state:
        return False
    overwrite = channel.overwrites_for(channel.guild.default_role)
    for field in LOCKDOWN_PERMISSION_FIELDS:
        setattr(overwrite, field, state.get("original", {}).get(field))
    await channel.set_permissions(channel.guild.default_role, overwrite=overwrite, reason=reason)
    await lockdown_states.delete_one({"guild_id": channel.guild.id, "channel_id": channel.id})
    return True

async def _lockdown_all(guild, reason):
    locked, failed = 0, 0
    for channel in guild.text_channels:
        try:
            await _lock_text_channel(channel, reason)
            locked += 1
        except (discord.Forbidden, discord.HTTPException):
            failed += 1
    return locked, failed

@bot.tree.command(name="lockdown", description="Lock a text channel or all text channels")
@app_commands.checks.has_permissions(manage_channels=True)
@app_commands.describe(channel="One channel to lock", all_channels="Lock every text channel")
async def lockdown_cmd(interaction: discord.Interaction, channel: Optional[discord.TextChannel] = None, all_channels: bool = False):
    if not interaction.guild:
        await interaction.response.send_message("This only works in a server.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    reason = f"Lockdown activated by {interaction.user} ({interaction.user.id})"
    if all_channels:
        locked, failed = await _lockdown_all(interaction.guild, reason)
        await interaction.followup.send(f"🔒 Lockdown enabled. Locked **{locked}** channels; **{failed}** failed.", ephemeral=True)
    elif channel:
        try:
            await _lock_text_channel(channel, reason)
            await interaction.followup.send(f"🔒 {channel.mention} is locked.", ephemeral=True)
        except discord.Forbidden:
            await interaction.followup.send("I need Manage Channels permission to lock that channel.", ephemeral=True)
    else:
        await interaction.followup.send("Choose a channel or set all_channels to true.", ephemeral=True)

@bot.tree.command(name="unlockdown", description="Restore one channel or all channels locked by Cedar Cove")
@app_commands.checks.has_permissions(manage_channels=True)
@app_commands.describe(channel="One channel to unlock; leave empty to restore all")
async def unlockdown_cmd(interaction: discord.Interaction, channel: Optional[discord.TextChannel] = None):
    if not interaction.guild:
        await interaction.response.send_message("This only works in a server.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    reason = f"Lockdown removed by {interaction.user} ({interaction.user.id})"
    if channel:
        try:
            restored = await _unlock_text_channel(channel, reason)
            await interaction.followup.send("🔓 Channel permissions restored." if restored else "That channel is not tracked as locked.", ephemeral=True)
        except discord.Forbidden:
            await interaction.followup.send("I need Manage Channels permission to unlock that channel.", ephemeral=True)
        return
    docs = await lockdown_states.find({"guild_id": interaction.guild.id}).to_list(length=500)
    restored, failed = 0, 0
    for doc in docs:
        target = interaction.guild.get_channel(doc["channel_id"])
        if target:
            try:
                restored += int(await _unlock_text_channel(target, reason))
            except (discord.Forbidden, discord.HTTPException):
                failed += 1
    await interaction.followup.send(f"🔓 Restored **{restored}** channels; **{failed}** failed.", ephemeral=True)

@bot.tree.command(name="antiraid", description="Enable or configure automatic raid detection")
@app_commands.checks.has_permissions(administrator=True)
@app_commands.describe(enabled="Turn anti-raid on or off", join_threshold="Joins in the window that trigger lockdown (2-25)", window_seconds="Detection window (10-120 seconds)")
async def antiraid_cmd(interaction: discord.Interaction, enabled: bool,
    join_threshold: app_commands.Range[int, 2, 25] = 6, window_seconds: app_commands.Range[int, 10, 120] = 20):
    if not interaction.guild:
        await interaction.response.send_message("This only works in a server.", ephemeral=True)
        return
    await security_settings.update_one({"guild_id": interaction.guild.id},
        {"$set": {"guild_id": interaction.guild.id, "antiraid.enabled": enabled,
                   "antiraid.threshold": int(join_threshold), "antiraid.window_seconds": int(window_seconds),
                   "antiraid.recent_joins": []}}, upsert=True)
    await interaction.response.send_message(
        f"🛡️ Anti-raid **{'enabled' if enabled else 'disabled'}**. Trigger: **{join_threshold} joins / {window_seconds}s**.",
        ephemeral=True)

simulate_group = app_commands.Group(name="simulate", description="Safely test server security protections")

@simulate_group.command(name="raid", description="Simulate a raid using a chosen number of join actions")
@app_commands.checks.has_permissions(administrator=True)
@app_commands.describe(join_actions="How many simulated members join during the detection window")
async def simulate_raid_cmd(
    interaction: discord.Interaction,
    join_actions: app_commands.Range[int, 1, 50] = 6,
):
    if interaction.guild is None:
        await interaction.response.send_message("This command only works in a server.", ephemeral=True)
        return
    config = await security_settings.find_one({"guild_id": interaction.guild.id}) or {}
    anti = config.get("antiraid", {})
    threshold = max(2, min(25, int(anti.get("threshold", 6))))
    window = max(10, min(120, int(anti.get("window_seconds", 20))))
    would_trigger = int(join_actions) >= threshold
    state = "enabled" if anti.get("enabled") else "disabled"
    outcome = (
        f"🚨 **Simulation result: raid threshold reached.** {join_actions} simulated joins "
        f"would trigger lockdown at {threshold} joins within {window} seconds."
        if would_trigger else
        f"🛡️ **Simulation result: threshold not reached.** {join_actions} simulated joins "
        f"are below the {threshold}-join threshold within {window} seconds."
    )
    await interaction.response.send_message(
        f"{outcome}\nAnti-raid is currently **{state}**. "
        "This is a dry run: no members were created, no channels were locked, "
        "and your anti-raid settings were not changed.",
        ephemeral=True,
    )

bot.tree.add_command(simulate_group)


async def temporary_ban_expiry_loop(client):
    while not client.is_closed():
        try:
            now = int(time.time())
            due = await client.temp_bans_collection.find(
                {"active": True, "expiresAt": {"$lte": now}}
            ).to_list(length=100)
            for item in due:
                guild = client.get_guild(int(item.get("guildId", 0)))
                if guild is None:
                    continue
                try:
                    await guild.unban(
                        discord.Object(id=int(item["memberId"])),
                        reason="Temporary Cedar Cove ban expired",
                    )
                    await client.temp_bans_collection.update_one(
                        {"_id": item["_id"], "active": True},
                        {"$set": {"active": False, "unbannedAt": now}},
                    )
                    logger.info("Expired temporary ban for %s in guild %s.", item["memberId"], guild.id)
                except discord.NotFound:
                    await client.temp_bans_collection.update_one(
                        {"_id": item["_id"], "active": True},
                        {"$set": {"active": False, "unbannedAt": now}},
                    )
                except discord.Forbidden:
                    logger.warning("Cannot expire temporary ban for %s in guild %s: missing Ban Members.", item["memberId"], guild.id)
                except discord.HTTPException:
                    logger.exception("Could not expire temporary ban for %s in guild %s.", item["memberId"], guild.id)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Temporary ban expiry loop failed.")
        await asyncio.sleep(30)

@bot.event
async def on_member_join(member: discord.Member):
    # Send a friendly Noxen introduction in the server's configured system channel.
    try:
        welcome_channel = member.guild.system_channel
        if welcome_channel and welcome_channel.permissions_for(member.guild.me).send_messages:
            welcome_embed = discord.Embed(
                title=f"Welcome to {member.guild.name}!",
                description=(
                    "Hey there! 👋 I am **Noxen**, your friendly server-management bot. "
                    "[Click here](https://webstie-pbx0.onrender.com) to open the Noxen Dashboard.\n\n"
                    "I can help your server with:\n"
                    "🛡️ **Moderation & server protection** — keep your community safe.\n"
                    "🎫 **Tickets & support** — organize member questions and reports.\n"
                    "👥 **Staff tools** — manage staff workflows and permissions.\n"
                    "🎉 **Community features** — roleplay sessions and voice channels.\n\n"
                    "**Need to see what I can do?** Run `/help` anytime to browse commands and learn how to use them.\n\n"
                    "**Server administrators:** open the Noxen Dashboard to configure your server's modules and settings."
                ),
                color=discord.Color.from_rgb(49, 116, 220),
            )
            welcome_embed.set_thumbnail(url=member.display_avatar.url)
            welcome_embed.set_footer(text="Noxen • Your community. Under control.")
            view = discord.ui.View()
            view.add_item(discord.ui.Button(
                label="Open Noxen Dashboard",
                style=discord.ButtonStyle.link,
                url="https://webstie-pbx0.onrender.com",
                emoji="⚙️",
            ))
            await welcome_channel.send(embed=welcome_embed, view=view)
    except discord.Forbidden:
        logger.info("Could not send Noxen welcome message in guild %s: missing permissions.", member.guild.id)
    except discord.HTTPException:
        logger.exception("Could not send Noxen welcome message in guild %s.", member.guild.id)
    # Anti-raid detection is configured independently for each destination server.
    try:
        config = await security_settings.find_one({"guild_id": member.guild.id}) or {}
        anti = config.get("antiraid", {})
        if anti.get("enabled"):
            now = time.time()
            window = max(10, min(120, int(anti.get("window_seconds", 20))))
            threshold = max(2, min(25, int(anti.get("threshold", 6))))
            await security_settings.update_one({"guild_id": member.guild.id},
                {"$push": {"antiraid.recent_joins": {"$each": [now], "$slice": -threshold}}}, upsert=True)
            fresh = await security_settings.find_one({"guild_id": member.guild.id}) or {}
            recent = [stamp for stamp in fresh.get("antiraid", {}).get("recent_joins", []) if now - stamp <= window]
            await security_settings.update_one({"guild_id": member.guild.id}, {"$set": {"antiraid.recent_joins": recent}}, upsert=True)
            if len(recent) >= threshold:
                await security_settings.update_one({"guild_id": member.guild.id},
                    {"$set": {"antiraid.enabled": False, "antiraid.triggered_at": now}})
                locked, failed = await _lockdown_all(member.guild, f"Anti-raid: {threshold} joins within {window}s")
                logger.warning("ANTI-RAID triggered guild=%s joins=%s locked=%s failed=%s", member.guild.id, len(recent), locked, failed)
                try:
                    if member.guild.owner:
                        await member.guild.owner.send(
                            f"🚨 Anti-raid triggered in **{member.guild.name}**: {threshold} joins in {window}s. "
                            f"Locked {locked} channels ({failed} failed). Anti-raid paused. "
                            "Review the server, run /unlockdown, then /antiraid to re-enable.")
                except discord.HTTPException:
                    pass
    except Exception:
        logger.exception("Anti-raid join processing failed for guild %s", member.guild.id)

    # Cross-server role sync: copy same-named roles from configured source
    # servers only when this member joins the destination server.
    try:
        store = getattr(bot, "staff_dashboard_store", None)
        if store is None:
            return
        dashboard_config = await store.get(str(member.guild.id), {})
        moderation = ((dashboard_config.get("modules") or {}).get("moderation") or {})
        if not moderation.get("crossServerRoleSyncEnabled"):
            return
        try:
            source_ids = json.loads(moderation.get("crossServerRoleSourceGuildIdsJson") or "[]")
        except (TypeError, ValueError):
            source_ids = []
        if not isinstance(source_ids, list):
            return

        destination_roles = {
            role.name.casefold(): role
            for role in member.guild.roles
            if not role.is_default() and not role.managed
        }
        roles_to_add = {}
        for source_id in source_ids:
            if not str(source_id).isdigit() or int(source_id) == member.guild.id:
                continue
            source_guild = bot.get_guild(int(source_id))
            if source_guild is None:
                continue
            source_member = source_guild.get_member(member.id)
            if source_member is None:
                try:
                    source_member = await source_guild.fetch_member(member.id)
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    continue
            for source_role in source_member.roles:
                if source_role.is_default() or source_role.managed:
                    continue
                target_role = destination_roles.get(source_role.name.casefold())
                if target_role and target_role.is_assignable() and target_role.id not in {r.id for r in member.roles}:
                    roles_to_add[target_role.id] = target_role

        if roles_to_add:
            await member.add_roles(*roles_to_add.values(), reason="Cross-server role sync on member join")
            logger.info("Cross-server role sync guild=%s member=%s added=%s",
                        member.guild.id, member.id, len(roles_to_add))
    except discord.Forbidden:
        logger.warning("Cross-server role sync lacks permission in guild %s", member.guild.id)
    except discord.HTTPException:
        logger.exception("Cross-server role sync failed for member %s in guild %s", member.id, member.guild.id)
    except Exception:
        logger.exception("Cross-server role sync processing failed for member %s in guild %s", member.id, member.guild.id)

# ---------------------------------------------------------------------------
# Slash commands — Ticket subsystem
# ---------------------------------------------------------------------------

@bot.tree.command(name="setup", description="Open Cedar Cove's unified server setup panel")
@app_commands.default_permissions(administrator=True)
async def setup_cmd(interaction: discord.Interaction):
    if not interaction.guild or not interaction.user.guild_permissions.administrator:
        await interaction.response.send_message("You need Administrator permission to configure this server.", ephemeral=True)
        return
    await interaction.response.send_message(
        "## Cedar Cove Setup\nChoose a section below to configure your server. All setup options are in one place.",
        view=UnifiedSetupView(interaction.user.id),
        ephemeral=True,
    )


class LoggingChannelSelect(discord.ui.ChannelSelect):
    def __init__(self):
        super().__init__(placeholder="Choose the server log channel", channel_types=[discord.ChannelType.text], min_values=1, max_values=1)

    async def callback(self, interaction: discord.Interaction):
        if not interaction.guild or not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message("Administrator permission is required.", ephemeral=True)
            return
        store = getattr(bot, "staff_dashboard_store", None)
        if store is None:
            await interaction.response.send_message("Dashboard storage isn't ready. Try again shortly.", ephemeral=True)
            return
        channel = self.values[0]
        config = await store.get(str(interaction.guild.id), {})
        config.setdefault("modules", {}).setdefault("logging", {})["channelId"] = str(channel.id)
        await store.set(str(interaction.guild.id), config)
        await interaction.response.send_message(f"Server logs will now be sent to {channel.mention}.", ephemeral=True)


class LoggingSetupView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=180)
        self.add_item(LoggingChannelSelect())


class StaffNicknameRuleModal(discord.ui.Modal, title="Staff Role Nickname"):
    prefix = discord.ui.TextInput(label="Nickname prefix", placeholder="Example: [Admin] ", required=False, max_length=20)
    suffix = discord.ui.TextInput(label="Nickname suffix", placeholder="Example: | Cedar Cove", required=False, max_length=20)

    def __init__(self, role, existing=None):
        super().__init__()
        self.role = role
        existing = existing or {}
        self.prefix.default = str(existing.get("prefix") or "")
        self.suffix.default = str(existing.get("suffix") or "")

    async def on_submit(self, interaction: discord.Interaction):
        store = getattr(bot, "role_nicknames_store", None)
        if store is None:
            return await interaction.response.send_message("Nickname storage isn't ready. Try again shortly.", ephemeral=True)
        prefix = str(self.prefix.value or "").strip()
        suffix = str(self.suffix.value or "").strip()
        if not prefix and not suffix:
            return await interaction.response.send_message("Enter a prefix, a suffix, or both.", ephemeral=True)
        rules = await store.get(str(interaction.guild.id), [])
        if not isinstance(rules, list):
            rules = []
        rules = [item for item in rules if str(item.get("roleId")) != str(self.role.id)]
        rules.append({"roleId": str(self.role.id), "roleName": self.role.name, "prefix": prefix, "suffix": suffix})
        await store.set(str(interaction.guild.id), rules)
        from staff_dashboard import _apply_role_nickname
        updated = 0
        for member in interaction.guild.members:
            if not member.bot and self.role in member.roles:
                if await _apply_role_nickname(member, rules):
                    updated += 1
        await interaction.response.send_message(
            f"Saved the {self.role.name} nickname rule. Updated {updated} member(s).",
            ephemeral=True,
        )


class StaffNicknameRoleSelect(discord.ui.RoleSelect):
    def __init__(self):
        super().__init__(placeholder="Choose the staff role for a prefix/suffix", min_values=1, max_values=1)

    async def callback(self, interaction: discord.Interaction):
        store = getattr(bot, "role_nicknames_store", None)
        rules = await store.get(str(interaction.guild.id), []) if store else []
        existing = next((item for item in rules if str(item.get("roleId")) == str(self.values[0].id)), {})
        await interaction.response.send_modal(StaffNicknameRuleModal(self.values[0], existing))


class StaffNicknameSetupView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=180)
        self.add_item(StaffNicknameRoleSelect())


class StaffRosterSettingsModal(discord.ui.Modal, title="Staff Roster Display"):
    style = discord.ui.TextInput(
        label="Name style (prefix or display_name)",
        default="prefix",
        required=True,
        max_length=20,
    )
    prefix = discord.ui.TextInput(
        label="Roster prefix template",
        placeholder="Example: [{role_name}]",
        default="[role_{role_name}]",
        required=False,
        max_length=80,
    )

    def __init__(self, style="prefix", prefix="[role_{role_name}]"):
        super().__init__()
        self.style.default = style
        self.prefix.default = prefix

    async def on_submit(self, interaction: discord.Interaction):
        style = str(self.style.value or "").strip().lower()
        if style not in {"prefix", "display_name"}:
            return await interaction.response.send_message("Name style must be 'prefix' or 'display_name'.", ephemeral=True)
        store = getattr(bot, "staff_dashboard_store", None)
        if store is None:
            return await interaction.response.send_message("Staff settings storage isn't ready.", ephemeral=True)
        config = await store.get(str(interaction.guild.id), {})
        modules = config.setdefault("modules", {})
        settings = modules.setdefault("staff_actions", {})
        settings["staffRosterNameStyle"] = style
        settings["staffRosterPrefix"] = str(self.prefix.value or "[role_{role_name}]").strip()[:80]
        modules["staff_actions"] = settings
        config["modules"] = modules
        await store.set(str(interaction.guild.id), config)
        from staff_dashboard import _update_staff_ladder_post
        await _update_staff_ladder_post(interaction.guild)
        await interaction.response.send_message("Saved the staff roster display settings and refreshed the roster message.", ephemeral=True)


class StaffRosterChannelSelect(discord.ui.ChannelSelect):
    def __init__(self):
        super().__init__(placeholder="Choose the staff roster announcement channel", channel_types=[discord.ChannelType.text], min_values=1, max_values=1)

    async def callback(self, interaction: discord.Interaction):
        store = getattr(bot, "staff_dashboard_store", None)
        if store is None:
            return await interaction.response.send_message("Staff settings storage isn't ready.", ephemeral=True)
        channel = self.values[0]
        config = await store.get(str(interaction.guild.id), {})
        modules = config.setdefault("modules", {})
        settings = modules.setdefault("staff_actions", {})
        settings["staffLadderAnnouncementChannelId"] = str(channel.id)
        modules["staff_actions"] = settings
        config["modules"] = modules
        await store.set(str(interaction.guild.id), config)
        from staff_dashboard import _update_staff_ladder_post
        await _update_staff_ladder_post(interaction.guild)
        await interaction.response.send_message(
            f"Saved {channel.mention} as the staff roster channel. Now set the roster display:",
            view=StaffRosterDisplayView(),
            ephemeral=True,
        )


class StaffRosterDisplayView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=180)

    @discord.ui.button(label="Configure roster display", style=discord.ButtonStyle.primary)
    async def configure(self, interaction: discord.Interaction, button: discord.ui.Button):
        store = getattr(bot, "staff_dashboard_store", None)
        config = await store.get(str(interaction.guild.id), {}) if store else {}
        settings = (((config.get("modules") or {}).get("staff_actions") or {}))
        await interaction.response.send_modal(StaffRosterSettingsModal(
            str(settings.get("staffRosterNameStyle") or "prefix"),
            str(settings.get("staffRosterPrefix") or "[role_{role_name}]"),
        ))


class StaffSetupHubView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=240)

    @discord.ui.button(label="Connected Server Role Sync", emoji="🔗", style=discord.ButtonStyle.secondary, row=0)
    async def global_sync(self, interaction: discord.Interaction, button: discord.ui.Button):
        from global_staff_roles import open_global_staff_setup
        await open_global_staff_setup(interaction, cedar_cove_db, bot)

    @discord.ui.button(label="Staff Prefix & Suffix", emoji="🏷️", style=discord.ButtonStyle.primary, row=0)
    async def nicknames(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_message(
            "Choose a staff role, then enter the nickname prefix and/or suffix. Existing members with that role will be updated.",
            view=StaffNicknameSetupView(),
            ephemeral=True,
        )

    @discord.ui.button(label="Staff Ladder Announcement", emoji="📣", style=discord.ButtonStyle.primary, row=1)
    async def roster(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_message(
            "Choose the channel for the staff roster announcement:",
            view=StaffRosterChannelView(),
            ephemeral=True,
        )


class StaffRosterChannelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=180)
        self.add_item(StaffRosterChannelSelect())


class UnifiedSetupView(discord.ui.View):
    def __init__(self, author_id: int):
        super().__init__(timeout=300)
        self.author_id = author_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("This setup panel belongs to another administrator.", ephemeral=True)
            return False
        if not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message("Administrator permission is required.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Tickets", emoji="🎫", style=discord.ButtonStyle.primary, row=0)
    async def tickets(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_message("Choose the ticket panel type:", view=SetupChoiceView(self.author_id), ephemeral=True)

    @discord.ui.button(label="Server Logs", emoji="📋", style=discord.ButtonStyle.primary, row=0)
    async def logs(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_message("Choose the channel where server logs should be sent:", view=LoggingSetupView(), ephemeral=True)

    @discord.ui.button(label="Reports", emoji="🚩", style=discord.ButtonStyle.primary, row=0)
    async def reports(self, interaction: discord.Interaction, button: discord.ui.Button):
        cog = bot.get_cog("ReportCog")
        if cog is None:
            await interaction.response.send_message("The report system isn't loaded yet.", ephemeral=True)
            return
        await cog.open_setup(interaction)

    @discord.ui.button(label="Staff Management", emoji="🛡️", style=discord.ButtonStyle.secondary, row=1)
    async def staff(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_message(
            "## Staff Management Setup\nChoose what you want to configure:",
            view=StaffSetupHubView(),
            ephemeral=True,
        )

    @discord.ui.button(label="Verification", emoji="✅", style=discord.ButtonStyle.secondary, row=1)
    async def verification(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_message("Verification settings are available in the staff dashboard's Verification section.", ephemeral=True)

    @discord.ui.button(label="Community Events", emoji="📅", style=discord.ButtonStyle.secondary, row=1)
    async def events(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_message("Community event creation and management are available with the event commands.", ephemeral=True)

    @discord.ui.button(label="Giveaways", emoji="🎉", style=discord.ButtonStyle.secondary, row=2)
    async def giveaways(self, interaction: discord.Interaction, button: discord.ui.Button):
        view = getattr(bot, "giveaway_setup_view", None)
        if view is None:
            await interaction.response.send_message("Giveaway settings aren't ready yet. Try again shortly.", ephemeral=True)
            return
        await interaction.response.send_message(
            "## Giveaway Settings\\nChoose how long new giveaways should stay open before the bot randomly selects a winner.",
            view=view,
            ephemeral=True,
        )

    @discord.ui.button(label="Self Roles", emoji="🎭", style=discord.ButtonStyle.secondary, row=2)
    async def self_roles(self, interaction: discord.Interaction, button: discord.ui.Button):
        from self_roles import open_self_role_setup
        collection = getattr(bot, "self_role_panels_collection", None)
        if collection is None:
            await interaction.response.send_message("Self-role storage isn't ready. Try again shortly.", ephemeral=True)
            return
        await open_self_role_setup(interaction, bot, collection)


@bot.tree.command(name="claim", description="Claim this ticket")
async def claim_cmd(interaction: discord.Interaction):
    await handle_claim(interaction)


@bot.tree.command(name="unclaim", description="Release your claim on this ticket")
async def unclaim_cmd(interaction: discord.Interaction):
    await handle_unclaim(interaction)


@bot.tree.command(name="close", description="Close this ticket")
async def close_cmd(interaction: discord.Interaction):
    if not interaction.guild or not await get_ticket_record(interaction.channel.id):
        await interaction.response.send_message("This isn't a ticket channel.", ephemeral=True)
        return
    await interaction.response.send_modal(TicketCloseReasonModal())


@bot.tree.command(name="reopen", description="Reopen this ticket")
async def reopen_cmd(interaction: discord.Interaction):
    await handle_reopen(interaction)


@bot.tree.command(name="transfer", description="Transfer this ticket to another support member")
@app_commands.describe(user="The support member to transfer this ticket to")
async def transfer_cmd(interaction: discord.Interaction, user: discord.Member):
    await handle_transfer(interaction, user)


@bot.tree.command(name="requestclose", description="Ask the ticket opener to confirm closing this ticket")
async def requestclose_cmd(interaction: discord.Interaction):
    await handle_request_close(interaction)


@bot.tree.command(name="add", description="Add any user to this ticket")
@app_commands.describe(user="The user to add to this ticket")
async def add_cmd(interaction: discord.Interaction, user: discord.Member):
    await handle_add_user(interaction, user)


@bot.tree.command(name="remove", description="Remove a user from this ticket")
@app_commands.describe(user="The user to remove from this ticket")
async def remove_cmd(interaction: discord.Interaction, user: discord.Member):
    await handle_remove_user(interaction, user)




# ---------------------------------------------------------------------------
# Events — Role Connections subsystem (auto role sync on member update)


# ---------------------------------------------------------------------------
# Slash commands — Voice (Cedar Cove) subsystem
# ---------------------------------------------------------------------------

voice_group = app_commands.Group(
    name="vc",
    description="Manage your temporary voice channel"
)


@voice_group.command(
    name="panel",
    description="Post the temporary voice channel control panel"
)
async def vc_panel(interaction: discord.Interaction):

    if not isinstance(interaction.channel, discord.VoiceChannel):
        await interaction.response.send_message(
            "This command only works inside a voice channel's text chat.",
            ephemeral=True
        )
        return

    await interaction.response.send_message(
        embed=build_panel_embed(),
        view=VoicePanelView()
    )


bot.tree.add_command(voice_group)

@bot.tree.command(
    name="tempchannel",
    description="Setup a Join to Create voice channel"
)
@app_commands.checks.has_permissions(
    administrator=True
)
@app_commands.describe(name="Name for the Join to Create channel")
async def tempchannel_setup(
    interaction: discord.Interaction,
    name: str = "➕️ Create Channel"
):
    category = interaction.channel.category if interaction.channel else None

    try:
        creator_channel = await interaction.guild.create_voice_channel(
            name=name,
            category=category,
            reason="Join to Create setup"
        )
    except discord.Forbidden:
        await interaction.response.send_message(
            "I don't have permission to create voice channels here.",
            ephemeral=True
        )
        return

    await vc_guild_configs.update_one(
        {"_id": interaction.guild.id},
        {"$set": {"create_channel": creator_channel.id}},
        upsert=True
    )

    await interaction.response.send_message(
        f"✅ Created {creator_channel.mention} — joining it will create your own "
        f"temporary voice channel. Run `/vc panel` to post the control panel.",
        ephemeral=True
    )


@tempchannel_setup.error
async def tempchannel_setup_error(
    interaction: discord.Interaction,
    error
):
    if isinstance(error, app_commands.errors.MissingPermissions):
        await interaction.response.send_message(
            "You need Administrator permissions to use this command.",
            ephemeral=True
        )


@bot.tree.command(
    name="setuplobby",
    description="Setup the voice lobby system"
)
@app_commands.checks.has_permissions(
    administrator=True
)
async def setuplobby(
    interaction: discord.Interaction
):

    embed = discord.Embed(
        title="Voice Control",
        description=(
            "Select your settings below:\n\n"
            "🎧 First dropdown: Lobby voice channel\n"
            "🔊 Second dropdown: Channels users can be moved to\n\n"
            "Press Save when finished."
        ),
        color=discord.Color.blue()
    )

    view = LobbySetupView()

    await interaction.response.send_message(
        embed=embed,
        view=view,
        ephemeral=True
    )


@setuplobby.error
async def setuplobby_error(
    interaction: discord.Interaction,
    error
):

    if isinstance(
        error,
        app_commands.errors.MissingPermissions
    ):

        await interaction.response.send_message(
            "You need Administrator permissions to use this command.",
            ephemeral=True
        )

# ---------------------------------------------------------------------------

@bot.event
async def on_member_update(before: discord.Member, after: discord.Member):
    if before.roles == after.roles:
        return

    guild = after.guild

    try:
        settings = await role_connections_storage.get_settings(guild.id)
        if not settings.get("enabled", True):
            return

        connections = await role_connections_storage.get_connections(guild.id)
        if not connections:
            return
    except Exception:
        logger.exception("Failed to load storage while handling on_member_update")
        return

    key = (guild.id, after.id)
    if key in _processing_members:
        return
    _processing_members.add(key)

    try:
        before_role_ids = {r.id for r in before.roles}
        after_role_ids = {r.id for r in after.roles}

        before_targets = compute_role_target_states(connections, before_role_ids)
        after_targets = compute_role_target_states(connections, after_role_ids)

        all_role_ids = set(before_targets) | set(after_targets)
        roles_to_add = {
            rid for rid in all_role_ids
            if after_targets.get(rid, False) and not before_targets.get(rid, False)
        }
        roles_to_remove = {
            rid for rid in all_role_ids
            if before_targets.get(rid, False) and not after_targets.get(rid, False)
        }

        add_role_objs = [guild.get_role(rid) for rid in roles_to_add]
        add_role_objs = [r for r in add_role_objs if r is not None and r not in after.roles]

        remove_role_objs = [guild.get_role(rid) for rid in roles_to_remove]
        remove_role_objs = [r for r in remove_role_objs if r is not None and r in after.roles]

        if add_role_objs:
            try:
                await after.add_roles(*add_role_objs, reason="Role Connections: condition met")
                logger.log(
                    ROLE_SYNC_LOG_LEVEL,
                    "Added roles %s to %s in guild %s",
                    [r.name for r in add_role_objs], after, guild.id,
                )
            except discord.Forbidden:
                logger.warning(
                    "Missing permissions to add roles for %s in guild %s. "
                    "Ensure the bot's role is above the connected roles.", after, guild.id,
                )
            except discord.HTTPException:
                logger.exception("Failed to add roles for %s in guild %s", after, guild.id)

        if remove_role_objs:
            try:
                await after.remove_roles(*remove_role_objs, reason="Role Connections: condition no longer met")
                logger.log(
                    ROLE_SYNC_LOG_LEVEL,
                    "Removed roles %s from %s in guild %s",
                    [r.name for r in remove_role_objs], after, guild.id,
                )
            except discord.Forbidden:
                logger.warning(
                    "Missing permissions to remove roles for %s in guild %s. "
                    "Ensure the bot's role is above the connected roles.", after, guild.id,
                )
            except discord.HTTPException:
                logger.exception("Failed to remove roles for %s in guild %s", after, guild.id)

        try:
            await sync_cross_server_roles(guild, after, add_role_objs, remove_role_objs)
        except Exception:
            logger.exception("Failed to sync cross-server roles for %s from guild %s", after, guild.id)

    finally:
        _processing_members.discard(key)


async def sync_cross_server_roles(guild: discord.Guild, member: discord.Member,
                                   added_role_objs: list, removed_role_objs: list):
    if not added_role_objs and not removed_role_objs:
        return

    links = await role_connections_storage.get_guild_links(guild.id)
    if not links:
        return

    for link in links:
        if not link.get("enabled", True):
            continue
        other_guild_id = link["guild_b_id"] if link["guild_a_id"] == guild.id else link["guild_a_id"]
        other_guild = bot.get_guild(other_guild_id)
        if not other_guild:
            continue

        other_member = other_guild.get_member(member.id)
        if other_member is None:
            try:
                other_member = await other_guild.fetch_member(member.id)
            except discord.NotFound:
                continue
            except discord.HTTPException:
                logger.exception("Failed to fetch member %s in linked guild %s", member.id, other_guild.id)
                continue

        other_roles_by_name = {r.name.lower(): r for r in other_guild.roles}
        member_role_names = {r.name.lower() for r in other_member.roles}

        to_add = []
        for r in added_role_objs:
            match = other_roles_by_name.get(r.name.lower())
            if match and match.name.lower() not in member_role_names:
                to_add.append(match)

        to_remove = []
        for r in removed_role_objs:
            match = other_roles_by_name.get(r.name.lower())
            if match and match.name.lower() in member_role_names:
                to_remove.append(match)

        if to_add:
            try:
                await other_member.add_roles(*to_add, reason=f"Cross-server sync from {guild.name}")
                logger.log(
                    ROLE_SYNC_LOG_LEVEL,
                    "Cross-server: added roles %s to %s in guild %s (synced from %s)",
                    [r.name for r in to_add], other_member, other_guild.id, guild.id,
                )
            except discord.Forbidden:
                logger.warning(
                    "Missing permissions for cross-server role add in guild %s. "
                    "Ensure the bot's role is above the synced roles there.", other_guild.id,
                )
            except discord.HTTPException:
                logger.exception("Failed cross-server role add in guild %s", other_guild.id)

        if to_remove:
            try:
                await other_member.remove_roles(*to_remove, reason=f"Cross-server sync from {guild.name}")
                logger.log(
                    ROLE_SYNC_LOG_LEVEL,
                    "Cross-server: removed roles %s from %s in guild %s (synced from %s)",
                    [r.name for r in to_remove], other_member, other_guild.id, guild.id,
                )
            except discord.Forbidden:
                logger.warning(
                    "Missing permissions for cross-server role removal in guild %s. "
                    "Ensure the bot's role is above the synced roles there.", other_guild.id,
                )
            except discord.HTTPException:
                logger.exception("Failed cross-server role removal in guild %s", other_guild.id)




# ---------------------------------------------------------------------------
# Global error logging (catches anything not handled by a more specific
# handler above, e.g. errors raised inside on_member_update)
# ---------------------------------------------------------------------------

@bot.event
async def on_error(event_method, *args, **kwargs):
    logger.exception("Unhandled exception in event: %s", event_method)




# ---------------------------------------------------------------------------
# Events — Voice (Cedar Cove) subsystem (Join to Create / Lobby routing)
# ---------------------------------------------------------------------------

@bot.event
async def on_voice_state_update(
    member,
    before,
    after
):

    # --- Handle leaving a tracked temp channel: cleanup + ownership transfer ---
    if before.channel and (not after.channel or after.channel.id != before.channel.id):

        doc = await temp_channels.find_one(
            {
                "channel_id": before.channel.id
            }
        )

        if doc:

            await temp_channels.update_one(
                {"channel_id": before.channel.id},
                {"$pull": {"join_order": member.id}}
            )

            remaining = [m for m in before.channel.members if not m.bot]

            if len(remaining) == 0:

                try:
                    await before.channel.delete(
                        reason="Temporary room empty"
                    )
                except discord.HTTPException:
                    pass

                await temp_channels.delete_one(
                    {"channel_id": before.channel.id}
                )

            elif doc.get("owner") == member.id:

                refreshed = await temp_channels.find_one(
                    {"channel_id": before.channel.id}
                )
                join_order = refreshed.get("join_order", []) if refreshed else []

                next_owner_id = next(
                    (uid for uid in join_order if any(m.id == uid for m in remaining)),
                    None
                )

                if next_owner_id is None:
                    next_owner_id = remaining[0].id

                next_owner = discord.utils.get(remaining, id=next_owner_id)

                if next_owner:
                    await claim_channel(before.channel, next_owner)

    if after.channel is None:
        return

    config = await vc_guild_configs.find_one(
        {
            "_id": member.guild.id
        }
    )

    # --- Join to Create: joining the designated channel spins up a new room ---
    if config and after.channel.id == config.get("create_channel"):

        category = after.channel.category

        try:
            new_channel = await member.guild.create_voice_channel(
                name=f"{member.display_name}'s Channel",
                category=category,
                reason="Join to Create"
            )
        except (discord.Forbidden, discord.HTTPException):
            return

        await temp_channels.insert_one(
            {
                "channel_id": new_channel.id,
                "guild_id": member.guild.id,
                "owner": member.id,
                "join_order": [member.id],
                "trusted": [],
                "blocked": [],
                "locked": False,
                "waiting_room": False,
                "chat_locked": False
            }
        )

        try:
            await new_channel.set_permissions(
                member.guild.me,
                view_channel=True,
                connect=True,
                speak=True,
                manage_channels=True,
                manage_roles=True,
                move_members=True,
                create_instant_invite=True,
                reason="Bot control permissions"
            )
        except discord.HTTPException:
            pass

        try:
            await new_channel.set_permissions(
                member,
                connect=True,
                manage_channels=True,
                move_members=True,
                reason="Channel owner"
            )
        except discord.HTTPException:
            pass

        try:
            await member.move_to(
                new_channel,
                reason="Join to Create"
            )
        except discord.HTTPException:
            pass

        try:
            await new_channel.send(
                embed=build_panel_embed(),
                view=VoicePanelView()
            )
        except discord.HTTPException:
            pass

        return

    # --- Track join order for any tracked temp channel ---
    joined_doc = await temp_channels.find_one(
        {"channel_id": after.channel.id}
    )

    if joined_doc:
        await temp_channels.update_one(
            {"channel_id": after.channel.id},
            {"$addToSet": {"join_order": member.id}}
        )

    if not config:
        return

    if after.channel.id != config.get(
        "lobby_channel"
    ):
        return

    destination_channels = config.get(
        "destination_channels",
        []
    )

    for channel_id in destination_channels:

        channel = member.guild.get_channel(
            channel_id
        )

        if channel:

            if (
                channel.user_limit == 0
                or len(channel.members) < channel.user_limit
            ):

                await member.move_to(
                    channel,
                    reason="Lobby routing"
                )

                return

    # Create a temporary channel if all channels are full

    category = after.channel.category

    try:
        new_channel = await member.guild.create_voice_channel(
            name=f"{member.display_name}'s Room",
            category=category,
            reason="Lobby system created room"
        )

    except discord.Forbidden:
        return

    except discord.HTTPException:
        return

    await temp_channels.insert_one(
        {
            "channel_id": new_channel.id,
            "guild_id": member.guild.id,
            "owner": member.id,
            "join_order": [member.id],
            "trusted": [],
            "blocked": [],
            "locked": False,
            "waiting_room": False,
            "chat_locked": False
        }
    )

    try:
        await new_channel.set_permissions(
            member.guild.me,
            view_channel=True,
            connect=True,
            speak=True,
            manage_channels=True,
            manage_roles=True,
            move_members=True,
            create_instant_invite=True,
            reason="Bot control permissions"
        )
    except discord.HTTPException:
        pass

    try:
        await new_channel.set_permissions(
            member,
            connect=True,
            manage_channels=True,
            move_members=True,
            reason="Channel owner"
        )
    except discord.HTTPException:
        pass

    await member.move_to(
        new_channel,
        reason="Created temporary lobby room"
    )

    try:
        await new_channel.send(
            embed=build_panel_embed(),
            view=VoicePanelView()
        )
    except discord.HTTPException:
        pass

# ---------------------------------------------------------------------------
# Cedar Cove relationships — marriage and children
# ---------------------------------------------------------------------------

relationships = cedar_cove_db["relationships"]


class WeddingCeremonyView(discord.ui.View):
    def __init__(self, guild_id: int, user_ids: list[int], user_names: list[str], ceremony_id):
        super().__init__(timeout=1200)
        self.guild_id = guild_id
        self.user_ids = user_ids
        self.user_names = user_names
        self.ceremony_id = ceremony_id
        self.stage = 0
        self.accepted = set()
        self.finished = False
        self._build_controls()

    def _script(self):
        first, second = self.user_names
        scripts = [
            (
                "The Wedding Begins",
                f"Dearly beloved, friends, and family, we are gathered here today to witness and celebrate the marriage of **{first}** and **{second}**. Today marks the beginning of a new chapter in their lives, as they promise to stand beside one another through every moment.",
            ),
            (
                "Words About Marriage",
                "Marriage is more than a promise. It is a commitment to care for one another, to listen, to forgive, and to grow together. It means choosing each other not only on the easy days, but also when life becomes difficult.",
            ),
            (
                "Declaration of Intent",
                f"**{first}**, do you come here freely and willingly to take **{second}** as your spouse? Do you promise to love them, respect them, support them, and remain faithful to them?\n\n**{second}**, do you come here freely and willingly to take **{first}** as your spouse, and make the same promises?",
            ),
            (
                "Personal Vows",
                f"We now come to the personal vows. **{first}** and **{second}**, this is your chance to share promises in your own words. You may each send your personal vows in the chat before continuing. These words are yours to make this moment personal.",
            ),
            (
                "The Traditional Vows",
                f"**{first}**, do you take **{second}** to be your spouse, to have and to hold, to love and to cherish, through happiness and hardship, in sickness and in health, for as long as you both shall live?\n\n**{second}**, do you take **{first}** to be your spouse, to have and to hold, to love and to cherish, through happiness and hardship, in sickness and in health, for as long as you both shall live?",
            ),
            (
                "The Ring Exchange",
                "May these rings represent the promises you have made today. Let them serve as a reminder of your love, trust, and commitment to one another. Though a ring is small, the promise it represents is something you carry with you every day.",
            ),
            (
                "A Blessing for the Couple",
                "May your marriage be filled with patience, laughter, understanding, and countless memories. May you support one another's dreams, find comfort in one another, and continue to choose each other every day.",
            ),
            (
                "The Pronouncement",
                f"By the promises you have made and the commitment you have shared before everyone gathered here, I now pronounce **{first}** and **{second}** married!",
            ),
            (
                "You May Kiss",
                "You may now seal your marriage with a kiss!",
            ),
            (
                "Introducing the Newlyweds",
                f"Everyone, please join me in congratulating the newlyweds, **{first}** and **{second}**! May their life together be filled with happiness, laughter, and endless love. 💍",
            ),
        ]
        return scripts[self.stage]

    def _build_controls(self):
        self.clear_items()
        if self.finished:
            return
        if self.stage in (2, 4):
            button = discord.ui.Button(
                label="I do",
                style=discord.ButtonStyle.success,
                emoji="💍",
                custom_id=f"wedding:{self.ceremony_id}:{self.stage}:ido",
            )

            async def accept(interaction: discord.Interaction):
                if interaction.user.id not in self.user_ids:
                    await interaction.response.send_message("Only the two people getting married can give their answer.", ephemeral=True)
                    return
                if interaction.user.id in self.accepted:
                    await interaction.response.send_message("Your answer has already been recorded for this part of the ceremony.", ephemeral=True)
                    return
                self.accepted.add(interaction.user.id)
                if len(self.accepted) < 2:
                    await interaction.response.edit_message(
                        embed=self.make_embed(),
                        view=self,
                    )
                    return
                self.accepted.clear()
                self.stage += 1
                await self._advance(interaction)

            button.callback = accept
            self.add_item(button)
        else:
            button = discord.ui.Button(
                label="Continue",
                style=discord.ButtonStyle.primary,
                emoji="➡️",
                custom_id=f"wedding:{self.ceremony_id}:{self.stage}:continue",
            )

            async def continue_ceremony(interaction: discord.Interaction):
                if interaction.user.id not in self.user_ids:
                    await interaction.response.send_message("Only the two people getting married can guide this ceremony.", ephemeral=True)
                    return
                self.stage += 1
                await self._advance(interaction)

            button.callback = continue_ceremony
            self.add_item(button)

    def make_embed(self):
        title, script = self._script()
        embed = discord.Embed(
            title=f"💍 {title}",
            description=script,
            color=discord.Color.from_rgb(49, 116, 220),
        )
        embed.add_field(
            name="The couple",
            value=f"<@{self.user_ids[0]}>  &  <@{self.user_ids[1]}>",
            inline=False,
        )
        if self.stage in (2, 4):
            answered = [f"<@{user_id}>" for user_id in self.user_ids if user_id in self.accepted]
            status = ", ".join(answered) if answered else "Waiting for both answers"
            embed.add_field(name="I do confirmations", value=status, inline=False)
            embed.set_footer(text="Both people must press I do before the ceremony can continue.")
        elif self.stage == 3:
            embed.set_footer(text="Share your personal vows in the chat, then continue when you're ready.")
        elif self.stage < 9:
            embed.set_footer(text="The officiant will guide you through each part of the ceremony.")
        return embed

    async def _advance(self, interaction: discord.Interaction):
        if self.stage == 7:
            result = await relationships.update_one(
                {"_id": self.ceremony_id, "status": "ceremony"},
                {"$set": {
                    "status": "married",
                    "married_at": discord.utils.utcnow(),
                }},
            )
            if not result.modified_count:
                self.finished = True
                await interaction.response.edit_message(
                    content="This wedding ceremony is no longer active.",
                    embed=None,
                    view=None,
                )
                return
        if self.stage >= 9:
            await relationships.update_one(
                {"_id": self.ceremony_id, "status": "married"},
                {"$set": {"ceremony_completed_at": discord.utils.utcnow()}},
            )
            self.finished = True
            self.stop()
            await interaction.response.edit_message(embed=self.make_embed(), view=None)
            return
        self._build_controls()
        await interaction.response.edit_message(embed=self.make_embed(), view=self)

    async def on_timeout(self):
        if self.finished:
            return
        self.finished = True
        await relationships.update_one(
            {"_id": self.ceremony_id, "status": "ceremony"},
            {"$set": {"status": "cancelled", "cancelled_at": discord.utils.utcnow(), "cancel_reason": "ceremony_timed_out"}},
        )


@bot.tree.command(name="marry", description="Begin a wedding ceremony with another member.")
@app_commands.describe(partner="The member you want to marry")
async def marry_cmd(interaction: discord.Interaction, partner: discord.Member):
    if not interaction.guild:
        await interaction.response.send_message("Use this command inside a server.", ephemeral=True)
        return
    if partner.bot:
        await interaction.response.send_message("Bots can't get married.", ephemeral=True)
        return
    if partner.id == interaction.user.id:
        await interaction.response.send_message("You can't marry yourself.", ephemeral=True)
        return

    existing = await relationships.find_one({
        "guild_id": interaction.guild.id,
        "status": {"$in": ["married", "ceremony"]},
        "user_ids": {"$in": [interaction.user.id, partner.id]},
    })
    if existing:
        if interaction.user.id in existing.get("user_ids", []):
            await interaction.response.send_message("You're already married or taking part in a wedding ceremony.", ephemeral=True)
        else:
            await interaction.response.send_message(f"{partner.mention} is already married or taking part in a wedding ceremony.", ephemeral=True)
        return

    doc = {
        "guild_id": interaction.guild.id,
        "user_ids": [interaction.user.id, partner.id],
        "user_names": [interaction.user.display_name, partner.display_name],
        "status": "ceremony",
        "ceremony_started_at": discord.utils.utcnow(),
        "children": [],
    }
    inserted = await relationships.insert_one(doc)
    view = WeddingCeremonyView(
        interaction.guild.id,
        [interaction.user.id, partner.id],
        [interaction.user.display_name, partner.display_name],
        inserted.inserted_id,
    )
    await interaction.response.send_message(
        content=f"💍 **A wedding ceremony is beginning!** {interaction.user.mention} and {partner.mention}, the officiant is ready.",
        embed=view.make_embed(),
        view=view,
        allowed_mentions=discord.AllowedMentions(users=True),
    )


@bot.tree.command(name="couples", description="List the married couples in this server.")
async def couples_cmd(interaction: discord.Interaction):
    if not interaction.guild:
        await interaction.response.send_message("Use this command inside a server.", ephemeral=True)
        return
    couples = await relationships.find({
        "guild_id": interaction.guild.id,
        "status": "married",
    }).sort("married_at", 1).to_list(length=50)
    if not couples:
        await interaction.response.send_message("There aren't any married couples in this server yet.", ephemeral=True)
        return

    lines = []
    for couple in couples[:25]:
        ids = couple.get("user_ids", [])
        if len(ids) != 2:
            continue
        line = f"💍 <@{ids[0]}> + <@{ids[1]}>"
        children = couple.get("children", [])
        if children:
            names = ", ".join(str(name) for name in children[:5])
            line += f"\n   Children: {names}"
            if len(children) > 5:
                line += f" (+{len(children) - 5} more)"
        lines.append(line)

    if not lines:
        await interaction.response.send_message("There aren't any valid married couples in this server yet.", ephemeral=True)
        return
    embed = discord.Embed(
        title=f"Married Couples · {interaction.guild.name}",
        description="\n\n".join(lines),
        color=discord.Color.from_rgb(49, 116, 220),
    )
    if len(couples) > 25:
        embed.set_footer(text=f"Showing 25 of {len(couples)} couples.")
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="children", description="Add a child to your marriage.")
@app_commands.describe(name="The child's name")
async def children_cmd(interaction: discord.Interaction, name: app_commands.Range[str, 1, 80]):
    if not interaction.guild:
        await interaction.response.send_message("Use this command inside a server.", ephemeral=True)
        return
    child_name = name.strip()
    if not child_name:
        await interaction.response.send_message("Enter a name for the child.", ephemeral=True)
        return
    couple = await relationships.find_one({
        "guild_id": interaction.guild.id,
        "status": "married",
        "user_ids": interaction.user.id,
    })
    if not couple:
        await interaction.response.send_message("You need to be married to add a child. Complete /marry first.", ephemeral=True)
        return
    existing_names = couple.get("children", [])
    if any(str(value).casefold() == child_name.casefold() for value in existing_names):
        await interaction.response.send_message(f"**{child_name}** is already listed as one of your children.", ephemeral=True)
        return
    await relationships.update_one(
        {"_id": couple["_id"]},
        {"$push": {"children": child_name}},
    )
    await interaction.response.send_message(
        f"👨‍👩‍👧 **{child_name}** has been added to your family!",
        allowed_mentions=discord.AllowedMentions.none(),
    )


@bot.tree.command(name="divorce", description="End your current marriage.")
async def divorce_cmd(interaction: discord.Interaction):
    if not interaction.guild:
        await interaction.response.send_message("Use this command inside a server.", ephemeral=True)
        return
    couple = await relationships.find_one({
        "guild_id": interaction.guild.id,
        "status": "married",
        "user_ids": interaction.user.id,
    })
    if not couple:
        await interaction.response.send_message("You're not currently married.", ephemeral=True)
        return

    await relationships.update_one(
        {"_id": couple["_id"], "status": "married"},
        {"$set": {"status": "divorced", "divorced_at": discord.utils.utcnow(), "divorced_by": interaction.user.id}},
    )
    ids = couple.get("user_ids", [])
    partner_id = next((user_id for user_id in ids if user_id != interaction.user.id), None)
    partner_text = f" and <@{partner_id}>" if partner_id else ""
    await interaction.response.send_message(
        f"💔 {interaction.user.mention}{partner_text} are no longer married. "
        "The family record and children list have been kept."
    )


# ---------------------------------------------------------------------------
# Slash commands — Help
# ---------------------------------------------------------------------------

@bot.tree.command(name="help", description="Learn how to use Noxen and browse its commands.")
async def noxen_help(interaction: discord.Interaction):
    embed = discord.Embed(
        title="Noxen Help Center",
        description=(
            "Your community. Under control.\n"
            "Noxen helps manage your server, keep members safe, handle support, "
            "and run community activities.\n\n"
            "**Getting started**\n"
            "Server owners and administrators: invite Noxen with the permissions "
            "it needs, open your Noxen dashboard, choose your server, and configure "
            "the modules you want to use. You do not need to enable every feature.\n"
            "Members: use the commands below or the buttons on your server's panels."
        ),
        color=discord.Color.from_rgb(49, 116, 220),
    )
    embed.add_field(
        name="🛡️ Moderation",
        value=(
            "**/moderation ban** — Ban a member permanently or for a duration.\n"
            "**/moderation kick** — Remove a member from the server.\n"
            "**/moderation warn** — Record a warning for a member.\n"
            "**/moderation mute** — Timeout a member for a duration.\n"
            "**/moderation unmute** — Remove a member's timeout."
        ),
        inline=False,
    )
    embed.add_field(
        name="👥 Staff management",
        value=(
            "**/staff promote** — Move a staff member up one configured rank.\n"
            "**/staff demote** — Move a staff member down one configured rank.\n"
            "**/staff action** — Promote, demote, warn, strike, or suspend staff.\n"
            "**/staff loa** — Place a staff member on leave (1–90 days).\n"
            "**/staff loa-status** — Check a staff member's leave status.\n\n"
            "Staff discipline is managed with server commands, not dashboard buttons."
        ),
        inline=False,
    )
    embed.add_field(
        name="💍 Family",
        value=(
            "**/marry** — Begin a wedding ceremony; both people must confirm their vows.\n"
            "**/couples** — List married couples in this server.\n"
            "**/children** — Add a child to your marriage.\n"
            "**/divorce** — End your current marriage."
        ),
        inline=False,
    )
    embed.add_field(
        name="🎫 Tickets & setup",
        value=(
            "**/setup** — Open the ticket panel setup flow.\n"
            "**/setup-log-channel** — Choose the server event-log channel.\n"
            "**/claim** — Claim the ticket you're in.\n"
            "**/unclaim** — Release your ticket claim.\n"
            "**/close** — Close the current ticket.\n"
            "**/reopen** — Reopen a closed ticket.\n"
            "**/transfer** — Transfer a ticket to another support member.\n"
            "**/requestclose** — Ask the ticket opener to confirm closing.\n"
            "**/add** and **/remove** — Add or remove a member from the ticket."
        ),
        inline=False,
    )
    embed.add_field(
        name="🌐 Cross-server channels",
        value=(
            "**/connect** — Connect a channel here to a channel in another server. Messages flow one-way automatically.\n"
            "**/connections** — View this server's outgoing channel connections.\n"
            "**/disconnect** — Remove an outgoing channel connection."
        ),
        inline=False,
    )
    embed.add_field(
        name="🚨 Server protection",
        value=(
            "**/antiraid** — Configure automatic raid detection.\n"
            "**/simulate raid** — Safely test raid protection.\n"
            "**/lockdown** — Lock a channel or the server's text channels.\n"
            "**/unlockdown** — Restore channels locked by Noxen."
        ),
        inline=False,
    )
    embed.add_field(
        name="🎭 Community & voice",
        value=(
            "**/rp start session** — Announce a roleplay session and gather players.\n"
            "**/session end** — End a roleplay signup and check attendance.\n"
            "**/tempchannel** — Set up a Join-to-Create voice channel.\n"
            "**/setuplobby** — Configure the voice lobby system.\n"
            "**/vc panel** — Post the temporary voice-channel control panel."
        ),
        inline=False,
    )
    embed.add_field(
        name="💡 Tips & permissions",
        value=(
            "• Type / in Discord and select a command to see its required options.\n"
            "• Commands are grouped by category; for example, moderation commands start with /moderation.\n"
            "• Some commands require Administrator, Manage Roles, Ban Members, "
            "Kick Members, or Moderate Members permissions.\n"
            "• Noxen also needs the matching Discord permissions and a role above "
            "the members and roles it must manage.\n"
            "• If a command is missing, check that Noxen was invited with "
            "application commands enabled and allow Discord to refresh its commands."
        ),
        inline=False,
    )
    embed.set_footer(text="Noxen • Help • Some features must first be configured by a server administrator.")
    await interaction.response.send_message(embed=embed, ephemeral=True)



# ---------------------------------------------------------------------------
# One-way cross-server channel relay
# ---------------------------------------------------------------------------

cross_server_channel_links = cedar_cove_db["cross_server_channel_links"]
bot.cross_server_channel_links = cross_server_channel_links


class ConnectSourceSelect(discord.ui.Select):
    def __init__(self, guild):
        channels = [
            channel for channel in guild.text_channels
            if guild.me and channel.permissions_for(guild.me).view_channel
            and channel.permissions_for(guild.me).read_message_history
        ][:25]
        options = [
            discord.SelectOption(label=f"#{channel.name}"[:100], value=str(channel.id))
            for channel in channels
        ]
        super().__init__(placeholder="Choose the source channel…", min_values=1, max_values=1, options=options)

    async def callback(self, interaction: discord.Interaction):
        source_id = int(self.values[0])
        source = interaction.guild.get_channel(source_id)
        if not source:
            await interaction.response.edit_message(content="That source channel is no longer available.", embed=None, view=None)
            return
        view = ConnectGuildView(source_id)
        await interaction.response.edit_message(
            content=f"**Source channel:** {source.mention}\n\nNow choose the server that should receive messages.",
            embed=None, view=view
        )


class ConnectSourceView(discord.ui.View):
    def __init__(self, guild):
        super().__init__(timeout=180)
        self.add_item(ConnectSourceSelect(guild))


class ConnectGuildSelect(discord.ui.Select):
    def __init__(self, source_channel_id: int):
        self.source_channel_id = source_channel_id
        # Resolve the source guild from the channel ID rather than the invoking interaction.
        source_channel = bot.get_channel(source_channel_id)
        source_guild_id = source_channel.guild.id if source_channel else None
        guilds = [
            guild for guild in bot.guilds
            if guild.id != source_guild_id and guild.me and any(
                channel.permissions_for(guild.me).view_channel
                and channel.permissions_for(guild.me).send_messages
                and channel.permissions_for(guild.me).embed_links
                for channel in guild.text_channels
            )
        ][:25]
        options = [discord.SelectOption(label=guild.name[:100], value=str(guild.id)) for guild in guilds]
        super().__init__(placeholder="Choose the destination server…", min_values=1, max_values=1, options=options)

    async def callback(self, interaction: discord.Interaction):
        target_guild = bot.get_guild(int(self.values[0]))
        if not target_guild:
            await interaction.response.edit_message(content="Noxen is no longer in that server.", embed=None, view=None)
            return
        await interaction.response.edit_message(
            content=f"**Destination server:** {target_guild.name}\n\nNow choose the channel that should receive the messages.",
            embed=None, view=ConnectChannelView(self.source_channel_id, target_guild.id)
        )


class ConnectGuildView(discord.ui.View):
    def __init__(self, source_channel_id: int):
        super().__init__(timeout=180)
        self.add_item(ConnectGuildSelect(source_channel_id))


class ConnectChannelSelect(discord.ui.Select):
    def __init__(self, source_channel_id: int, target_guild_id: int):
        self.source_channel_id = source_channel_id
        self.target_guild_id = target_guild_id
        guild = bot.get_guild(target_guild_id)
        channels = []
        if guild and guild.me:
            channels = [
                channel for channel in guild.text_channels
                if channel.permissions_for(guild.me).view_channel
                and channel.permissions_for(guild.me).send_messages
                and channel.permissions_for(guild.me).embed_links
            ][:25]
        options = [discord.SelectOption(label=f"#{channel.name}"[:100], value=str(channel.id)) for channel in channels]
        super().__init__(placeholder="Choose the destination channel…", min_values=1, max_values=1, options=options)

    async def callback(self, interaction: discord.Interaction):
        target_channel_id = int(self.values[0])
        source = bot.get_channel(self.source_channel_id)
        target = bot.get_channel(target_channel_id)
        if not source or not target:
            await interaction.response.edit_message(content="One of those channels is no longer available.", embed=None, view=None)
            return
        embed = discord.Embed(
            title="Confirm channel connection",
            description=(
                f"**From:** {source.guild.name} · {source.mention}\n"
                f"**To:** {target.guild.name} · {target.mention}\n\n"
                "Messages posted in the source channel will be forwarded to the destination. "
                "This connection is **one-way**."
            ),
            color=discord.Color.blurple()
        )
        await interaction.response.edit_message(
            content=None, embed=embed,
            view=ConfirmChannelConnectView(self.source_channel_id, target_channel_id)
        )


class ConnectChannelView(discord.ui.View):
    def __init__(self, source_channel_id: int, target_guild_id: int):
        super().__init__(timeout=180)
        self.add_item(ConnectChannelSelect(source_channel_id, target_guild_id))


class ConfirmChannelConnectView(discord.ui.View):
    def __init__(self, source_channel_id: int, target_channel_id: int):
        super().__init__(timeout=180)
        self.source_channel_id = source_channel_id
        self.target_channel_id = target_channel_id

    @discord.ui.button(label="Connect channels", style=discord.ButtonStyle.success, emoji="🔗")
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not interaction.guild or not interaction.user.guild_permissions.manage_guild:
            await interaction.response.send_message("You need Manage Server permission to create connections.", ephemeral=True)
            return
        source = bot.get_channel(self.source_channel_id)
        target = bot.get_channel(self.target_channel_id)
        if not source or not target or source.guild.id != interaction.guild_id:
            await interaction.response.edit_message(content="A selected channel is no longer available. Run /connect again.", embed=None, view=None)
            return
        target_member = target.guild.get_member(interaction.user.id)
        if not target_member or not target_member.guild_permissions.manage_guild:
            await interaction.response.send_message(
                "For safety, you must also have Manage Server permission in the destination server.",
                ephemeral=True
            )
            return
        target_perms = target.permissions_for(target.guild.me)
        if not (target_perms.view_channel and target_perms.send_messages and target_perms.embed_links):
            await interaction.response.send_message("Noxen needs View Channel, Send Messages, and Embed Links in the destination channel.", ephemeral=True)
            return
        await interaction.response.defer()
        await cross_server_channel_links.update_one(
            {"_id": self.source_channel_id},
            {"$set": {
                "source_channel_id": self.source_channel_id,
                "source_guild_id": source.guild.id,
                "target_channel_id": self.target_channel_id,
                "target_guild_id": target.guild.id,
                "created_by": interaction.user.id,
                "created_at": dt.datetime.now(dt.timezone.utc),
                "enabled": True,
            }},
            upsert=True,
        )
        embed = discord.Embed(
            title="Channel connection active",
            description=f"🔗 {source.guild.name} · {source.mention} → {target.guild.name} · {target.mention}\n\nNew messages will now be forwarded automatically.",
            color=discord.Color.green()
        )
        await interaction.edit_original_response(embed=embed, view=None)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(content="Connection cancelled.", embed=None, view=None)


@bot.tree.command(name="connect", description="Connect this server's channel to a channel in another server.")
@app_commands.checks.has_permissions(manage_guild=True)
async def connect_channel_cmd(interaction: discord.Interaction):
    if not interaction.guild:
        await interaction.response.send_message("Run this command inside a server.", ephemeral=True)
        return
    source_channels = [
        channel for channel in interaction.guild.text_channels
        if interaction.guild.me and channel.permissions_for(interaction.guild.me).view_channel
        and channel.permissions_for(interaction.guild.me).read_message_history
    ]
    if not source_channels:
        await interaction.response.send_message("Noxen cannot access any text channels in this server.", ephemeral=True)
        return
    await interaction.response.send_message(
        "## Connect a channel\nChoose the channel messages should come **from**.",
        view=ConnectSourceView(interaction.guild), ephemeral=True
    )


@bot.tree.command(name="connections", description="View channel connections created from this server.")
@app_commands.checks.has_permissions(manage_guild=True)
async def list_channel_connections_cmd(interaction: discord.Interaction):
    if not interaction.guild:
        await interaction.response.send_message("Run this command inside a server.", ephemeral=True)
        return
    docs = await cross_server_channel_links.find({"source_guild_id": interaction.guild.id, "enabled": True}).to_list(length=100)
    if not docs:
        await interaction.response.send_message("There are no outgoing channel connections from this server.", ephemeral=True)
        return
    lines = []
    for doc in docs:
        source = bot.get_channel(int(doc["source_channel_id"]))
        target = bot.get_channel(int(doc["target_channel_id"]))
        source_label = source.mention if source else f"channel {doc['source_channel_id']}"
        target_label = f"{target.guild.name} · {target.mention}" if target else f"channel {doc['target_channel_id']}"
        lines.append(f"• {source_label} → {target_label}")
    await interaction.response.send_message("**Active outgoing connections**\n" + "\n".join(lines), ephemeral=True)


@bot.tree.command(name="disconnect", description="Remove an outgoing channel connection.")
@app_commands.checks.has_permissions(manage_guild=True)
@app_commands.describe(channel="The source channel whose connection you want to remove")
async def disconnect_channel_cmd(interaction: discord.Interaction, channel: discord.TextChannel):
    if not interaction.guild or channel.guild.id != interaction.guild_id:
        await interaction.response.send_message("Choose a source channel in this server.", ephemeral=True)
        return
    result = await cross_server_channel_links.delete_one({
        "_id": channel.id, "source_guild_id": interaction.guild.id
    })
    await interaction.response.send_message(
        f"Disconnected {channel.mention}." if result.deleted_count else f"{channel.mention} has no outgoing connection.",
        ephemeral=True
    )


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main():
    if not DISCORD_TOKEN:
        raise SystemExit(
            "DISCORD_BOT_TOKEN (or DISCORD_TOKEN) is not set. "
            "Please add it to your .env file before starting the bot."
        )
    bot.run(DISCORD_TOKEN, log_handler=None)


if __name__ == "__main__":
    main()
