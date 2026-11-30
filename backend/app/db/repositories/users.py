"""Users (RP-21). Accounts are descoped, so the only user is the built-in local one, created on
first use (`app.deps`)."""

import uuid

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import User


async def ensure_user(
    session: AsyncSession, user_id: uuid.UUID, email: str, password_hash: str
) -> None:
    """Create the user unless a row with this id (or email) exists already. Idempotent and safe
    under concurrency: a second insert does nothing. The caller commits."""
    stmt = (
        insert(User)
        .values(id=user_id, email=email, password_hash=password_hash)
        .on_conflict_do_nothing()
    )
    await session.execute(stmt)
