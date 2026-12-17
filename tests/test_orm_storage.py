"""Real SQLite regression gates for the ORM and identity redesign."""
import concurrent.futures
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from contextlib import closing
from wt_media_agent.runtime.config import load_config, ConfigError

class OrmStorageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'agent.sqlite3'

    def database(self):
        from wt_media_agent.storage.database import Database
        db = Database(self.path)
        self.addCleanup(db.close)
        from wt_media_agent.storage.migration import apply_migrations
        apply_migrations(db)
        return db

    def test_explicit_cloud_environment_is_independent_of_build_and_url(self):
        config = load_config(config_dir=Path(self.tmp.name), env={'WT_MEDIA_ENV':'dev', 'WT_MEDIA_CLOUD_ENV':'prod', 'WT_MEDIA_CLOUD_BASE_URL':'https://real-cloud.example'})
        self.assertEqual(config.cloud_env, 'prod')
        with self.assertRaises(ConfigError):
            load_config(config_dir=Path(self.tmp.name), env={'WT_MEDIA_CLOUD_ENV':'https://cloud.example'})

    def test_every_connection_enables_durability_and_foreign_keys(self):
        db = self.database()
        with db.engine.connect() as first, db.engine.connect() as second:
            for connection in (first, second):
                self.assertEqual(connection.exec_driver_sql('PRAGMA synchronous').scalar(), 2)
                self.assertEqual(connection.exec_driver_sql('PRAGMA foreign_keys').scalar(), 1)
                self.assertEqual(connection.exec_driver_sql('PRAGMA journal_mode').scalar(), 'wal')
        with closing(sqlite3.connect(self.path)) as raw:
            tables = {r[0] for r in raw.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertTrue({'task_checkpoint','task_result','agent_metadata','schema_migrations'} <= tables)
        self.assertFalse({'task_checkpoints','offline_results'} & tables)

    def test_scoped_download_lookup_and_delete_do_not_touch_same_id_in_other_type(self):
        from wt_media_agent.storage.checkpoint_store import CheckpointStore, TaskCheckpoint
        db = self.database()
        first = CheckpointStore(db, cloud_env='dev', user_id=lambda:'3')
        other = CheckpointStore(db, cloud_env='prod', user_id=lambda:'3')
        first.save_checkpoint(TaskCheckpoint('9','material_download_task','agent','transferring',progress=7))
        first.save_checkpoint(TaskCheckpoint('9','another_type','agent','running',progress=11))
        other.save_checkpoint(TaskCheckpoint('9','material_download_task','agent','transferring',progress=19))
        self.assertEqual(first.get_checkpoint('9').progress, 7)
        first.remove_checkpoint('9')
        self.assertIsNone(first.get_checkpoint('9'))
        self.assertEqual(first.get_checkpoint('9', task_type='another_type').progress, 11)
        self.assertEqual(other.get_checkpoint('9').progress, 19)

    def test_default_transactions_keep_one_profile_owner_across_cloud_environments(self):
        from wt_media_agent.storage.publication import PublicationJournal, ExecutionIdentity, JournalConflict
        db = self.database()
        from test_publication_execution import snapshot
        def register(index):
            identity = ExecutionIdentity('dev' if index % 2 else 'prod',str(index+1),'9',str(index+1),'same-profile')
            try:
                return PublicationJournal(db).register(identity,snapshot())
            except JournalConflict:
                return False
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            self.assertEqual(sum(pool.map(register,range(8))),1)

    def test_result_foreign_key_and_immutable_result_survive_reopen(self):
        from wt_media_agent.storage.publication import PublicationJournal, ExecutionIdentity, JournalConflict
        from test_publication_execution import snapshot
        db = self.database()
        journal = PublicationJournal(db)
        owner = ExecutionIdentity('dev','3','9','1','profile')
        journal.register(owner,snapshot())
        packet = journal.save_result(owner,{'status':'uncertain'},report_seq=1)
        self.assertEqual(journal.save_result(owner,{'status':'uncertain'},report_seq=1),packet)
        with self.assertRaises(JournalConflict):
            journal.save_result(owner,{'status':'failed'},report_seq=2)
        with closing(sqlite3.connect(self.path)) as raw:
            row=raw.execute('SELECT c.task_id,c.task_type,r.checkpoint_id,c.id FROM task_result r JOIN task_checkpoint c ON c.id=r.checkpoint_id').fetchone()
        self.assertEqual(row[:2],('9','publication'))
        self.assertEqual(row[2],row[3])
        self.assertEqual(PublicationJournal(db).pending('dev','3')[0]['packet'],packet)

    def test_unscoped_checkpoints_are_never_reassigned(self):
        from wt_media_agent.storage.migration import apply_migrations
        with closing(sqlite3.connect(self.path)) as connection:
            connection.execute('CREATE TABLE task_checkpoints (task_id TEXT)')
            connection.execute("INSERT INTO task_checkpoints VALUES ('old')")
            connection.commit()
        with self.assertRaisesRegex(RuntimeError, 'Unscoped'):
            apply_migrations(self.path)
        with closing(sqlite3.connect(self.path)) as connection:
            self.assertEqual(connection.execute('SELECT * FROM task_checkpoints').fetchall(), [('old',)])

    def test_session_failure_rolls_back_and_result_cannot_reference_missing_checkpoint(self):
        from sqlalchemy.exc import IntegrityError
        from wt_media_agent.storage.models import AgentMetadata, TaskResultModel
        db=self.database()
        with self.assertRaises(RuntimeError):
            with db.session.begin() as session:
                session.add(AgentMetadata(key='rolled-back',value='x',updated_at='before'))
                session.flush()
                raise RuntimeError('injected failure')
        with db.session() as session:
            self.assertIsNone(session.get(AgentMetadata,'rolled-back'))
        with self.assertRaises(IntegrityError):
            with db.session.begin() as session:
                session.add(TaskResultModel(checkpoint_id=999,status='uncertain',queued_at='before'))

    def test_concurrent_metadata_commit_does_not_lose_observed_result(self):
        from unittest.mock import patch
        from wt_media_agent.storage.models import AgentMetadata
        from wt_media_agent.storage.publication import PublicationJournal, ExecutionIdentity
        from test_publication_execution import snapshot
        db=self.database()
        journal=PublicationJournal(db)
        owner=ExecutionIdentity('dev','3','9','1','profile')
        journal.register(owner,snapshot())
        original=journal._write
        committed=[]
        def interleave(session,row,state,**values):
            if not committed:
                with db.session.begin() as writer:
                    writer.add(AgentMetadata(key='unrelated-write',value='kept',updated_at='before'))
                committed.append(True)
            return original(session,row,state,**values)
        with patch.object(journal,'_write',side_effect=interleave):
            packet=journal.save_result(owner,{'status':'uncertain'},report_seq=1)
        self.assertEqual(len(committed),1)
        self.assertEqual(journal.pending('dev','3')[0]['packet'],packet)
        self.assertEqual(packet['report_seq'],1)
        self.assertEqual(journal.get(owner)['phase'],'result_saved')
