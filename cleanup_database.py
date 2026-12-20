import argparse
import asyncio
import os
import sys

from motor.motor_asyncio import AsyncIOMotorClient


PRESERVE_COLLECTIONS = {
    "guilds",
    "settings",
    "connections",
    "guild_links",
    "panels",
    "counters",
    "security_settings",
    "dashboard_guild_access",
    "cross_server_channel_links",
}


async def main(confirm: bool) -> int:
    uri = os.getenv("MONGODB_URI")
    database_name = (os.getenv("MONGODB_DATABASE") or "cedar_cove").strip()
    if not uri:
        print("ERROR: MONGODB_URI is not set.")
        return 1

    client = AsyncIOMotorClient(uri, serverSelectionTimeoutMS=10000)
    try:
        await client.admin.command("ping")
        database = client[database_name]
        names = await database.list_collection_names()
        targets = sorted(name for name in names if name not in PRESERVE_COLLECTIONS and not name.startswith("system."))

        if not targets:
            print(f"No non-configuration collections found in {database_name}.")
            return 0

        print(f"Database: {database_name}")
        print("Configuration collections will be preserved:")
        for name in sorted(PRESERVE_COLLECTIONS):
            if name in names:
                print(f"  KEEP  {name}")

        print("Non-configuration collections selected for cleanup:")
        total = 0
        for name in targets:
            count = await database[name].count_documents({})
            total += count
            print(f"  CLEAR {name}: {count} record(s)")

        print(f"Total records selected: {total}")
        if not confirm:
            print("DRY RUN ONLY. To delete these records, run: python cleanup_database.py --confirm")
            return 0

        deleted = 0
        for name in targets:
            result = await database[name].delete_many({})
            deleted += result.deleted_count
            print(f"Deleted {result.deleted_count} record(s) from {name}")

        print(f"Cleanup complete. Deleted {deleted} record(s). Configuration collections were not modified.")
        return 0
    finally:
        client.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Clear non-configuration Cedar Cove database records.")
    parser.add_argument("--confirm", action="store_true", help="Actually delete records. Without this flag, only preview.")
    args = parser.parse_args()
    raise SystemExit(asyncio.run(main(args.confirm)))
