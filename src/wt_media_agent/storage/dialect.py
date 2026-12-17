"""SQLite mechanics; stores express rules without importing this dialect."""
import math
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from sqlalchemy import Index, MetaData, event, inspect
from sqlalchemy.engine import URL
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.pool import NullPool
from wt_media_agent.runtime.constants import DATABASE_RETRY_INTERVAL_SECONDS
from wt_media_agent.storage.models import TaskCheckpointModel, TaskResultModel, PublicationDraftModel, AccountSessionCacheModel

@dataclass(frozen=True)
class Migration:
    version: str
    name: str
    statements: tuple[str, ...]


MIGRATIONS: tuple[Migration, ...] = (
    Migration(
        version="0001_base",
        name="base",
        statements=(
            """
            CREATE TABLE IF NOT EXISTS agent_metadata (
                key TEXT NOT NULL PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """,
        ),
    ),
    Migration('0005_scoped_orm', 'scoped_orm', ()),
    Migration('0006_publication_draft', 'publication_draft', ()),
    Migration('0007_account_session_cache', 'account_session_cache', ()),
    Migration(
        '0008_publication_profile_open_index',
        'publication_profile_open_index',
        (
            'DROP INDEX IF EXISTS uq_publication_profile',
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_publication_profile ON task_checkpoint (bit_profile_id) WHERE task_type='publication' AND checkpoint_status='publication_open'",
        ),
    ),
)



class SQLiteDialect:
    migrations = MIGRATIONS

    def __init__(self, path, *, synchronous, timeout_seconds):
        if synchronous not in {'FULL', 'NORMAL', 'EXTRA'}:
            raise ValueError('unsupported database synchronous policy')
        if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise ValueError('database timeout must be positive and finite')
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.timeout_seconds = timeout_seconds
        self.synchronous = synchronous
        self.url = URL.create('sqlite', database=str(self.path))
        self.engine_options = {'connect_args': {'autocommit': False, 'timeout': timeout_seconds}, 'poolclass': NullPool}

    @staticmethod
    def is_retryable(error):
        return (getattr(error, 'sqlite_errorcode', 0) & 255) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)

    def configure(self, engine):
        @event.listens_for(engine, 'connect')
        def initialize(connection, _record):
            previous = connection.autocommit
            connection.autocommit = True
            cursor = connection.cursor()
            try:
                cursor.execute('PRAGMA foreign_keys=ON')
                cursor.execute('PRAGMA synchronous=' + self.synchronous)
                deadline = time.monotonic() + self.timeout_seconds
                while True:
                    try:
                        cursor.execute('PRAGMA journal_mode=WAL')
                        break
                    except sqlite3.OperationalError as error:
                        if not self.is_retryable(error) or time.monotonic() >= deadline:
                            raise
                        time.sleep(min(DATABASE_RETRY_INTERVAL_SECONDS, max(0, deadline-time.monotonic())))
            finally:
                cursor.close()
                connection.autocommit = previous

    def check_available(self):
        if not self.path.exists():
            raise FileNotFoundError('database does not exist')

    @staticmethod
    def insert_if_absent(session, model, values):
        return session.execute(insert(model).values(**values).on_conflict_do_nothing()).rowcount == 1

    @staticmethod
    def upsert(session, model, values, changes, *, unique=None):
        table = model.__table__
        if unique is None:
            columns, condition = tuple(table.primary_key.columns), None
        else:
            rule = next(rule for rule in table.info['unique_rules'] if rule['name'] == unique)
            columns, condition = rule['columns'], rule['where']
        statement = insert(model).values(**values)
        session.execute(statement.on_conflict_do_update(index_elements=columns, index_where=condition, set_=changes))

    @staticmethod
    def create_constraints(connection, table):
        # Clone metadata: concurrent migrations must not mutate global ORM tables.
        local_table = table.to_metadata(MetaData())
        for rule in table.info.get('unique_rules', ()):
            Index(rule['name'], *(local_table.c[name] for name in rule['columns']),
                  unique=True, sqlite_where=rule['where']).create(connection, checkfirst=True)

    def apply_migration(self, connection, item):
        if item.version == '0007_account_session_cache':
            AccountSessionCacheModel.__table__.create(connection, checkfirst=True)
        elif item.version == '0006_publication_draft':
            PublicationDraftModel.__table__.create(connection, checkfirst=True)
        elif item.version == '0005_scoped_orm':
            if inspect(connection).has_table('task_checkpoints'):
                raise RuntimeError('Unscoped checkpoint database is unsupported')
            TaskCheckpointModel.__table__.create(connection, checkfirst=True)
            TaskResultModel.__table__.create(connection, checkfirst=True)
            self.create_constraints(connection, TaskCheckpointModel.__table__)
        else:
            for statement in item.statements:
                connection.exec_driver_sql(statement)

