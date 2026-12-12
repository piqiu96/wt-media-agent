"""Process assembly: the one place that constructs the Agent's components.

`bootstrap` is the only production initialisation entry (ADR-0016 §2). There is
no registry, no dependency-injection container and no service locator here --
what follows is an explicit, ordered sequence of statements, and every component
below is handed what it needs rather than reaching for it:

1. configuration (the only reader of the environment and of `config/`)
2. runtime directories
3. logging
4. the BitBrowser client -- the only construction site in `src/`
5. the Cloud client
6. storage: schema, then the checkpoint store and the save-directory store
7. the Agent Token, empty until Desktop hands one over
8. the transfer loop configuration
9. the transfer loop, so the download factory below can close over its `record`
10. the download executor, registered on that loop
11. the observable state the local API reports from

Nothing below this module reads the environment or builds a client: they all
receive a `Components`, which is what makes "the executor used the configured
client" an assertable property instead of a convention.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from pathlib import Path

from wt_media_agent.drivers.browser.bitbrowser import BitBrowserClient, bitbrowser_from_config
from wt_media_agent.drivers.browser.local_chromium import LocalBrowserDriver
from wt_media_agent.clients.cloud import CloudAgentClient
from wt_media_agent.executors.material_download import MaterialDownloadExecutor
from wt_media_agent.local_api.state import LocalAgentState
from wt_media_agent.runner.config import TransferRunnerConfig
from wt_media_agent.runner.transfer import TransferRunner
from wt_media_agent.runtime.agent_token import AgentToken, routing_user_id
from wt_media_agent.runtime.config import (
    AgentConfig,
    configure_frozen_ca_bundle,
    default_browser_search_roots,
    load_config,
)
from wt_media_agent.runtime.constants import PlatformId, TASK_TYPE_MATERIAL_DOWNLOAD
from wt_media_agent.runtime.logging import configure_from
from wt_media_agent.runtime.publication_logs import PublicationLogs
from wt_media_agent.storage.account_session import AccountSessionStore
from wt_media_agent.storage.database import Database
from wt_media_agent.storage.checkpoint_store import CheckpointStore
from wt_media_agent.storage.migration import apply_migrations
from wt_media_agent.storage.save_directory import SaveDirectoryStore
from wt_media_agent.storage.publication_draft import PublicationDraftStore
from wt_media_agent.storage.publication import PublicationJournal
from wt_media_agent.runner.publication import PublicationExecution
from wt_media_agent.storage.publication import PublicationClaimStore
from wt_media_agent.runner.publication_preparation import PublicationPreparation
from wt_media_agent.storage.blob_cache import BlobCache
from wt_media_agent.runner.publication_cache import PublicationCacheCleanup
from wt_media_agent.runner.publication_job import PublicationJob
from wt_media_agent.runner.publication_check import PublicationCheckJob
from wt_media_agent.platforms.registry import default_registry
from wt_media_agent.platforms.core.proxy_resolver import AnonymousPoolProxyResolver
from wt_media_agent.platforms.baidu.metrics import BaiduMetricsCollector
from wt_media_agent.platforms.bilibili.metrics import BilibiliMetricsCollector
from wt_media_agent.runner.publication_loop import PublicationLoop
from wt_media_agent.runner.work_metrics import WorkMetricsLoop
from wt_media_agent.runner.interaction import InteractionLoop
from wt_media_agent.storage.interaction import InteractionStore


@dataclass(frozen=True)
class Components:
    """Everything a mode surface needs, already wired to each other."""

    config: AgentConfig
    state: LocalAgentState
    bitbrowser: BitBrowserClient
    cloud: CloudAgentClient
    store: CheckpointStore
    save_directories: SaveDirectoryStore
    publication_draft: PublicationDraftStore
    agent_token: AgentToken
    transfers: TransferRunner
    publication_journal: PublicationJournal
    publication_execution: PublicationExecution
    publication_preparation: PublicationPreparation
    publications: PublicationLoop
    database: Database
    session_cache: AccountSessionStore
    publication_logs: PublicationLogs
    work_metrics: WorkMetricsLoop
    interactions: InteractionLoop
    blob_cache: BlobCache | None = None
    threads: list[threading.Thread] = field(default_factory=list, compare=False, repr=False)

    def close(self):
        self.transfers.stop()
        self.publications.stop()
        self.work_metrics.stop()
        self.interactions.stop()
        for thread in self.threads:
            thread.join()
        try:
            close_all = getattr(self.bitbrowser, "close_all", None)
            if callable(close_all):
                close_all()
        finally:
            self.database.close()


def start_transfer_loop(components: Components) -> list[threading.Thread]:
    """Start the file-transfer loop.

    The generic Cloud task loop was retired with `/cloud-agent/tasks/*`: browser
    operations are one-shot Local API calls, while file transfers keep their own
    leased surface and loop.
    """
    loop = threading.Thread(
        target=components.transfers.start,
        name="agent-transfers",
        daemon=True,
    )
    components.threads.append(loop)
    loop.start()
    return [loop]

def start_publication_loop(components: Components) -> list[threading.Thread]:
    """Explicitly called by Local/Sidecar only; Cloud stays transfer-only."""
    loop = threading.Thread(target=components.publications.start,
                            name='agent-publications', daemon=True)
    components.threads.append(loop)
    loop.start()
    metrics = threading.Thread(target=components.work_metrics.start,
                               name='agent-work-metrics', daemon=True)
    components.threads.append(metrics)
    metrics.start()
    interactions = threading.Thread(target=components.interactions.start,
                                    name='agent-interactions', daemon=True)
    components.threads.append(interactions)
    interactions.start()
    return [loop, metrics, interactions]


def build_components(config: AgentConfig | None = None) -> Components:
    """Assemble the Agent in the documented order.

    `config` is a parameter so a test can assemble against a resolved
    configuration without touching the environment or the checkout's `config/`.
    """
    # 1. Configuration. `load_config` reads `config/agent.toml` and the
    #    environment through one code path; nothing else in `src/` may read
    #    either (the AST test in T-05 enforces this).
    config = load_config() if config is None else config

    # 2. Runtime directories. Creation failure is not fatal -- `ensure()` never
    #    raises, so a sandboxed filesystem yields an Agent that starts and says
    #    why it cannot write.
    config.paths.ensure()

    # 3. Logging, so anything after this point is visible where the operator
    #    configured it to be.
    configure_from(config)

    # PyInstaller's Python may have no system CA store on the installed Mac.
    # Configure the verified embedded trust store before constructing clients.
    configure_frozen_ca_bundle()


    # 4. Browser runtime driver (default BitBrowser; opt-in local_chromium).
    if config.browser_driver == "local_chromium":
        bitbrowser = LocalBrowserDriver(
            root_dir=config.paths.data_dir / "local_profiles",
            executable_path=config.browser_executable_path or None,
            search_roots=default_browser_search_roots(),
        )
    else:
        bitbrowser = bitbrowser_from_config(config)

    # 5. The Cloud client for binding and file-transfer calls.
    cloud = CloudAgentClient(
        config.cloud_base_url, timeout=config.cloud_timeout_seconds
    )

    # 6. Storage. The schema goes in before the store is used: a runner writing
    #    checkpoints into a database with no tables would fail on its first
    #    claim, and `apply_migrations` is idempotent.
    database = Database(data_dir=config.paths.data_dir, synchronous=config.database_synchronous, timeout_seconds=config.database_timeout_seconds)
    try:
        apply_migrations(database, cloud_env_map={config.cloud_base_url: config.cloud_env})
    except BaseException:
        database.close()
        raise
    agent_token = AgentToken()
    store = CheckpointStore(database, cloud_env=config.cloud_env, user_id=lambda: routing_user_id(agent_token.get()) or '')
    # Same file, same schema: the operator's save-directory choice lives in
    # `agent_metadata`, a table migration 0001 created for exactly this and that
    # nothing wrote to until now.
    save_directories = SaveDirectoryStore(database)
    publication_journal = PublicationJournal(database, agent_id=config.agent_id)
    publication_execution = PublicationExecution(publication_journal)
    publication_capacity = {
        'automatic_slots': config.publication_automatic_slots,
        'window_slots': config.publication_window_slots,
    }
    blob_cache = BlobCache(config.paths.data_dir / 'cache' / 'blobs')
    publication_preparation = PublicationPreparation(
        cloud, bitbrowser, publication_journal, PublicationClaimStore(database),
        config.paths.data_dir / 'publications', cloud_env=config.cloud_env, capacity=publication_capacity,
        blob_cache=blob_cache,
    )

    # 7. The Cloud identity this process works under. Desktop exchanges its
    #    desktop session for an Agent Token and hands it here over the local
    #    API, so this starts empty and is filled in while the loops below are
    #    already running.
    # 8. The transfer loop's configuration. Every field is a fact about this process:
    #    `agent_id` goes on a checkpoint row and the db path is shared state.
    loop_config = TransferRunnerConfig(
        agent_id=config.agent_id,
        base_url=config.cloud_base_url,
        db_path=str(database.path),
    )

    # 9. The transfer loop, before its executor because the download factory
    #    closes over `record` -- the only thing that knows how to write a resume
    #    record.
    transfers = TransferRunner(
        cloud, store, loop_config, token=agent_token.get
    )

    # 10. The file-transfer executor. The generic browser task runner is gone;
    #     one-shot browser work arrives through the Local API.
    def download_executor(client: CloudAgentClient, agent_id: str) -> MaterialDownloadExecutor:
        return MaterialDownloadExecutor(
            client,
            agent_id,
            token=agent_token.get,
            save_directory=save_directories.get,
            record=transfers.record,
        )

    transfers.register_executor(TASK_TYPE_MATERIAL_DOWNLOAD, download_executor)

    # 11. Observable state for the local API surface.
    state = LocalAgentState(agent_id=config.agent_id)

    registry = default_registry()

    def publisher_factory(platform):
        return registry.publisher_factory(platform)

    def publication_checker_factory(platform):
        return registry.checker_factory(platform)

    session_cache = AccountSessionStore(database, config.cloud_env)
    log_root = Path(config.log_file).expanduser().parent if config.log_file else config.paths.logs_dir
    def log_protected(user, task_id):
        pending = publication_journal.pending_attempts(config.cloud_env, user)
        unresolved = publication_journal.unresolved_attempts(config.cloud_env, user)
        if any(entry['identity'].task_id == task_id for entry in pending + unresolved):
            return True
        check = check_job.records.get(config.cloud_env, user)
        return bool(check and check['phase'] != 'settled' and
                    check.get('claim', {}).get('task', {}).get('id') == task_id)

    publication_logs = PublicationLogs(log_root, cloud, config.log_retention_days, protected=log_protected,
                                       current=lambda token: agent_token.get() == token)

    def maintain_publication_files(token, user):
        session_cache.prune()
        publication_logs.cleanup(token, user, expired_only=True)
        blob_cache.evict()

    publication_job = PublicationJob(
        publication_preparation, bitbrowser, publisher_factory, capacity=publication_capacity,
        session_cache=session_cache, task_logs=publication_logs,
        cache_cleanup=PublicationCacheCleanup(
            publication_journal, cloud, publication_preparation.directory,
            authorized=lambda token, user: agent_token.get() == token and routing_user_id(token) == user,
        ),
    )
    check_job = PublicationCheckJob(
        cloud, bitbrowser, publication_journal, publication_checker_factory,
        cloud_env=config.cloud_env, capacity=publication_capacity,
        session_cache=session_cache, task_logs=publication_logs,
    )
    def api_interaction_driver(platform):
        factory = registry.api_interaction_factory(platform)
        return factory() if factory is not None else None

    interaction_store = InteractionStore(database, cloud_env=config.cloud_env, agent_id=config.agent_id)
    interactions = InteractionLoop(
        cloud, agent_token, bitbrowser, publication_journal.profile_operations, interaction_store,
        lambda platform: registry.interaction_factory(platform)(),
        session_cache=session_cache,
        api_driver_factory=api_interaction_driver,
    )

    # The checker already captured publication-only occupancy. Other Profile
    # callers must also respect the checker's retained reservation.
    publication_journal.profile_operations.occupied = (
        lambda profile_id: publication_journal.profile_in_use(profile_id)
        or check_job.records.profile_occupied(profile_id)
        or interaction_store.profile_occupied(profile_id)
    )
    publication_journal.profile_operations.close_occupied = (
        lambda profile_id: publication_journal.profile_in_use(profile_id)
        or check_job.records.profile_occupied(profile_id, closing=True)
        or interaction_store.profile_occupied(profile_id)
    )
    publications = PublicationLoop(
        agent_token, publication_preparation, publication_job, check_job,
        window_count=lambda: (
            publication_journal.retained_window_count() + check_job.records.retained_window_count()
        ),
        maintenance=maintain_publication_files,
        max_workers=config.publication_window_slots,
        max_automatic=config.publication_automatic_slots,
        automatic_count=lambda excluded: (
            publication_journal.retained_window_count(excluded_identities=excluded)
        ),
    )

    anonymous_proxy_resolver = AnonymousPoolProxyResolver(
        lambda: cloud.fetch_anonymous_proxies(agent_token.get()) if agent_token.get() else [],
    )

    return Components(
        config=config,
        state=state,
        bitbrowser=bitbrowser,
        cloud=cloud,
        store=store,
        save_directories=save_directories,
        publication_draft=PublicationDraftStore(database, environment=config.environment),
        agent_token=agent_token,
        transfers=transfers,
        publication_journal=publication_journal,
        publication_execution=publication_execution,
        database=database,
        session_cache=session_cache,
        publication_logs=publication_logs,
        publications=publications,
        work_metrics=WorkMetricsLoop(
            cloud,
            agent_token,
            collectors={
                PlatformId.BILIBILI: BilibiliMetricsCollector(
                    driver=bitbrowser,
                    proxy_resolver=anonymous_proxy_resolver,
                    session_cache=session_cache,
                    user_id=lambda: routing_user_id(agent_token.get()),
                ),
                PlatformId.BAIDU: BaiduMetricsCollector(
                    bitbrowser,
                    publication_journal.profile_operations,
                    session_cache=session_cache,
                    user_id=lambda: routing_user_id(agent_token.get()),
                ),
            },
        ),
        interactions=interactions,
        publication_preparation=publication_preparation,
        blob_cache=blob_cache,
    )
