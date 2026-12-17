"""Bounded Local polling under the publication Profile exclusion and SQLite journal."""
import logging
from secrets import token_hex
import time
from contextlib import ExitStack
from threading import Event, Lock

from wt_media_agent.clients.cloud.errors import AgentAuthError, StaleAttemptError
from wt_media_agent.clients.cloud.interaction import identifier, work_url
from wt_media_agent.runner.interaction_human import InteractionHumanScenes
from wt_media_agent.runner.interaction_steps import (
    action_arguments, comment_snapshot, completion, ordered_results, unsupported_steps, validate_steps,
)
from wt_media_agent.runtime.agent_token import routing_user_id
from wt_media_agent.runtime.profile_operation import ProfileOperationBusy
from wt_media_agent.drivers.browser.session import BrowserSession
from wt_media_agent.services.browser.account_cookie import scoped
from wt_media_agent.platforms.core.errors import ProfileHttpError
from wt_media_agent.storage.profile_admission import COMMENT_SYNC, INTERACTION
from wt_media_agent.storage.publication import JournalConflict
from wt_media_agent.utils.time import utc_now_iso

logger = logging.getLogger(__name__)
_MAX_ITEMS_PER_SCENE = 32


class _Lease:
    def __init__(self, store, record):
        self.store, self.record = store, record

    @property
    def state(self):
        return self.record.state

    def save(self, *, opening=False, **changes):
        self.record = self.store.save(self.record, dict(self.state, **changes), opening=opening)

    def finish(self, status, code=None):
        if self.state['kind'] == INTERACTION:
            outcome = dict(status=status, step_results=self.state['results'])
        else:
            outcome = dict(complete=False, comments=[])
        if code:
            outcome['failure_code'] = code
        self.save(outcome=outcome)


