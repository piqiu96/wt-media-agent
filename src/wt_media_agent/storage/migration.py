"""Stable migration entrypoint; the selected driver owns its upgrade steps."""
from __future__ import annotations
import argparse
from dataclasses import dataclass
from pathlib import Path
from sqlalchemy import select
from wt_media_agent.runtime.config import get_config
from wt_media_agent.runtime.constants import DEFAULT_DB_NAME
from wt_media_agent.storage.database import Database
from wt_media_agent.storage.models import SchemaMigration
from wt_media_agent.storage.dialect import MIGRATIONS, Migration

@dataclass(frozen=True)
class AppliedMigration:
    version: str
    name: str

def default_data_dir() -> Path:
    """The local Agent data directory.

    Delegates to the configuration layer so there is one rule, not two
    (CHG-056 T-03). Signature and module path are deliberately unchanged:
    `pyproject.toml`'s `wt-media-agent-storage-migrate` console script points at
    `main` in this module, as does `scripts/migrate-storage.sh`.

    Behaviour change: with no `--data-dir`, no `--db-path` and no
    `WT_MEDIA_AGENT_DATA_DIR`, this used to return `~/.wt-media-agent`
    unconditionally. It now returns the deployment-shaped default -- `<repo>/
    .local/data` in a checkout, the installed location under
    `~/Library/Application Support/WTMedia/Agent` when frozen or in production.
    Any development database left in `~/.wt-media-agent` is therefore not
    migrated; pass `--db-path` to reach one.
    """
    return get_config().paths.data_dir


def default_db_path(data_dir: Path | None = None) -> Path:
    return (data_dir or default_data_dir()) / DEFAULT_DB_NAME


def apply_migrations(database: Database | str | Path) -> list[AppliedMigration]:
    owned=not isinstance(database,Database)
    database=Database(database) if owned else database
    try:
        with database.engine.begin() as connection:
            SchemaMigration.__table__.create(connection,checkfirst=True)
            versions=set(connection.execute(select(SchemaMigration.version)).scalars())
            applied=[]
            for item in database.migrations:
                if item.version in versions:
                    continue
                database.apply_migration(connection, item)
                connection.execute(SchemaMigration.__table__.insert().values(version=item.version,name=item.name))
                applied.append(AppliedMigration(item.version,item.name))
            return applied
    finally:
        if owned:
            database.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-dir", help="local Agent data directory")
    parser.add_argument("--db-path", help="explicit SQLite database path")
    args = parser.parse_args(argv)
    db_path = Path(args.db_path) if args.db_path else default_db_path(
        Path(args.data_dir).expanduser() if args.data_dir else None
    )
    config=get_config()
    with_database=Database(db_path,synchronous=config.database_synchronous,timeout_seconds=config.database_timeout_seconds)
    try:
        applied = apply_migrations(with_database)
    finally:
        with_database.close()
    print(f"storage migration ok: {len(applied)} applied, {len(with_database.migrations)} total")
    print(f"database {db_path}")
    for item in applied:
        print(f"applied {item.version} {item.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
