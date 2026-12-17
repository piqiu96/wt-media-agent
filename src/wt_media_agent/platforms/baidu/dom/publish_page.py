"""Baidu's observed editor through Playwright; a receipt is not public success."""
from __future__ import annotations

import json
import hashlib
import logging
import re
import shutil
import time
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from urllib.parse import parse_qs, parse_qsl, urlsplit

from wt_media_agent.platforms.baidu.dom.selectors import BaiduPublishSelectors
from wt_media_agent.platforms.baidu.identity import read_baidu_identity
from wt_media_agent.platforms.manual_receipt import manual_receipt_id, manual_schedule, watch_manual_receipt
from wt_media_agent.platforms.publish import (
    ExistingPublicationDraft, PublicationAccountActionRequired, PublicationCoverPreviewUnavailable, PublicationInputError,
    ManualPublishReceipt, PublicationScheduleUnavailable, PublishControl, PublishPayload, PublishReceipt, publication_field,
)
from wt_media_agent.runtime.constants import PublishMethod
from wt_media_agent.runtime.fs import write_private_file


logger = logging.getLogger('wt_media_agent.platforms.baidu.publisher')


class PlatformFormError(PublicationInputError):
    pass


class _EditorWaitTimeout(PlatformFormError):
    pass


def validate_schedule_window(scheduled):
    if scheduled is not None and scheduled < datetime.now(scheduled.tzinfo) + timedelta(hours=1):
        raise PublicationScheduleUnavailable('Baidu appointment requires one hour of lead time')


def publication_description(content):
    description = content.get('description')
    topics = content.get('topics', '')
    if not isinstance(description, str) or not description.strip() or not isinstance(topics, str):
        raise PlatformFormError('confirmed publication text is missing')
    value = description + (' ' + topics if topics else '')
    if len(value) > 50:
        raise PlatformFormError('confirmed description and topics exceed the platform editor limit')
    return value


def parse_baidu_topics(topics: str) -> list[str]:
    """Parse confirmed topics string into ordered unique topic names (without '#')."""
    if not isinstance(topics, str) or not topics.strip():
        return []
    raw_tokens = re.findall(r'#([^#\s]+)', topics) if '#' in topics else topics.strip().split()
    names = []
    for token in raw_tokens:
        name = token.strip().strip('#').strip()
        if name and name not in names:
            names.append(name)
    return names


def _normalize_topic_label(text: str) -> str:
    return re.sub(r'\s+', '', (text or '').replace('#', ''))


def _pick_topic_candidate_index(
    topic_name: str,
    candidates: list[tuple[str, str]],
    *,
    exact_only: bool = False,
) -> int | None:
    target = _normalize_topic_label(topic_name)
    if not target or not candidates:
        return None
    for index, (label, read_count) in enumerate(candidates):
        if (read_count or '').strip() == BaiduPublishSelectors.TOPIC_CREATE_LABEL:
            continue
        if _normalize_topic_label(label) == target:
            return index
    if exact_only:
        return None
    min_overlap = min(2, len(target))
    for index, (label, read_count) in enumerate(candidates):
        if (read_count or '').strip() == BaiduPublishSelectors.TOPIC_CREATE_LABEL:
            continue
        norm = _normalize_topic_label(label)
        if not norm:
            continue
        if target in norm or norm in target or len(set(target) & set(norm)) >= min_overlap:
            return index
    return None


def _editor_matches_confirmed_content(actual_text: str, content) -> bool:
    expected = publication_description(content)
    if actual_text == expected:
        return True
    normalize = lambda value: re.sub(r'#([^#\s]+)#', r'#\1', value)
    return normalize(actual_text) == normalize(expected)


def image_upload_file(source: Path) -> Path:
    # Frozen resources use an extensionless private path. Baidu checks the
    # browser file name/MIME; keep the exact bytes and give the copy its type.
    with source.open('rb') as stream:
        magic = stream.read(16)
    if magic.startswith(b'\xff\xd8\xff'):
        suffix = '.jpg'
    elif magic.startswith(b'\x89PNG\r\n\x1a\n'):
        suffix = '.png'
    elif magic[:4] == b'RIFF' and magic[8:12] == b'WEBP':
        suffix = '.webp'
    else:
        raise PlatformFormError('cover image type is not supported')
    target = source.with_name(source.name + '-upload' + suffix)
    shutil.copyfile(source, target)
    target.chmod(0o600)
    return target


def accepted_receipt(capture, expected_description, scheduled_publish_at=None):
    """Read only this editor's one video publish response, never save/upload."""
    if not isinstance(capture, dict) or capture.get('count') != 1:
        raise PlatformFormError('no unique publish request')
    if capture.get('title') != expected_description or capture.get('status') != 200:
        raise PlatformFormError('publish response does not match the confirmed content')
    try:
        body = json.loads(capture['text'])
        if type(body.get('errno')) not in (int, str) or str(body['errno']) != '0':
            raise ValueError('platform refused')
        ret = body['ret']
        if scheduled_publish_at is not None:
            timer = ret.get('timer_time')
            if type(timer) is not int or timer != int(scheduled_publish_at.timestamp()):
                raise ValueError('platform did not confirm the scheduled time')
            value = ret['article_id']
        else:
            value = ret.get('article_id') or ret.get('nid')
        if type(value) is int:
            value = str(value)
        if (not isinstance(value, str) or not value.isascii() or not value.isdecimal()
                or len(value) > 255 or int(value) <= 0 or str(int(value)) != value):
            raise ValueError('invalid receipt')
        return {'platform_work_id': value}
    except (ValueError, TypeError, KeyError, AttributeError):
        raise PlatformFormError('no credible accepted video receipt') from None


