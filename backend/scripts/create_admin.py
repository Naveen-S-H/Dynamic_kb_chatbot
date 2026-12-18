import argparse
import asyncio
from datetime import datetime, timezone

from motor.motor_asyncio import AsyncIOMotorClient
from pydantic import BaseModel, EmailStr, Field

from app.config import get_settings
from app.core.security.passwords import hash_password
from app.db.mongo import ensure_mongo_indexes


class _AdminSeedInput(BaseModel):
    email: EmailStr
    name: str = Field(..., min_length=1, max_length=100)
    password: str = Field(..., min_length=8, max_length=128)


async def seed_admin(email: str, password: str, name: str) -> str:
    """Create a new admin user or promote an existing user to admin."""
    validated = _AdminSeedInput(email=email, password=password, name=name.strip())
    normalized_email = validated.email.strip().lower()

    settings = get_settings()
    client = AsyncIOMotorClient(settings.mongo_url, serverSelectionTimeoutMS=5000)
    try:
        db = client[settings.mongo_db_name]
        await ensure_mongo_indexes(db)

        password_hash = hash_password(validated.password)
        existing = await db["users"].find_one({"email": normalized_email})
        if existing is not None:
            await db["users"].update_one(
                {"_id": existing["_id"]},
                {
                    "$set": {
                        "name": validated.name,
                        "password_hash": password_hash,
                        "role": "admin",
                        "is_active": True,
                    }
                },
            )
            return f"Promoted/updated admin user '{normalized_email}' (id={existing['_id']})"

        result = await db["users"].insert_one(
            {
                "email": normalized_email,
                "name": validated.name,
                "password_hash": password_hash,
                "role": "admin",
                "is_active": True,
                "created_at": datetime.now(timezone.utc),
            }
        )
        return f"Created admin user '{normalized_email}' (id={result.inserted_id})"
    finally:
        client.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Create or promote an admin user in MongoDB.")
    parser.add_argument("--email", required=True, help="Admin email address")
    parser.add_argument("--password", required=True, help="Admin password (min 8 chars)")
    parser.add_argument("--name", default="Admin", help="Admin display name")
    args = parser.parse_args()

    message = asyncio.run(seed_admin(email=args.email, password=args.password, name=args.name))
    print(message)


if __name__ == "__main__":
    main()