class InteractionLoop:
    def __init__(self, cloud, agent_token, bitbrowser, profile_operations, store, adapter_factory, *,
                 browser_session_factory=BrowserSession.for_publication, interval=4, human_timeout=600,
                 session_cache=None, api_driver_factory=None):
        self.cloud, self.agent_token, self.bitbrowser = cloud, agent_token, bitbrowser
        self.profile_operations, self.store, self.adapter_factory = profile_operations, store, adapter_factory
        self.browser_session_factory, self.interval = browser_session_factory, interval
        self.human_timeout = human_timeout
        self.session_cache = session_cache
        self.api_driver_factory = api_driver_factory
        self.human_scenes = InteractionHumanScenes()
        self._stop, self._poll = Event(), Lock()

    def handle_human_action(self, token, user, task_id, item_id, scene_id=None):
        if self.agent_token.get() != token or routing_user_id(token) != user:
            raise AgentAuthError('AUTH_AGENT_TOKEN_INVALID', 'invalid local interaction identity')
        return self.human_scenes.request((user, task_id, item_id), token, scene_id)

    def start(self):
        while not self._stop.is_set():
            for kind in (INTERACTION, COMMENT_SYNC):
                try:
                    self.tick(kind)
                except Exception as error:
                    logger.warning('interaction polling deferred: kind=%s error_type=%s', kind, type(error).__name__)
            self._stop.wait(self.interval)

    def stop(self):
        self._stop.set()

    def tick(self, kind=None):
        if kind is None:
            self.tick(INTERACTION)
            self.tick(COMMENT_SYNC)
            return
        if self._stop.is_set() or not self._poll.acquire(blocking=False):
            return
        try:
            token = self.agent_token.get()
            user = routing_user_id(token)
            if user is None:
                return

            def current():
                return not self._stop.is_set() and self.agent_token.get() == token and routing_user_id(token) == user

            for record in self.store.pending(user, kind):
                if not current():
                    return
                lease = _Lease(self.store, record)
                self._recover(token, lease)
                # 等待已有现场的关窗确认，再领取下一条任务。
                if not lease.state['settled']:
                    return
            if not current():
                return
            claim, request = self._claim(token, user, kind)
            if claim is None:
                return
            if kind == COMMENT_SYNC and claim.get('mode') in ('account_page', 'direct_work'):
                if request is not None:
                    self.store.save(request, dict(request.state, settled=True))
                self._run_account_comment_sync(token, user, claim, current)
                return
            lease, fresh = self._accept(user, kind, claim, claim_record=request)
            if not fresh:
                return
            if lease.state['outcome'] is None:
                lease = self._run(user, lease, claim, token, current)
            self._deliver(token, lease)
        finally:
            self._poll.release()

    def _claim(self, token, user, kind):
        if not self.cloud.supports_interaction():
            return None, None
        pending = self.store.pending_claim(user, kind)
        if pending is not None and not pending.state['settled']:
            self.cloud.settle_unreceived_interaction(token, pending.state['request_key'], interaction=kind == INTERACTION)
            pending = self.store.save(pending, dict(pending.state, settled=True))
        key = token_hex(32)
        request = self.store.save_claim(user, kind, key, previous=pending)
        read = self.cloud.claim_interaction if kind == INTERACTION else self.cloud.claim_comment_sync
        claim = read(token, request_key=key)
        if claim is None:
            self.store.save(request, dict(request.state, settled=True))
        return claim, request

    def _accept(self, user, kind, claim, *, predecessor=None, claim_record=None):
        interaction = kind == INTERACTION
        key = claim['item_id'] if interaction else claim['work_id']
        old = self.store.get(user, kind, key)
        if old and old.state['lease_token'] == claim['lease_token']:
            if claim_record is not None:
                self.store.save(claim_record, dict(claim_record.state, settled=True))
            return _Lease(self.store, old), False
        if old and not old.state['settled']:
            raise JournalConflict('previous interaction lease still needs reconciliation')
        state = dict(kind=kind, work_id=claim['work_id'], profile=claim['bit_profile_id'],
                     lease_token=claim['lease_token'], settled=False, scene_closed=True, endpoint=None,
                     intent=None, results=[], running=None, outcome=None, terminal_ack=False)
        if interaction:
            state.update(task_id=claim['task_id'], item_id=claim['item_id'], signature=None, action_count=0)
            self._prepare_steps(state, claim, old.state if old else None)
        if state['outcome'] is None:
            try:
                work_url(claim)
            except ValueError:
                state['outcome'] = dict(failure_code='identity_mismatch', **(
                    dict(status='failed', step_results=state['results']) if interaction else dict(complete=False, comments=[])
                ))
        if predecessor is None:
            record = self.store.write(user, kind, key, state, previous=old, claim_record=claim_record)
        else:
            state.update(scene_closed=False, endpoint=predecessor.state['endpoint'])
            record = self.store.handoff(predecessor.record, user, kind, key, state, previous=old)
        return _Lease(self.store, record), True

    @staticmethod
    def _prepare_steps(state, claim, old):
        if old:
            state.update(signature=old['signature'], results=old['results'], action_count=old['action_count'])
        try:
            signature = validate_steps(claim)
        except (ValueError, TypeError, UnicodeError):
            state['outcome'] = dict(status='failed', step_results=[], failure_code='invalid_claim')
            return
        if state['signature'] is not None and state['signature'] != signature:
            state['outcome'] = dict(status='uncertain', step_results=[], failure_code='claim_changed')
            return
        state.update(signature=signature, action_count=len(claim['actions']))
        results = {step['step']: step for step in claim['step_results']}
        for previous in state['results']:
            current = results.get(previous['step'], {})
            if previous['status'] == 'completed' and current.get('status') == 'completed':
                if previous.get('platform_comment_id') != current.get('platform_comment_id'):
                    state['outcome'] = dict(status='uncertain', step_results=state['results'], failure_code='receipt_conflict')
                    return
            elif previous['status'] == 'completed' or (previous['status'] == 'uncertain' and current.get('status') != 'completed'):
                results[previous['step']] = previous
        state['results'] = ordered_results(results)
        if any(step['status'] == 'uncertain' for step in state['results']):
            state['outcome'] = dict(status='uncertain', step_results=state['results'], failure_code='result_uncertain')
        elif InteractionLoop._all_steps_completed(state):
            state['outcome'] = dict(status='completed', step_results=state['results'])
        elif unsupported_steps(claim, state['results']):
            state['outcome'] = dict(status='failed', step_results=state['results'], failure_code='unsupported_action')

    @staticmethod
    def _all_steps_completed(state):
        return (state['kind'] == INTERACTION and state['action_count'] > 0
                and sum(step['status'] == 'completed' for step in state['results']) == state['action_count'])

    def _send(self, token, state, packet):
        body = dict(packet, lease_token=state['lease_token'])
        if state['kind'] == INTERACTION:
            return self.cloud.report_interaction(token, state['task_id'], state['item_id'], body)
        return self.cloud.report_comment_sync(token, state['work_id'], body)

    def _running(self, token, lease, results):
        packet = dict(status='running', scene_closed=False, step_results=results)
        lease.save(results=results, intent=None, running=packet)
        ack = self._send(token, lease.state, packet)
        lease.save(running=None)
        return ack is not None and ack.get('can_execute') is True

    def _deliver(self, token, lease):
        state = lease.state
        if state['terminal_ack'] or state['outcome'] is None:
            return
        try:
            self._send(token, state, dict(state['outcome'], scene_closed=state['scene_closed']))
        except StaleAttemptError:
            if not state['scene_closed']:
                raise
        settled = state['scene_closed']
        outcome = None if settled and state['kind'] == COMMENT_SYNC else state['outcome']
        lease.save(terminal_ack=True, settled=settled, outcome=outcome)

    def _recover(self, token, lease):
        if not lease.state['scene_closed']:
            profile = lease.state['profile']
            try:
                with self.profile_operations.registration(profile):
                    self._close(lease)
            except ProfileOperationBusy:
                return
        state = lease.state
        if state['intent'] is not None:
            self._step_failure(lease, state['intent'], 'result_uncertain', 'uncertain')
        if state['running'] is not None:
            try:
                self._send(token, state, state['running'])
            except StaleAttemptError:
                pass  # A terminal report can still reconcile a retained scene.
            lease.save(running=None)
        if lease.state['outcome'] is None:
            if self._all_steps_completed(lease.state):
                lease.finish('completed')
            else:
                lease.finish('failed', 'agent_interrupted')
        self._deliver(token, lease)

    def _close(self, lease):
        state = lease.state
        if state['scene_closed']:
            return
        profile, endpoint = state['profile'], state['endpoint']
        try:
            closed = (self.bitbrowser.close_profile_verified(profile, endpoint, owned_only=True) if endpoint
                      else self.bitbrowser.publication_scene_is_closed(profile, None))
        except Exception as error:
            logger.warning('interaction scene closure deferred: error_type=%s', type(error).__name__)
            return
        if closed is True:
            lease.save(scene_closed=True, terminal_ack=False)

    def _run(self, user, lease, claim, token, current):
        profile = lease.state['profile']
        driver = self.api_driver_factory(claim['platform']) if self.api_driver_factory is not None else None
        if driver is not None:
            return self._run_api_first(user, lease, claim, token, current, driver)
        try:
            with self.profile_operations.acquire(profile):
                try:
                    with ExitStack() as stack:
                        try:
                            page = self._open(lease, claim, token, stack, current)
                        except JournalConflict:
                            raise
                        except Exception as error:
                            self._scene_failed(lease, error)
                            return lease
                        for handled in range(_MAX_ITEMS_PER_SCENE):
                            self._run_in_scene(user, lease, claim, token, current, page)
                            outcome = lease.state['outcome']
                            if (handled + 1 == _MAX_ITEMS_PER_SCENE or not current()
                                    or not outcome or outcome.get('status') != 'completed'):
                                break
                            deadline = time.monotonic() + claim['interval_seconds']
                            next_claim = self._offer_next(token, lease, claim)
                            if next_claim is None or not current():
                                break
                            successor, fresh = self._accept(user, INTERACTION, next_claim, predecessor=lease)
                            if not fresh:
                                break
                            lease, claim = successor, next_claim
                            self._cooldown(deadline, current)
                            if not current():
                                if lease.state['outcome'] is None:
                                    lease.finish('failed', 'agent_interrupted')
                                break
                finally:
                    self._close(lease)
        except ProfileOperationBusy:
            lease.finish('failed', 'profile_unavailable')
        return lease

    def _session_scope(self, user, claim):
        if self.session_cache is None or not user or not claim.get('media_account_id'):
            return None
        return self.session_cache.scope(user, claim['platform'], str(claim['media_account_id']), claim['bit_profile_id'])

    def _run_api_first(self, user, lease, claim, token, current, driver):
        """Mode A (DIRECT_API zero-window) -> Mode B1 (headless BROWSER_API + cache refresh). Never pops headed UI."""
        profile = lease.state['profile']
        interaction = lease.state['kind'] == INTERACTION
        scope = self._session_scope(user, claim)
        try:
            with self.profile_operations.acquire(profile):
                if not current():
                    lease.finish('failed', 'agent_interrupted')
                    return lease
                try:
                    self._verify_binding(claim)
                except Exception as error:
                    self._scene_failed(lease, error)
                    return lease

                # 1. Try window-free DIRECT_API when a cached session snapshot is available.
                fallback_to_browser_api = True
                if scope is not None:
                    snapshot = self.session_cache.load(scope)
                    if snapshot is not None:
                        fallback_to_browser_api = self._try_direct_api(
                            lease, claim, token, current, driver, scope, snapshot, interaction=interaction
                        )
                if not fallback_to_browser_api or lease.state['outcome'] is not None:
                    return lease

                # 2. Fall back to headless BROWSER_API (always headless=True; refreshes AccountSessionStore).
                try:
                    with ExitStack() as stack:
                        try:
                            page = self._open_headless_api(lease, claim, token, stack, current)
                        except JournalConflict:
                            raise
                        except Exception as error:
                            self._scene_failed(lease, error)
                            return lease
                        api = driver.from_page(page)
                        try:
                            driver.verify_owner(api, claim['platform_account_uid'])
                            if scope is not None and current():
                                try:
                                    fresh_cookies = scoped(page.context.cookies(), claim['platform'])
                                    if fresh_cookies and current():
                                        self.session_cache.save(scope, fresh_cookies)
                                except Exception as cache_err:
                                    logger.warning('interaction session cache refresh skipped: error_type=%s', type(cache_err).__name__)
                            if not interaction:
                                self._sync_api(lease, claim, current, driver, api)
                            else:
                                self._execute_api_steps(lease, claim, token, current, driver, api, allow_fallback=False)
                        except Exception as error:
                            if interaction and self._human_required(error):
                                self._park_human(lease)
                            else:
                                self._scene_failed(lease, error)
                finally:
                    self._close(lease)
        except ProfileOperationBusy:
            lease.finish('failed', 'profile_unavailable')
        return lease

    def _try_direct_api(self, lease, claim, token, current, driver, scope, snapshot, *, interaction):
        """Return True to fall back to headless BROWSER_API, False if settled/terminal."""
        profile = lease.state['profile']
        try:
            environment = dict(self.bitbrowser.read_request_environment(profile), cookie=snapshot.cookies)
            api = driver.from_environment(environment)
        except Exception:
            return True
        try:
            try:
                driver.verify_owner(api, claim['platform_account_uid'])
            except Exception as error:
                code = getattr(error, 'code', None)
                if code in {'awaiting_human', 'account_mismatch'}:
                    self.session_cache.discard(scope)
                return True
            self.session_cache.verify(scope, snapshot)
            if not current():
                lease.finish('failed', 'agent_interrupted')
                return False
            if not interaction:
                try:
                    self._sync_api(lease, claim, current, driver, api, reraise_fallback=True)
                    return False
                except _BrowserApiFallback:
                    return True
            if not self.cloud.authorize_interaction_scene(token, claim, interaction=True) or not current():
                lease.finish('failed', 'agent_interrupted')
                return False
            fallback = self._execute_api_steps(lease, claim, token, current, driver, api, allow_fallback=True)
            if fallback:
                self.session_cache.discard(scope)
            return fallback
        except ProfileHttpError:
            return True
        finally:
            api.close()

    def _open_headless_api(self, lease, claim, token, stack, current):
        if not current():
            raise _InteractionStopped()
        profile = lease.state['profile']
        self._verify_binding(claim)
        if self.bitbrowser.publication_scene_is_closed(profile, None) is not True:
            raise ProfileOperationBusy('Profile is already open')

        def before_open():
            if not current():
                raise _InteractionStopped()
            lease.save(scene_closed=False, opening=True)
            if not self.cloud.authorize_interaction_scene(token, claim, interaction=lease.state['kind'] == INTERACTION) or not current():
                raise _InteractionStopped()

        endpoint = self.bitbrowser.open_profile_for_check(profile, headless=True, before_open=before_open)
        BrowserSession(endpoint)
        lease.save(endpoint=endpoint)
        return stack.enter_context(self.browser_session_factory(endpoint)).page

    def _sync_api(self, lease, claim, current, driver, api, *, reraise_fallback=False):
        if not current():
            lease.finish('failed', 'agent_interrupted')
            return
        try:
            snapshot = comment_snapshot(driver.read_comments(api, claim))
        except Exception as error:
            code = getattr(error, 'code', None)
            if reraise_fallback and (
                code == 'page_not_ready'
                or (code == 'awaiting_human' and getattr(error, 'auth_refreshable', False) is True)
            ):
                raise _BrowserApiFallback() from error
            lease.finish('failed', self._error_code(error, 'invalid_response'))
            return
        lease.save(outcome=snapshot)

    def _execute_api_steps(self, lease, claim, token, current, driver, api, *, allow_fallback):
        """Execute remaining interaction steps via API. Returns True if caller should fall back to BROWSER_API."""
        receipts = lease.state['results']
        if not current():
            lease.finish('failed', 'agent_interrupted')
            return False
        allowed = self._running(token, lease, receipts)
        results = {step['step']: step for step in receipts}
        for action in claim['actions']:
            step = action['step']
            if results.get(step, {}).get('status') == 'completed':
                continue
            if not allowed or not current():
                lease.finish('failed', 'agent_interrupted')
                return False
            try:
                arguments = action_arguments(action, results)
            except ValueError:
                self._step_failure(lease, step, 'invalid_target', 'failed')
                return False
            lease.save(intent=step)
            if not current():
                self._step_failure(lease, step, 'agent_interrupted', 'failed')
                return False
            try:
                receipt = driver.execute_action(api, claim, **arguments)
            except Exception as error:
                if self._human_required(error):
                    if allow_fallback and getattr(error, 'auth_refreshable', False) is True:
                        # Only pre-write/auth-expiry errors may refresh session via headless BROWSER_API.
                        # Risk/rate-limit/duplicate codes MUST halt immediately without retrying the write.
                        lease.save(intent=None)
                        return True
                    self._park_human(lease)
                    return False
                if getattr(error, 'result_uncertain', None) is not False:
                    self._step_failure(lease, step, 'result_uncertain', 'uncertain')
                else:
                    code = self._error_code(error, 'platform_action_failed')
                    self._step_failure(lease, step, code, 'failed')
                return False
            try:
                results[step] = completion(action, receipt)
            except ValueError:
                self._step_failure(lease, step, 'result_uncertain', 'uncertain')
                return False
            allowed = self._running(token, lease, ordered_results(results))
        lease.finish('completed')
        return False

    def _run_in_scene(self, user, lease, claim, token, current, page):
        if lease.state['outcome'] is not None:
            return
        adapter, bound_url, deadline = None, None, None
        interaction = lease.state['kind'] == INTERACTION
        while True:
            try:
                if not current():
                    raise _InteractionStopped()
                self._verify_binding(claim)
                if adapter is None:
                    adapter = self.adapter_factory(claim['platform'])
                if bound_url is None or bound_url != page.url:
                    if not current():
                        raise _InteractionStopped()
                    adapter.open_work(page, work_url=work_url(claim), platform_work_id=claim['platform_work_id'],
                                      platform_account_uid=claim['platform_account_uid'])
                    bound_url = page.url
            except Exception as error:
                if interaction and self._human_required(error):
                    self._park_human(lease)
                else:
                    if not self._human_pending(lease):
                        self._scene_failed(lease, error)
                    return
            else:
                if not interaction:
                    self._sync(lease, current, page, adapter)
                    return
                if not self._execute(lease, claim, token, current, page, adapter):
                    return
            if deadline is None:
                deadline = time.monotonic() + self.human_timeout
            if not self._await_human(user, lease, claim, token, current, deadline, page):
                return

    @staticmethod
    def _human_required(error):
        return getattr(error, 'code', None) == 'awaiting_human' and getattr(error, 'result_uncertain', None) is False

    @staticmethod
    def _human_pending(lease):
        return (lease.state['outcome'] or {}).get('status') == 'awaiting_human'

    @staticmethod
    def _park_human(lease):
        results = [result for result in lease.state['results'] if result['status'] == 'completed']
        outcome = dict(status='awaiting_human', step_results=results, failure_code='awaiting_human')
        lease.save(intent=None, results=results, outcome=outcome, terminal_ack=False)

    def _await_human(self, user, lease, claim, token, current, deadline, page):
        self._deliver(token, lease)
        if not current() or time.monotonic() >= deadline:
            return False
        # 登录在导航前失败时，给操作者留下可登录的原作品页。
        if page.url == 'about:blank':
            try:
                page.goto(work_url(claim), wait_until='domcontentloaded', timeout=8000)
            except Exception as error:
                logger.warning('interaction human page navigation deferred: error_type=%s', type(error).__name__)
        key = (user, claim['task_id'], claim['item_id'])
        return self.human_scenes.wait(key, token, current, deadline, page)

    def _cooldown(self, deadline, current):
        while current():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            self._stop.wait(min(remaining, .5))

    def _offer_next(self, token, lease, claim):
        ack = self._send(token, lease.state, dict(lease.state['outcome'], scene_closed=False))
        lease.save(terminal_ack=True)
        next_claim = ack.get('next') if ack is not None else None
        if next_claim is None:
            return None
        same_use = ('task_id', 'bit_profile_id', 'bit_main_user_id', 'platform', 'media_account_id', 'platform_account_uid')
        if (all(next_claim.get(key) == claim[key] for key in same_use)
                and next_claim['item_id'] != claim['item_id']
                and next_claim['lease_token'] != claim['lease_token']):
            return next_claim
        logger.warning('interaction handoff identity differed from the retained scene')
        return None

    def _scene_failed(self, lease, error):
        code = self._error_code(error, 'profile_unavailable')
        lease.finish('failed', code)

    def _verify_binding(self, claim):
        profile = claim['bit_profile_id']
        matches = [p for p in self.bitbrowser.scan_profiles().profiles if p.bit_profile_id == profile]
        if len(matches) != 1 or matches[0].main_user_id != claim['bit_main_user_id']:
            raise _InteractionIdentityMismatch()

    def _open(self, lease, claim, token, stack, current):
        if not current():
            raise _InteractionStopped()
        profile = lease.state['profile']
        self._verify_binding(claim)
        if self.bitbrowser.publication_scene_is_closed(profile, None) is not True:
            raise ProfileOperationBusy('Profile is already open')

        def before_open():
            if not current():
                raise _InteractionStopped()
            lease.save(scene_closed=False, opening=True)
            if not self.cloud.authorize_interaction_scene(token, claim, interaction=lease.state['kind'] == INTERACTION) or not current():
                raise _InteractionStopped()

        if lease.state['kind'] == INTERACTION:
            endpoint = self.bitbrowser.open_profile_for_publication(profile, headless=False, before_open=before_open)
        else:
            endpoint = self.bitbrowser.open_profile_for_check(profile, before_open=before_open)
        BrowserSession(endpoint)  # Reject a credential-bearing or non-local endpoint before persisting it.
        lease.save(endpoint=endpoint)
        return stack.enter_context(self.browser_session_factory(endpoint)).page

    @staticmethod
    def _error_code(error, fallback):
        code = getattr(error, 'code', None)
        return code if identifier(code) and len(code) <= 64 and code.isascii() and code.replace('_', '').isalnum() else fallback

    def _execute(self, lease, claim, token, current, page, adapter):
        receipts = lease.state['results']
        resuming = self._human_pending(lease)
        if not current():
            if not resuming:
                lease.finish('failed', 'agent_interrupted')
            return
        if resuming:
            # 恢复授权没有新平台回执。未知应答仍用原暂停包关窗结算。
            ack = self._send(token, lease.state, dict(status='running', scene_closed=False, step_results=receipts))
            if not ack or ack.get('can_execute') is not True:
                return
            lease.save(outcome=None, terminal_ack=False)
            allowed = True
        else:
            allowed = self._running(token, lease, receipts)
        results = {step['step']: step for step in receipts}
        for action in claim['actions']:
            step = action['step']
            if results.get(step, {}).get('status') == 'completed':
                continue
            if not allowed or not current():
                lease.finish('failed', 'agent_interrupted')
                return
            try:
                arguments = action_arguments(action, results)
            except ValueError:
                self._step_failure(lease, step, 'invalid_target', 'failed')
                return
            lease.save(intent=step)
            if not current():
                self._step_failure(lease, step, 'agent_interrupted', 'failed')
                return
            try:
                receipt = adapter.execute_action(page, **arguments)
            except Exception as error:
                if self._human_required(error):
                    self._park_human(lease)
                    return True
                if getattr(error, 'result_uncertain', None) is not False:
                    self._step_failure(lease, step, 'result_uncertain', 'uncertain')
                else:
                    code = self._error_code(error, 'platform_action_failed')
                    self._step_failure(lease, step, code, 'failed')
                return
            try:
                results[step] = completion(action, receipt)
            except ValueError:
                self._step_failure(lease, step, 'result_uncertain', 'uncertain')
                return
            allowed = self._running(token, lease, ordered_results(results))
        lease.finish('completed')

    @staticmethod
    def _step_failure(lease, step, code, status):
        results = {item['step']: item for item in lease.state['results']}
        results[step] = dict(step=step, status='uncertain' if status == 'uncertain' else 'failed',
                             error_code=code, finished_at=utc_now_iso())
        ordered = ordered_results(results)
        lease.save(intent=None, results=ordered, outcome=dict(status=status, step_results=ordered, failure_code=code))

    def _sync(self, lease, current, page, adapter):
        if not current():
            lease.finish('failed', 'agent_interrupted')
            return
        try:
            snapshot = comment_snapshot(adapter.read_comments(page))
        except Exception as error:
            lease.finish('failed', self._error_code(error, 'invalid_response'))
            return
        lease.save(outcome=snapshot)

    def _load_comment_environment(self, user, claim):
        profile_id = claim['bit_profile_id']
        platform = claim['platform']
        env = dict(self.bitbrowser.read_request_environment(profile_id))
        if self.session_cache is not None and user and claim.get('media_account_id'):
            try:
                scope = self.session_cache.scope(str(user), platform, str(claim['media_account_id']), profile_id)
                snap = self.session_cache.load(scope)
                if snap is not None and snap.cookies:
                    env['cookie'] = snap.cookies
            except Exception:
                pass
        return env

    def _run_account_comment_sync(self, token, user, claim, current):
        mode = claim.get('mode')
        platform = claim['platform']
        lease_token = claim['lease_token']
        driver = self.api_driver_factory(platform) if callable(self.api_driver_factory) else None
        if driver is None:
            self._report_account_or_direct_failure(token, claim, 'unsupported_platform', '平台暂不支持 API 评论同步')
            return
        try:
            env = self._load_comment_environment(user, claim)
        except Exception:
            self._report_account_or_direct_failure(token, claim, 'profile_unavailable', '账号浏览器环境暂不可用')
            return
        if not env.get('cookie'):
            self._report_account_or_direct_failure(token, claim, 'awaiting_human', '缺少账号登录态缓存，请人工打开窗口同步')
            return

        try:
            with self.profile_operations.acquire(claim['bit_profile_id']):
                with driver.from_environment(env) as api:
                    if not current():
                        return
                    if mode == 'direct_work':
                        snapshot = comment_snapshot(driver.read_comments(api, claim))
                        self.cloud.report_comment_sync(
                            token,
                            claim['work_id'],
                            dict(snapshot, lease_token=lease_token, scene_closed=True),
                        )
                        return

                    # mode == 'account_page': 1 页账号收件箱 + 仅对勾选且漏网的旧作品按 work_id 串行补拉
                    owner_uid = str(claim.get('platform_account_uid') or '')
                    grouped = api.read_account_comments_page(owner_uid)
                    works = list(claim.get('works') or [])
                    requested_set = {str(wid) for wid in (claim.get('requested_work_ids') or [])}
                    work_batches = []
                    matched_ids = set()
                    for w in works:
                        wid = str(w.get('work_id') or '')
                        pwid = str(w.get('platform_work_id') or '')
                        psub = str(w.get('platform_submission_id') or '')
                        rows = grouped.get(pwid) or (grouped.get(psub) if psub else None)
                        if wid and rows:
                            matched_ids.add(wid)
                            snap = comment_snapshot({'complete': False, 'comments': rows})
                            work_batches.append({'work_id': wid, 'complete': False, 'comments': snap['comments']})

                    fallback_count = 0
                    for w in works:
                        if fallback_count >= 10 or not current():
                            break
                        wid = str(w.get('work_id') or '')
                        if wid not in requested_set or wid in matched_ids:
                            continue
                        fallback_count += 1
                        sub_claim = {
                            'work_id': wid,
                            'platform': platform,
                            'platform_work_id': w.get('platform_work_id', ''),
                            'platform_submission_id': w.get('platform_submission_id', ''),
                            'platform_account_uid': owner_uid,
                            'work_url': w.get('work_url', ''),
                        }
                        try:
                            snap = comment_snapshot(driver.read_comments(api, sub_claim))
                            work_batches.append({'work_id': wid, 'complete': snap['complete'], 'comments': snap['comments']})
                        except Exception as sub_err:
                            code = self._error_code(sub_err, 'page_not_ready')
                            if code in ('awaiting_human', 'rate_limited'):
                                raise
                            logger.warning('comment fallback skipped: work_id=%s code=%s', wid, code)

                    self.cloud.report_account_comment_sync(
                        token,
                        claim['media_account_id'],
                        {'lease_token': lease_token, 'work_batches': work_batches},
                    )
        except ProfileOperationBusy:
            self._report_account_or_direct_failure(token, claim, 'profile_busy', '账号浏览器窗口正被其他任务占用')
        except Exception as error:
            code = self._error_code(error, 'page_not_ready')
            self._report_account_or_direct_failure(token, claim, code, str(error)[:240])

    def _report_account_or_direct_failure(self, token, claim, code, message):
        lease_token = claim['lease_token']
        if claim.get('mode') == 'direct_work':
            self.cloud.report_comment_sync(
                token,
                claim['work_id'],
                {'lease_token': lease_token, 'complete': False, 'comments': [], 'failure_code': code, 'scene_closed': True},
            )
            return
        self.cloud.report_account_comment_sync(
            token,
            claim['media_account_id'],
            {'lease_token': lease_token, 'work_batches': [], 'failure_code': code, 'failure_message': message},
        )


class _InteractionStopped(RuntimeError):
    code = 'agent_interrupted'


class _InteractionIdentityMismatch(RuntimeError):
    code = 'identity_mismatch'


class _BrowserApiFallback(RuntimeError):
    pass