class BrowserPublisher:
    def __init__(self, *, timeout=900.0):
        self.page = None
        self.timeout = timeout
        self._stopped = lambda: False
        self._ready = False
        self._submitted = False
        self._manual_handed_off = False
        self._scheduled_publish_at = None
        self._scheduled_post_rejected = False
        self._description = None
        self._expected_topic_ids = ()
        self._topic_search_completed = set()
        self._declaration = None
        self._covers = []
        self._cover_images = []
        self._image_responses = {}
        self._video_media_id = None
        self._video_processed = False
        self._initial_video_covers = []
        self._capture = {'count': 0}
        self._request = None
        self._diagnostic_path = None
        self._protected_page = None

    def _record_failure(self, filename=None):
        # A local, owner-private attempt artifact; never attach it to Cloud
        # reports or logs. Capture errors must not replace the execution error.
        if self._diagnostic_path is None:
            return
        try:
            data = self.page.screenshot(timeout=5000)
            destination = self._diagnostic_path.with_name(filename) if filename else self._diagnostic_path
            write_private_file(destination, data)
            # Structural upload controls only: omit values, text, URLs and
            # file names. This distinguishes replaced/duplicate input nodes.
            controls = self.page.locator('input[type=file]').evaluate_all("""es => es.map(e => ({
                accept:e.accept, disabled:e.disabled,
                ancestors:[e,e.parentElement,e.parentElement?.parentElement,e.parentElement?.parentElement?.parentElement]
                    .filter(Boolean).map(n=>({tag:n.tagName,id:n.id,className:n.className,testId:n.getAttribute('data-testid')}))
            }))""")
            menu_structure = """es => es.map(e => {
                const nodes=[];for(let n=e;n && nodes.length<6;n=n.parentElement){
                    const s=getComputedStyle(n),r=n.getBoundingClientRect();
                    nodes.push({tag:n.tagName,id:n.id,className:n.className,
                        display:s.display,visibility:s.visibility,opacity:s.opacity,pointerEvents:s.pointerEvents,
                        rect:{x:Math.round(r.x),y:Math.round(r.y),width:Math.round(r.width),height:Math.round(r.height)}});
                }return nodes;
            })"""
            details = {'file_inputs':controls,
                'publish_menu':self.page.locator('#home-publish-btn').evaluate_all(menu_structure),
                'video_entry':self.page.get_by_text('发布视频',exact=True).evaluate_all(menu_structure)}
            write_private_file(destination.with_suffix('.json'), json.dumps(details))
        except Exception as error:
            logger.info('baidu_publication_diagnostic outcome=failed error_type=%s', type(error).__name__)

    def _login_challenge_visible(self):
        return self.page.locator('.passMod_dialog-wrapper:visible').evaluate_all("""es => es.some(e => {
          for(let n=e;n;n=n.parentElement){
            const s=getComputedStyle(n);
            if(Number(s.opacity)===0 || n.getAttribute('aria-hidden')==='true')return false;
          }
          return Boolean(e.textContent.trim() || e.querySelector('input:not([type=hidden]),iframe,img,canvas,button,[role=button]'));
        })""")

    def _check(self):
        if self._stopped():
            raise PlatformFormError('publication execution stopped')
        if self.page is None or self.page.is_closed():
            raise PlatformFormError('no owned editor')
        url = urlsplit(self.page.url)
        if not self._submitted and url.scheme == 'https' and url.netloc == 'passport.baidu.com':
            raise PublicationAccountActionRequired(login_status='expired')
        if url.scheme != 'https' or url.netloc != 'baijiahao.baidu.com':
            raise PlatformFormError('editor origin changed')
        if self._login_challenge_visible():
            # Passport can briefly render its shell while an existing login settles.
            settle = time.monotonic() + .75
            while self._login_challenge_visible() and time.monotonic() < settle:
                if self._stopped() or self.page.is_closed():
                    raise PlatformFormError('original editor stopped')
                self.page.wait_for_timeout(100)
            if self._login_challenge_visible():
                if self._submitted:
                    raise PlatformFormError('platform requires human security verification')
                raise PublicationAccountActionRequired(verification=True)
        url = urlsplit(self.page.url)
        if url.scheme != 'https' or url.netloc != 'baijiahao.baidu.com':
            raise PlatformFormError('editor origin changed')
        return url.path

    def _wait(self, condition, *, timeout=None, stage=None, cover_index=None):
        # Fixed internal stage names only: never log editor content, URLs,
        # file paths, or exception messages from the platform/browser.
        if stage:
            logger.info('baidu_publication_wait stage=%s cover_index=%s outcome=started', stage, cover_index)
        deadline = time.monotonic() + (self.timeout if timeout is None else timeout)
        try:
            while True:
                self._check()
                value = condition()
                if value:
                    if stage:
                        logger.info('baidu_publication_wait stage=%s cover_index=%s outcome=completed', stage, cover_index)
                    return value
                if time.monotonic() >= deadline:
                    raise _EditorWaitTimeout('platform editor did not become ready')
                self.page.wait_for_timeout(100)  # dispatch response events while polling
        except Exception as error:
            self._record_failure()
            if stage:
                logger.info('baidu_publication_wait stage=%s cover_index=%s outcome=failed error_type=%s',
                            stage, cover_index, type(error).__name__)
            raise

    def fill_form(self, page, payload, *, stopped, replace_matching_draft=False,
                  on_activity=None, manual=False):
        try:
            return self._fill_form(page, payload, stopped=stopped, replace_matching_draft=replace_matching_draft,
                                   on_activity=on_activity, manual=manual)
        except Exception:
            self._record_failure()
            raise

    def _fill_form(self, page, payload, *, stopped, replace_matching_draft=False,
                   on_activity=None, manual=False):
        from playwright.sync_api import TimeoutError as PlaywrightTimeout

        if self.page is not None:
            raise PlatformFormError('form preparation cannot be replayed')
        self.page, self._stopped = page, stopped
        self._diagnostic_path = payload.video.parent / 'editor-failure.png'
        if stopped():
            raise PlatformFormError('publication stopped before editor')
        self.protect_scene(page)
        page.on('response', self._remember_video_response)
        page.goto('https://baijiahao.baidu.com/builder/rc/home', wait_until='domcontentloaded')
        self._check()
        video_entry = page.get_by_text('发布视频', exact=True)
        home_entry = page.locator('#home-statistic-card').get_by_text('发布视频', exact=True)
        publish_menu = page.locator('#home-publish-btn')
        self._wait(lambda: (home_entry.count() == 1 and home_entry.is_visible())
                   or (video_entry.count() == 1 and video_entry.is_visible())
                   or publish_menu.is_visible(), timeout=min(self.timeout, 15))
        # Transparent collapsed menu items still satisfy is_visible(). Open
        # the observed publish menu whenever it is present before clicking.
        if home_entry.count() == 1 and home_entry.is_visible():
            video_entry = home_entry
        elif publish_menu.is_visible():
            self._check()
            publish_menu.hover(timeout=5000)
            def current_entry():
                popup = page.locator('.cheetah-popover-inner:visible').get_by_text('发布视频', exact=True)
                if popup.count() == 1:
                    return popup if popup.is_visible() else None
                # The home card appears before the asynchronous portal. Never
                # retain a global locator that will start matching both later.
                if page.locator('#home-statistic-card').count():
                    return None
                return video_entry if video_entry.count() == 1 and video_entry.is_visible() else None
            video_entry = self._wait(current_entry, timeout=min(self.timeout, 15))
        self._check()
        # Wait for the portal's actual placement and hit target. Visibility
        # alone can precede placement; auto-scrolling then dismisses the menu.
        try:
            self._wait(lambda: video_entry.evaluate("""e => {
            const r=e.getBoundingClientRect();
            if(r.width<=0 || r.height<=0 || r.left<0 || r.top<0 || r.right>innerWidth || r.bottom>innerHeight) return false;
            const hit=document.elementFromPoint(r.left+r.width/2,r.top+r.height/2);
            return hit===e || e.contains(hit);
            }""", timeout=1000), timeout=min(self.timeout, 15), stage='video_entry_ready')
            self._check()
            video_entry.click(timeout=5000)
        except (_EditorWaitTimeout, PlaywrightTimeout):
            # The hover menu can dismiss itself during the pointer move.
            # The observed video editor route uses the same identity and draft guards.
            if self._check() == '/builder/rc/home':
                page.goto('https://baijiahao.baidu.com/builder/rc/edit?type=videoV2', wait_until='domcontentloaded')
        video_input = page.locator('input[type=file][accept*=".mp4"]')
        self._wait(lambda: self._check() == '/builder/rc/edit' and video_input.count())
        editor = page.locator('[contenteditable=true]')
        prior_sources = None
        if editor.count():
            # Baidu restores an unsent editor across browser restarts. Preserve
            # other drafts; a matching one still needs a fresh video upload,
            # full field verification and the current attempt's submit grant.
            description_matches = editor.count() == 1 and _editor_matches_confirmed_content(
                self._read_editor_text(editor), payload.content
            )
            logger.info('baidu_publication_restored_editor replacement_allowed=%s editor_count=%s description_matches=%s',
                        replace_matching_draft is True, editor.count(), description_matches)
            if replace_matching_draft is not True or not description_matches:
                raise ExistingPublicationDraft('new editor unexpectedly contains a prior video')
            else:
                prior_sources = page.locator('video').evaluate_all('(es) => es.map(e => e.currentSrc || e.src).filter(Boolean)')
                if not prior_sources:
                    raise PlatformFormError('restored video cannot be identified for replacement')
        self._check()
        if prior_sources is not None:
            # The restored editor exposes both Replace and Add-video inputs.
            # Select this video's action, never the separate .cover-add input.
            video_input = page.locator('#cover-tabs-container > :not(.cover-add) input[type=file][accept*=".mp4"]')
        self._initial_video_covers = page.locator('[data-testid=cover-preview] img').evaluate_all('(es)=>es.map(e=>e.src)')
        if on_activity is not None:
            on_activity('upload_video')
        video_input.set_input_files(str(payload.video.resolve()))
        upload_ready = self._processed_video_ready if manual else self._upload_ready
        if prior_sources is not None:
            self._wait(lambda: upload_ready() and page.locator('video').evaluate_all(
                '(es, previous) => es.some(e => (e.currentSrc || e.src) && !previous.includes(e.currentSrc || e.src))',
                prior_sources), stage='restored_video_replaced')
        else:
            self._wait(upload_ready)
        if not manual:
            self._wait(self._video_covers_ready, stage='video_processing_and_initial_covers')
        media_id = self._video_media_id
        if on_activity is not None:
            on_activity('fill_form')
        incomplete = self.fill_fields(page, payload, stopped=stopped, manual=manual)
        if manual:
            self._assert_editor()
            if self._video_media_id != media_id or not self._processed_video_ready():
                raise PlatformFormError('current platform video upload is not confirmed')
        return incomplete

    def _remember_video_response(self, response):
        url = urlsplit(response.url)
        if (response.request.method != 'POST' or url.scheme != 'https'
                or url.netloc != 'baijiahao.baidu.com' or not response.ok
                or url.path not in ('/materialui/video/compuploadvideo', '/pcui/video/process')):
            return
        from playwright.sync_api import Error as BrowserError
        try:
            body = response.json()
        except (ValueError, BrowserError):
            # An unreadable/aborted response never confirms processing.
            return
        if not isinstance(body, dict):
            return
        if url.path == '/materialui/video/compuploadvideo':
            media_id = body.get('mediaId')
            if str(body.get('error_code')) == '0' and type(media_id) in (str, int) and str(media_id):
                self._video_media_id = str(media_id)
                self._video_processed = False
            return
        raw = response.request.post_data or ''
        try:
            request_body = json.loads(raw)
        except ValueError:
            request_body = {key: values[0] for key, values in parse_qs(raw).items() if len(values) == 1}
        data = body.get('data')
        if (isinstance(request_body, dict) and self._video_media_id is not None
                and str(request_body.get('mediaId')) == self._video_media_id
                and body.get('errno') == 0 and isinstance(data, dict)
                and data.get('status') == 'PUBLISHED' and data.get('img_frame')):
            # This status describes video processing, not publication success.
            self._video_processed = True

    def _video_covers_ready(self):
        if not self._upload_ready() or not self._video_processed:
            return False
        return self.page.locator('[data-testid=cover-preview] img').evaluate_all(
            '(es, previous) => es.length === 2 && es.every(e => /^https?:/.test(e.src) && e.complete && e.naturalWidth > 0 && !previous.includes(e.src))',
            self._initial_video_covers)

    def _processed_video_ready(self):
        return self._video_processed and self._video_upload_ready()

    def _video_upload_ready(self):
        upload = self.page.locator('#cover-tabs-container')
        if upload.count() != 1:
            return False
        # Descriptions and their preview may legitimately contain percentages
        # or phrases such as "上传中". Read only the observed video upload area.
        body = upload.inner_text()
        if '上传失败' in body or '转码失败' in body:
            raise PlatformFormError('platform video upload failed')
        if ('上传中' in body or '转码中' in body
                or any(int(pct) < 100 for pct in re.findall(r'(?<!\d)(\d{1,3})\s*%', body))):
            return False
        return True

    def _upload_ready(self):
        return (self._video_upload_ready()
                and self.page.locator('[contenteditable=true]').count() == 1
                and self.page.locator('[data-testid=cover-preview], [data-testid=select-cover]').count() == 2
                and self.page.get_by_role('button', name='发布', exact=True).is_enabled(timeout=1000))

    def _assert_editor(self):
        if self._check() != '/builder/rc/edit':
            raise PlatformFormError('not the video editor')

    def fill_fields(self, page, payload, *, stopped, manual=False):
        if not manual and payload.portrait_cover is None:
            raise PlatformFormError('confirmed portrait cover is missing')
        if self._ready or self._submitted:
            raise PlatformFormError('form preparation cannot be replayed')
        self.page, self._stopped = page, stopped
        self.protect_scene(page)
        self._assert_editor()
        page.on('response', self._remember_image_response)
        page.on('response', self._remember_topic_search_response)
        dialog = page.locator('[role=dialog]:visible')
        incomplete = [] if manual else None
        timeout = min(self.timeout, 15) if manual else self.timeout
        field = partial(publication_field, check=self._assert_editor, incomplete=incomplete,
                        errors=(PlatformFormError, PublicationCoverPreviewUnavailable, PublicationScheduleUnavailable))
        with field('页面提示'):
            onboarding = page.get_by_role('button', name='我知道了', exact=True).filter(visible=True)
            for _ in range(4):
                if not onboarding.count() or not onboarding.first.evaluate(
                        "e => getComputedStyle(e).opacity !== '0' && getComputedStyle(e).pointerEvents !== 'none'"):
                    break
                self._check()
                onboarding.click(timeout=5000)
        with field('作品描述与话题'):
            self._fill_description_and_topics(payload.content)
        with field('创作声明'):
            self._declaration = payload.content.get('declaration')
            if not isinstance(self._declaration, str) or not self._declaration:
                raise PlatformFormError('confirmed declaration is missing')
            page.get_by_placeholder('请选择创作声明', exact=True).click(timeout=5000)
            dialog.get_by_text(self._declaration, exact=True).click(timeout=5000)
            self._check()
            dialog.get_by_role('button', name='确定', exact=True).click(timeout=5000)
            self._wait(lambda: page.get_by_placeholder('请选择创作声明', exact=True).input_value() == self._declaration,
                       timeout=timeout)
        for index, (label, source) in enumerate((('横版封面', payload.cover), ('竖版封面', payload.portrait_cover))):
            with field(label, errors=(PlatformFormError, PublicationCoverPreviewUnavailable, OSError)):
                self._fill_cover(index, source, dialog, timeout=timeout)
        with field('预约时间'):
            self._scheduled_publish_at = payload.scheduled_publish_at
            if manual:
                validate_schedule_window(self._scheduled_publish_at)
            self._fill_schedule()
            if manual:
                self._assert_schedule()
        if not incomplete:
            self._ready = True
            with field('发布信息核对'):
                self._assert_form()
        return incomplete

    def _remember_topic_search_response(self, response):
        url = urlsplit(response.url)
        if (url.scheme != 'https' or url.netloc != 'baijiahao.baidu.com'
                or url.path != BaiduPublishSelectors.TOPIC_SEARCH_PATH or not response.ok):
            return
        query = (parse_qs(url.query).get('content') or [''])[0].strip()
        if query:
            self._topic_search_completed.add(_normalize_topic_label(query))

    @staticmethod
    def _read_editor_text(editor) -> str:
        return editor.evaluate("e => (e.textContent || '').replace(/\\u200b/g, '').replace(/\\u00a0/g, ' ')")

    @staticmethod
    def _read_blue_topic_ids(editor) -> tuple[str, ...]:
        return tuple(editor.locator(BaiduPublishSelectors.TOPIC_TAG).evaluate_all(
            "es => es.map(e => (e.getAttribute('data-tag-id') || '').trim())"
        ))

    @staticmethod
    def _move_caret_to_end(editor) -> None:
        editor.evaluate("""el => {
            el.focus();
            const range = document.createRange();
            range.selectNodeContents(el);
            range.collapse(false);
            const sel = window.getSelection();
            sel.removeAllRanges();
            sel.addRange(range);
        }""")

    @staticmethod
    def _read_topic_candidates(items) -> list[tuple[str, str]]:
        return items.evaluate_all("""(nodes, selectors) => nodes.map(node => {
            const nameEl = node.querySelector(selectors.name);
            const countEl = node.querySelector(selectors.count);
            return [
                (nameEl ? nameEl.textContent : node.textContent || '').trim(),
                (countEl ? countEl.textContent : '').trim(),
            ];
        })""", {
            'name': BaiduPublishSelectors.TOPIC_ITEM_NAME,
            'count': BaiduPublishSelectors.TOPIC_ITEM_READ_COUNT,
        })

    def _fill_description_and_topics(self, content) -> None:
        publication_description(content)
        body = content['description']
        topic_names = parse_baidu_topics(content.get('topics', ''))
        editor = self.page.locator(BaiduPublishSelectors.DESCRIPTION_EDITOR)
        self._check()
        editor.fill(body)
        if not topic_names:
            self._description = self._read_editor_text(editor)
            self._expected_topic_ids = ()
            return
        for topic_name in topic_names:
            self._check()
            self._select_one_topic(editor, topic_name)
        actual_text = self._read_editor_text(editor)
        if not actual_text.startswith(body):
            raise PlatformFormError('confirmed description was altered while selecting topics')
        self._description = actual_text
        self._expected_topic_ids = self._read_blue_topic_ids(editor)
        logger.info('baidu_publication_topics expected=%s matched_blue=%s',
                    len(topic_names), len(self._expected_topic_ids))

    def _select_one_topic(self, editor, topic_name: str) -> None:
        normalized_target = _normalize_topic_label(topic_name)
        before_tags = editor.locator(BaiduPublishSelectors.TOPIC_TAG).count()
        self._topic_search_completed.discard(normalized_target)
        self._move_caret_to_end(editor)
        self.page.keyboard.type(f' #{topic_name}', delay=30)
        items = self.page.locator(BaiduPublishSelectors.TOPIC_ITEM)
        deadline = time.monotonic() + min(self.timeout, 3.0)
        search_settled_at = None
        chosen_index = None
        while True:
            self._check()
            candidates = self._read_topic_candidates(items)
            exact = _pick_topic_candidate_index(topic_name, candidates, exact_only=True)
            if exact is not None:
                chosen_index = exact
                break
            if normalized_target in self._topic_search_completed:
                if search_settled_at is None:
                    search_settled_at = time.monotonic() + 0.15
                elif time.monotonic() >= search_settled_at:
                    chosen_index = _pick_topic_candidate_index(topic_name, candidates, exact_only=False)
                    break
            if time.monotonic() >= deadline:
                chosen_index = _pick_topic_candidate_index(topic_name, candidates, exact_only=False)
                break
            self.page.wait_for_timeout(100)
        if chosen_index is not None:
            self._check()
            items.nth(chosen_index).click(timeout=5000)
            tag_deadline = time.monotonic() + min(self.timeout, 2.0)
            while time.monotonic() < tag_deadline:
                self._check()
                if editor.locator(BaiduPublishSelectors.TOPIC_TAG).count() > before_tags and items.count() == 0:
                    return
                self.page.wait_for_timeout(100)
        elif items.count() > 0:
            self.page.keyboard.press('Escape')

    def _fill_cover(self, index, source, dialog, *, timeout):
        page = self.page
        if source is None:
            raise PlatformFormError('confirmed cover is missing')
        upload = image_upload_file(source)
        self._check()
        cover_control = page.locator('[data-testid=cover-preview], [data-testid=select-cover]').nth(index)
        cover_control.click(timeout=5000)
        dialog.wait_for(state='visible', timeout=5000)
        file_input = dialog.locator('input[type=file][accept="image/*"]').last
        # The modal also creates blob thumbnails from the uploaded video.
        # Only a decoded image in this file input's upload control proves
        # that the selected local cover was read successfully.
        upload_control = file_input.locator('..')
        previous = upload_control.locator('img').evaluate_all('(es) => es.map(e => e.src)')
        crop_preview = dialog.locator('#drawCoverTab-preview img')
        previous_crop = crop_preview.evaluate_all('(es) => es.map(e => e.src)')
        self._check()
        file_input.set_input_files(str(upload.resolve()))
        try:
            self._wait(lambda: upload_control.locator('img').evaluate_all(
                '(es, previous) => es.some(e => e.src.startsWith("blob:") && !previous.includes(e.src) && e.complete && e.naturalWidth > 0)', previous),
                timeout=min(self.timeout, 15), stage='cover_upload_decode', cover_index=index)
        except _EditorWaitTimeout:
            raise PublicationCoverPreviewUnavailable() from None
        # 「确定」在上传缩略图解码后就可点，但实际提交的是异步生成的裁剪图。
        # 等右侧预览换成本次上传的裁剪结果，避免提交空裁剪或旧视频帧。
        self._wait(lambda: crop_preview.evaluate_all(
            '(es, previous) => es.length === 1 && es[0].src.startsWith("blob:") && !previous.includes(es[0].src) && es[0].complete && es[0].naturalWidth > 0',
            previous_crop), timeout=min(self.timeout, 15), stage='cover_crop_ready', cover_index=index)
        self._record_failure(filename=f'cover-selection-{index}.png')
        self._check()
        def selected_cover_processed(response):
            url = urlsplit(response.url)
            return (response.request.method == 'POST' and url.scheme == 'https'
                    and url.netloc == 'baijiahao.baidu.com'
                    and url.path == '/pcui/picture/processproxy')
        with page.expect_response(selected_cover_processed, timeout=timeout * 1000) as processed:
            dialog.get_by_role('button', name='确定', exact=True).click(timeout=5000)
        response = processed.value
        try:
            data = response.json() if response.ok else {}
        except ValueError as error:
            raise PlatformFormError('selected cover upload was not confirmed') from error
        result = data.get('ret') if isinstance(data, dict) and data.get('errno') == 0 else None
        expected_source = result.get('url') if isinstance(result, dict) else None
        try:
            parsed = urlsplit(expected_source) if isinstance(expected_source, str) else None
            if parsed is None or parsed.scheme not in ('https', 'http') or not parsed.hostname:
                raise ValueError('missing valid cover URL')
        except ValueError as error:
            raise PlatformFormError('selected cover upload was not confirmed') from error
        self._wait(lambda: dialog.count() == 0, timeout=timeout, stage='cover_dialog_closed', cover_index=index)
        preview = cover_control.locator('img')
        source_kind = preview.evaluate_all("(es) => es.length !== 1 ? 'missing_or_multiple' : es[0].src.startsWith('blob:') ? 'temporary' : es[0].src.startsWith('https://') || es[0].src.startsWith('http://') ? 'uploaded' : 'other'")
        logger.info('baidu_publication_cover_preview cover_index=%s source_kind=%s', index, source_kind)
        # Baidu first renders a local blob, then replaces it with the
        # uploaded cover URL. Freeze only the decoded network image in this
        # exact slot matching the selected upload response. Recommended images
        # and temporary previews cannot confirm the selected local file.
        # Missing images keep polling without hiding later stop signals.
        value = self._wait(lambda: preview.evaluate_all(
            '(es, expected) => es.length === 1 && es[0].src.replace(/^http:/, "https:") === expected.replace(/^http:/, "https:") && es[0].complete && es[0].naturalWidth > 0 ? es[0].src : null',
            expected_source), timeout=timeout, stage='cover_preview_replaced', cover_index=index)
        self._covers.append(value)
        self._cover_images.append(self._cover_image(preview))

    def _schedule_dialog(self):
        return self.page.locator('[role=dialog]:visible').filter(
            has=self.page.get_by_text('定时发文', exact=True))

    def _schedule_controls(self):
        return self._schedule_dialog().locator('div.select-wrap:visible')

    def _topic_confirmation(self):
        return self.page.locator('[role=dialog]:visible').filter(
            has=self.page.get_by_text('作品描述中存在未匹配的话题/@内容', exact=True))

    def _schedule_options(self):
        scheduled = self._scheduled_publish_at
        return (re.compile(rf'^0?{scheduled.month}月0?{scheduled.day}日$'),
                re.compile(rf'^0?{scheduled.hour}点$'),
                re.compile(rf'^0?{scheduled.minute}分$'))

    def _fill_schedule(self):
        if self._scheduled_publish_at is None:
            return
        toggle = self.page.locator('.op-btn-outter-content').filter(
            has=self.page.get_by_text('定时发布', exact=True)).locator('button:visible')
        controls = self._schedule_controls()
        if controls.count() == 0:
            toggle.click(timeout=5000)
            confirmation = self._topic_confirmation()
            self._wait(lambda: controls.count() == 3 or confirmation.count() == 1, timeout=5)
            if confirmation.count() == 1:
                # 打开预约面板也可能触发话题确认。保留冻结文案，投稿拦截仍生效。
                self._check()
                confirmation.get_by_role('button', name='不处理', exact=True).click(timeout=5000)
        self._wait(lambda: controls.count() == 3, timeout=5)
        for index, value in enumerate(self._schedule_options()):
            self._check()
            control = controls.nth(index)
            if not value.fullmatch(control.inner_text(timeout=5000).strip()):
                control.click(timeout=5000)
                self._select_schedule_option(value)

    def _select_schedule_option(self, value):
        options = self.page.locator('.rc-virtual-list:visible')
        option = options.locator('.cheetah-select-item-option').get_by_text(value, exact=True)
        holder = options.locator('.rc-virtual-list-holder:visible')
        scanning = False

        def find_option():
            nonlocal scanning
            if option.count():
                return True
            if holder.count() != 1:
                return False
            # 虚拟列表可能从当前值附近展开。从顶部开始，每步保留重叠行。
            moved = holder.evaluate('''(node, scanning) => {
                const start = node.scrollTop;
                node.scrollTop = !scanning && start > 0 ? 0
                    : start + Math.max(1, Math.floor(node.clientHeight * 0.8));
                return node.scrollTop !== start;
            }''', scanning, timeout=1000)
            if scanning and not moved:
                raise PublicationScheduleUnavailable('Baidu picker does not offer the frozen appointment')
            scanning = True
            return False

        try:
            self._wait(find_option, timeout=5, stage='schedule_option')
        except _EditorWaitTimeout as error:
            raise PublicationScheduleUnavailable('Baidu picker did not show the frozen appointment') from error
        self._check()
        option.click(timeout=5000)

    def _assert_schedule(self, *, allow_closed=False):
        controls = self._schedule_controls()
        count = controls.count()
        if count == 0 and (self._scheduled_publish_at is None or allow_closed):
            return
        if self._scheduled_publish_at is not None and count == 3 and all(
                expected.fullmatch(controls.nth(index).inner_text(timeout=5000).strip())
                for index, expected in enumerate(self._schedule_options())):
            return
        raise PlatformFormError('百家号定时发布时间与任务不一致')

    def _remember_image_response(self, response):
        if (response.request.resource_type != 'image'
                and not response.headers.get('content-type', '').lower().startswith('image/')):
            return
        self._image_responses[response.url] = response
        previous = response.request.redirected_from
        while previous is not None:
            self._image_responses[previous.url] = response
            previous = previous.redirected_from

    def _observed_image_response(self, source):
        url = urlsplit(source)._replace(fragment='')
        response = self._image_responses.get(url.geturl())
        # Chromium upgrades mixed-content images before issuing the request.
        # The DOM can retain http: while only the exact https: URL was loaded.
        if response is None and url.scheme == 'http':
            response = self._image_responses.get(url._replace(scheme='https').geturl())
        return response

    def _cover_image(self, image):
        # Baidu may replace the preview with an HTTP image. Accept only a
        # response already observed in this browser; never fetch it on the host.
        # Reuse the image this browser already loaded, including its Profile
        # proxy/session. URL rotation is allowed only for identical image bytes.
        # Hashes stay in memory; no image/URL enters reports or logs.
        previous_state = None
        def loaded_source():
            nonlocal previous_state
            state = image.evaluate('(e) => ({source:e.src, ready:e.complete && e.naturalWidth > 0})')
            source = state['source']
            kind = (urlsplit(source).scheme if source.startswith(('https://', 'http://')) else 'local' if source.startswith(('data:image/', 'blob:')) else 'other')
            observed = self._observed_image_response(source) is not None
            signature = (kind, state['ready'], observed)
            if signature != previous_state:
                logger.info('baidu_publication_cover_source kind=%s decoded=%s response_observed=%s', *signature)
                previous_state = signature
            if not state['ready']:
                return None
            if source.startswith(('data:image/', 'blob:')):
                return source
            if source.startswith(('https://', 'http://')) and observed:
                return source
            return None
        source = self._wait(loaded_source, timeout=min(self.timeout, 10), stage='cover_image_loaded')
        if source.startswith(('data:image/', 'blob:')):
            # The editor can replace an uploaded image with its local copy.
            # Read bytes in the owning page, without another network request.
            return bytes(image.evaluate("""async e => {
                const response = await fetch(e.src);
                if (!response.ok || !(response.headers.get('content-type') || '').startsWith('image/')) throw new Error('invalid cover image');
                const data = await response.arrayBuffer();
                if (!data.byteLength || data.byteLength > 32 * 1024 * 1024) throw new Error('invalid cover size');
                return Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256', data)));
            }"""))
        response = self._observed_image_response(source)
        if not source.startswith(('https://', 'http://')) or response is None:
            raise PlatformFormError('uploaded cover response was not observed')
        if not response.ok or not response.headers.get('content-type', '').lower().startswith('image/'):
            raise PlatformFormError('confirmed cover cannot be read')
        data = response.body()
        if not data or len(data) > 32 * 1024 * 1024:
            raise PlatformFormError('confirmed cover image is invalid')
        return hashlib.sha256(data).digest()

    def _assert_form(self, *, expected_dialog=None):
        if not self._ready or self._check() != '/builder/rc/edit' or len(self._covers) != 2:
            raise PlatformFormError('form was not fully verified')
        if not self._upload_ready():
            raise PlatformFormError('platform video upload is not complete')
        self._assert_schedule(allow_closed=expected_dialog is not None)
        page = self.page
        dialogs = page.locator('[role=dialog]:visible')
        expected = self._schedule_dialog() if self._scheduled_publish_at else None
        expected_count = expected.count() if expected is not None else 0
        if expected_dialog is not None:
            dialog_changed = expected_dialog.count() != 1 or dialogs.count() != expected_count + 1
        else:
            dialog_changed = expected_count > 1 or dialogs.count() != expected_count
        editor = page.locator(BaiduPublishSelectors.DESCRIPTION_EDITOR)
        text_changed = self._read_editor_text(editor) != self._description
        topics_changed = self._read_blue_topic_ids(editor) != self._expected_topic_ids
        declaration_changed = page.get_by_placeholder('请选择创作声明', exact=True).input_value() != self._declaration
        images = page.locator('[data-testid=cover-preview] img')
        covers_changed = (images.count() != 2 or len(self._cover_images) != 2
                          or [self._cover_image(images.nth(index)) for index in range(2)] != self._cover_images)
        if text_changed or topics_changed or declaration_changed or covers_changed or dialog_changed:
            # Identify the failing invariant without exposing content or signed URLs.
            logger.info('baidu_publication_form_check text_changed=%s declaration_changed=%s covers_changed=%s dialog_changed=%s topics_changed=%s',
                        text_changed, declaration_changed, covers_changed, dialog_changed, topics_changed)
            raise PlatformFormError('confirmed form changed before submission')

    @staticmethod
    def _is_publish(request):
        url = urlsplit(request.url)
        return (request.method == 'POST' and url.scheme == 'https' and url.netloc == 'baijiahao.baidu.com'
                and url.path == '/pcui/article/publish' and parse_qs(url.query).get('type') == ['video'])

    def _matches_scheduled_post(self, request):
        if self._scheduled_publish_at is None or not self._is_publish(request):
            return False
        raw = request.post_data
        if not raw:
            return False
        media_type = request.headers.get('content-type', '').partition(';')[0].strip().lower()
        if media_type != 'application/x-www-form-urlencoded':
            return False
        try:
            pairs = parse_qsl(raw, keep_blank_values=True, strict_parsing=True, errors='strict')
        except ValueError:
            return False
        titles = [value for key, value in pairs if key == 'title']
        times = [value for key, value in pairs if key == 'timer_time']
        return titles == [self._description] and times == [str(int(self._scheduled_publish_at.timestamp()))]

    def _assert_scheduled_post_not_rejected(self):
        if self._scheduled_post_rejected:
            raise PlatformFormError('百家号定时发布请求的模式或时间无法核实，已阻止发送')

    def observe_manual_receipt(self, page, control, start):
        # 投稿协议没有可依赖的成片摘要。把交接时的唯一视频源和
        # 文件选择变更一起绑定到原文档，允许用户修改文案和预约时间。
        video = page.evaluate_handle("""() => {
            const sources = () => [...new Set([...document.querySelectorAll('video')]
                .map(video => video.currentSrc || video.src).filter(Boolean))];
            const initial = sources();
            let replaced = false;
            document.addEventListener('change', event => {
                const input = event.target;
                if (input instanceof HTMLInputElement && input.type === 'file'
                    && input.closest('#cover-tabs-container')) replaced = true;
            }, {capture: true});
            return () => initial.length === 1 && !replaced && sources().length === 1
                && sources()[0] === initial[0];
        }""")

        def match(request):
            if not video.evaluate('same => same()'):
                return None
            raw = request.post_data or ''
            if raw.lstrip().startswith('{'):
                pairs = json.loads(raw, object_pairs_hook=list)
            else:
                pairs = parse_qsl(raw, keep_blank_values=True, strict_parsing=True)
            times = [value for key, value in pairs if key == 'timer_time']
            if not times or times == [''] or times == ['0'] or times == [0]:
                return 0
            if len(times) != 1 or not re.fullmatch(r'[1-9][0-9]{0,11}', str(times[0])):
                return None
            return manual_schedule(int(times[0]))

        def receipt(response, scheduled):
            if response.status != 200:
                return None
            body = response.json()
            if not isinstance(body, dict) or str(body.get('errno')) != '0':
                return None
            ret = body.get('ret')
            article_id = manual_receipt_id(ret.get('article_id')) if isinstance(ret, dict) else None
            if article_id is None:
                return False
            timer = manual_schedule(ret.get('timer_time', 0))
            if scheduled is None or timer != scheduled:
                return False
            return ManualPublishReceipt(article_id, scheduled)

        def handoff():
            self._manual_handed_off = True
            page.unroute(*self._publish_route)
            start()

        watch_manual_receipt(page, control, origin='https://baijiahao.baidu.com', account_cookies={'BDUSS', 'STOKEN'},
                             is_publish=self._is_publish, match_request=match,
                             read_receipt=receipt, start=handoff)

    def protect_scene(self,page):
        if self._protected_page is page:
            return
        if self._protected_page is not None:
            raise PlatformFormError('original publication scene cannot be replaced')
        self._protected_page=page
        def requested(request):
            if not self._submitted or not self._is_publish(request):
                return
            self._capture['count'] += 1
            if self._capture['count'] != 1:
                return
            self._request = request
            raw = request.post_data or ''
            try:
                data = json.loads(raw) if raw.lstrip().startswith('{') else {k: v[0] for k, v in parse_qs(raw).items()}
                self._capture['title'] = data.get('title')
            except (ValueError, TypeError, AttributeError):
                pass

        def responded(response):
            if response.request is self._request:
                try:
                    self._capture.update(status=response.status, text=response.text()[:1000000])
                except Exception:
                    pass  # response loss leaves an unknown result, never permission to resubmit
        forwarded = 0
        stopped = False

        def guard(route):
            nonlocal forwarded, stopped
            request = route.request
            scheduled_post = self._scheduled_publish_at is not None and request.method == 'POST'
            if self._manual_handed_off or not (scheduled_post or self._is_publish(request)):
                route.fallback()
            elif not self._submitted or forwarded or stopped or self._scheduled_post_rejected:
                route.abort()
            elif scheduled_post and not self._matches_scheduled_post(request):
                self._scheduled_post_rejected = True
                route.abort()
            elif self._stopped():
                stopped = True
                route.abort()
            else:
                forwarded += 1
                route.fallback()

        self._publish_route = (re.compile(r'^https://baijiahao\.baidu\.com/pcui/article/publish(?:\?.*)?$'), guard)
        page.route(*self._publish_route)
        page.on('request', requested)
        page.on('response', responded)

    def _submit_button(self):
        if self._scheduled_publish_at:
            return self._schedule_dialog().get_by_role('button', name='定时发布', exact=True)
        return self.page.get_by_role('button', name='发布', exact=True)

    def submit(self):
        if self._submitted:
            raise PlatformFormError('final submission cannot be repeated')
        self._assert_form()
        self._submitted = True
        self._submit_button().click(timeout=5000)
        confirmation = self._topic_confirmation()
        self._wait(lambda: self._scheduled_post_rejected or self._capture['count'] or confirmation.count() == 1,
                   timeout=15)
        self._assert_scheduled_post_not_rejected()
        if not self._capture['count']:
            # Keep the confirmed literal text; automatic matching can replace
            # topics or mentions. Continue this click, never click Publish again.
            self._assert_form(expected_dialog=confirmation)
            confirmation.get_by_role('button', name='不处理', exact=True).click(timeout=5000)

    def read_receipt(self):
        if not self._submitted:
            raise PlatformFormError('no submission by this publisher')
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            self._assert_scheduled_post_not_rejected()
            if self._capture.get('text') is not None:
                return accepted_receipt(self._capture, self._description, self._scheduled_publish_at)
            if self.page.is_closed():
                break
            self.page.wait_for_timeout(100)
        raise PlatformFormError('platform receipt is unknown')
