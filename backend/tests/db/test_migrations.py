"""Migration round trip and model/migration drift (RP-4). Runs against real Postgres + pgvector."""

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy import Engine, inspect, text

from app.db.base import Base, include_object
from app.db.models import EMBEDDING_DIM

APP_TABLES = set(Base.metadata.tables)


def _tables(engine: Engine) -> set[str]:
    """Tables Alembic owns. LangGraph's checkpoint tables (created by the API's startup) may
    sit alongside them and are left alone by migrations."""
    return {
        name
        for name in inspect(engine).get_table_names()
        if name != "alembic_version" and include_object(None, name, "table", True, None)
    }


def _extensions(engine: Engine) -> set[str]:
    with engine.connect() as c:
        return set(c.execute(text("SELECT extname FROM pg_extension")).scalars())


def test_upgrade_downgrade_upgrade(engine: Engine, alembic_config: Config) -> None:
    assert _tables(engine) == APP_TABLES
    assert {"vector", "citext"} <= _extensions(engine)

    command.downgrade(alembic_config, "base")
    assert _tables(engine) == set()
    assert not {"vector", "citext"} & _extensions(engine)

    command.upgrade(alembic_config, "head")
    assert _tables(engine) == APP_TABLES


def test_models_match_migrations(engine: Engine) -> None:
    """Autogenerate finds nothing to change: models.py and the migrations agree."""
    with engine.connect() as c:
        ctx = MigrationContext.configure(
            c, opts={"include_object": include_object, "compare_type": True}
        )
        assert compare_metadata(ctx, Base.metadata) == []


def test_embedding_column_has_fixed_dimension(engine: Engine) -> None:
    with engine.connect() as c:
        column_type = c.execute(
            text(
                "SELECT format_type(atttypid, atttypmod) FROM pg_attribute "
                "WHERE attrelid = 'kb_chunks'::regclass AND attname = 'embedding'"
            )
        ).scalar_one()
    assert column_type == f"vector({EMBEDDING_DIM})"


def test_langgraph_checkpoint_tables_are_ignored() -> None:
    for name in ("checkpoints", "checkpoint_blobs", "checkpoint_writes", "checkpoint_migrations"):
        assert not include_object(None, name, "table", True, None)
    assert include_object(None, "reports", "table", True, None)
    assert include_object(None, "checkpoint_idx", "index", True, None)
