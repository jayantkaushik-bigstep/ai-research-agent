"""Declarative base for all tables (RP-4).

A fixed naming convention gives every index and constraint a predictable name, so Alembic
migrations can drop or alter them reliably.
"""

from sqlalchemy import MetaData
from sqlalchemy.orm import DeclarativeBase

NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


# LangGraph's AsyncPostgresSaver.setup() creates and owns these tables (checkpoints,
# checkpoint_blobs, checkpoint_writes, checkpoint_migrations); Alembic must leave them alone.
LANGGRAPH_TABLE_PREFIX = "checkpoint"


def include_object(obj, name, type_, reflected, compare_to) -> bool:  # noqa: ANN001
    """Alembic autogenerate filter: skip LangGraph checkpoint tables."""
    return not (type_ == "table" and name is not None and name.startswith(LANGGRAPH_TABLE_PREFIX))
