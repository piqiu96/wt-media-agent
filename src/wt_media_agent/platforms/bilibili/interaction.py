"""Bilibili work interactions through one verified browser scene."""
from contextlib import contextmanager
from datetime import datetime, timezone
import re
from time import monotonic
from urllib.parse import urlsplit

from wt_media_agent.clients.bilibili.publication import BilibiliPublicationError, work_url as av_url
from wt_media_agent.platforms.bilibili.identity import read_bilibili_identity


class InteractionBrowserError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.result_uncertain = code == 'result_uncertain'


_POSTS = {'first_comment', 'supplement_comment', 'reply'}
_MODERATION = {'pin', 'unpin', 'delete'}
_COMMENT_ACTIONS = _POSTS | _MODERATION
_DECIMAL_ID = re.compile(r'[1-9][0-9]{0,39}\Z')
_HTML_ID = re.compile(r'[a-zA-Z][a-zA-Z0-9_-]{0,79}\Z')
_MAX_COMMENT_PAGE_LOADS = 12
_LOAD_MORE_COMMENTS = '加载更多'


def _is_id(value):
    return isinstance(value, str) and _DECIMAL_ID.fullmatch(value) is not None


def _one(locator, code='ambiguous_target'):
    if locator.count() != 1 or not locator.is_visible():
        raise InteractionBrowserError(code, '互动页面未提供唯一可见的目标')
    return locator


def _fresh_status(scope, attribute, target, label):
    receipt = scope.locator(f'[role=status][{attribute}="{target}"]:visible').filter(
        has_text=re.compile(rf'^{label}$'))
    if receipt.count():
        raise InteractionBrowserError('ambiguous_target', '目标留有上一次操作的回执')
    return receipt


class _BrowserInteractionAdapter:
    """页面及窗口由运行器持有，平台类仅维护已核实的页面绑定。"""

    def __init__(self, *, timeout_ms=8000):
        self.timeout_ms = timeout_ms
        self._page = None
        self._uncertain_page = None

    def open_work(self, page, *, work_url, platform_work_id, platform_account_uid):
        self._page = None
        if page is self._uncertain_page:
            raise InteractionBrowserError('result_uncertain', '原互动现场有待核实的操作回执')
        if not _is_id(platform_work_id) or not _is_id(platform_account_uid):
            raise InteractionBrowserError('invalid_target', '作品 ID 或原作者 UID 无效')
        target = self._navigation_url(work_url, platform_work_id)
        with self._scene_errors(page):
            self._check_open(page)
            self._verify_identity(page, platform_account_uid)
            response = page.goto(target, wait_until='domcontentloaded', timeout=self.timeout_ms)
            self._check_protection(page)
            if response is not None and response.status in {401, 403, 429}:
                raise InteractionBrowserError('awaiting_human', '平台要求登录、验证或限制了访问')
            if response is None or response.status != 200:
                raise InteractionBrowserError('page_not_ready', '平台未返回可用的作品页面')
            self._verify_work(page, platform_work_id, platform_account_uid)
        self._page = page
        self._work_id = platform_work_id
        self._uid = platform_account_uid

    @staticmethod
    def _check_open(page):
        if page.is_closed():
            raise InteractionBrowserError('scene_closed', '原互动页面已关闭')

    @contextmanager
    def _scene_errors(self, page):
        from playwright.sync_api import Error as PlaywrightError

        try:
            yield
        except PlaywrightError:
            self._check_open(page)
            raise InteractionBrowserError('page_not_ready', '互动页面暂时无法读取或操作') from None

    def _check_protection(self, page):
        if urlsplit(page.url).hostname in self._login_hosts or page.locator(self._challenge).count():
            raise InteractionBrowserError('awaiting_human', '平台页面要求登录或人工安全验证')

    def _verify_identity(self, page, uid):
        try:
            identity = self._identity_reader(None, browser_context=page.context)
        except (TypeError, ValueError, AttributeError):
            raise InteractionBrowserError('account_unverified', '平台账号接口未返回有效身份') from None
        if identity['login_status'] in {'not_logged_in', 'expired'}:
            raise InteractionBrowserError('awaiting_human', '原发布账号未登录或登录已失效')
        if identity['login_status'] != 'normal':
            raise InteractionBrowserError('account_unverified', '平台账号接口未返回有效身份')
        if identity['platform_account_id'] != uid:
            raise InteractionBrowserError('account_mismatch', '窗口当前账号与原发布账号不一致')

    def _verify_work(self, page, work_id, uid):
        self._check_open(page)
        self._check_protection(page)
        if not self._matches_work(page, work_id):
            raise InteractionBrowserError('invalid_target', '浏览器作品地址与任务中的作品不一致')
        authors = page.locator(self._author)
        authors.first.wait_for(state='visible', timeout=self.timeout_ms)
        if self._author_uid(_one(authors, 'account_unverified')) != uid:
            raise InteractionBrowserError('account_mismatch', '页面未确认该作品由原发布账号拥有')
        self._check_protection(page)
        if not self._matches_work(page, work_id):
            raise InteractionBrowserError('invalid_target', '互动页面已离开原作品')

    def _check_scene(self, page):
        self._check_open(page)
        if page is self._uncertain_page:
            raise InteractionBrowserError('result_uncertain', '原互动现场有待核实的操作回执')
        if page is not self._page:
            raise InteractionBrowserError('invalid_target', '当前互动页面尚未绑定作品')
        self._verify_work(page, self._work_id, self._uid)

    def _comments(self, page):
        return _one(page.locator(self._surface), 'page_not_ready')

    def _feed(self, surface):
        return _one(surface.locator(':scope > [role=feed][aria-busy="false"]'), 'page_not_ready')

    def _comment_dom(self, feed):
        return feed.evaluate('''(feed, {key, loadMoreLabel}) => {
            const rows = [...feed.querySelectorAll('[role=article]')];
            const direct = (element, selector) => [...element.querySelectorAll(`:scope > ${selector}`)];
            const articles = element => direct(element, '[role=article]');
            const visible = element => element.getClientRects().length > 0 &&
                getComputedStyle(element).visibility === 'visible' &&
                !element.closest('[hidden], [aria-hidden="true"]');
            const hasLoadMore = list => Boolean(list.id &&
                direct(list.parentElement, 'button[type="button"][aria-controls]').some(button =>
                    button.getAttribute('aria-controls') === list.id && visible(button) &&
                    (button.getAttribute('aria-label') ?? button.innerText).trim() === loadMoreLabel));
            const comments = rows.map(row => {
                const parent = row.parentElement.closest('[role=article]');
                const authors = direct(row, '.comment-author');
                const contents = direct(row, '.comment-content');
                const dates = direct(row, 'time[datetime]');
                const replyFeeds = direct(row, '[role=feed]');
                const replies = replyFeeds.length === 1 ? articles(replyFeeds[0]) : [];
                const replyCount = String(replies.length);
                const repliesComplete = replyFeeds.length <= 1 &&
                    row.getAttribute('data-reply-count') === replyCount &&
                    (!replyFeeds.length || (replyFeeds[0].getAttribute('aria-setsize') === replyCount &&
                        !hasLoadMore(replyFeeds[0])));
                return {id: row.getAttribute(key), parent: parent ? parent.getAttribute(key) : '',
                    direct: row.parentElement === feed ||
                        (parent && row.parentElement.parentElement === parent
                            && row.parentElement.getAttribute('role') === 'feed'),
                    author: authors.length === 1 ? authors[0].innerText : null,
                    content: contents.length === 1 ? contents[0].innerText : null,
                    date: dates.length === 1 ? dates[0].getAttribute('datetime') : null,
                    pinned: row.getAttribute('data-pinned'), visible: visible(row),
                    repliesComplete, replyAuthors: replies.map(reply => reply.getAttribute('data-author-uid'))};
            });
            const busy = feed.getAttribute('aria-busy') !== 'false' ||
                Boolean(feed.querySelector('[role=feed]:not([aria-busy="false"])'));
            const incompleteFeeds = [feed, ...feed.querySelectorAll('[role=article] > [role=feed]')]
                .flatMap(list => {
                    const total = list.getAttribute('aria-setsize');
                    const ids = articles(list).map(row => row.getAttribute(key));
                    if (!visible(list) || !hasLoadMore(list) || !/^[1-9][0-9]*$/.test(total) || Number(total) <= ids.length ||
                        (list !== feed && list.parentElement.getAttribute('data-reply-count') !== total)) return [];
                    return [{id: list.id, total, ids}];
                });
            return {comments, complete: feed.getAttribute('aria-setsize') === String(articles(feed).length) &&
                !hasLoadMore(feed), busy, incompleteFeeds};
        }''', {'key': self._comment_id, 'loadMoreLabel': _LOAD_MORE_COMMENTS}, timeout=self.timeout_ms)

    def _read_comment_pages(self, page, surface, feed):
        from playwright.sync_api import TimeoutError as PlaywrightTimeout

        snapshot = self._comment_dom(feed)
        deadline = monotonic() + self.timeout_ms / 1000
        unavailable = set()
        for _ in range(_MAX_COMMENT_PAGE_LOADS):
            if snapshot['busy']:
                break
            for evidence in snapshot['incompleteFeeds']:
                feed_id = evidence['id']
                if feed_id in unavailable or not _HTML_ID.fullmatch(feed_id):
                    continue
                target = surface.locator(f'[id="{feed_id}"]')
                if target.count() != 1 or page.locator(f'[id="{feed_id}"]').count() != 1:
                    unavailable.add(feed_id)
                    continue
                parent = target.locator('xpath=..')
                control = parent.get_by_role('button', name=_LOAD_MORE_COMMENTS, exact=True).and_(
                    parent.locator(f':scope > button[type="button"][aria-controls="{feed_id}"]'))
                if control.count() == 1 and control.is_visible() and control.is_enabled():
                    break
                unavailable.add(feed_id)
            else:
                break
            self._check_scene(page)
            remaining = int((deadline - monotonic()) * 1000)
            if remaining <= 0:
                break
            try:
                handle = target.element_handle(timeout=remaining)
                try:
                    remaining = int((deadline - monotonic()) * 1000)
                    if remaining <= 0:
                        break
                    control.click(timeout=remaining)
                    remaining = int((deadline - monotonic()) * 1000)
                    if remaining <= 0:
                        break
                    # 仅接收同一列表追加的数据，切换页面或重置总数无法证明快照完整。
                    progress = page.wait_for_function('''({list, key, ids, total}) => {
                        if (!list.isConnected || list.getAttribute('aria-busy') !== 'false' ||
                            list.getAttribute('aria-setsize') !== total) return false;
                        const current = [...list.querySelectorAll(':scope > [role=article]')];
                        return current.length > ids.length && current.length <= Number(total) &&
                            ids.every((id, i) => id === current[i].getAttribute(key));
                    }''', arg={'list': handle, 'key': self._comment_id, **evidence}, timeout=remaining)
                    progress.dispose()
                finally:
                    handle.dispose()
            except PlaywrightTimeout:
                break
            updated = self._comment_dom(feed)
            if updated['busy']:
                break
            snapshot = updated
        return snapshot

    def read_comments(self, page):
        with self._scene_errors(page):
            self._check_scene(page)
            self._verify_identity(page, self._uid)
            self._check_scene(page)
            surface = self._comments(page)
            snapshot = self._read_comment_pages(page, surface, self._feed(surface))
            self._check_scene(page)
        if snapshot['busy']:
            raise InteractionBrowserError('page_not_ready', '评论列表尚未加载完成')
        comments = []
        comment_ids = set()
        complete = snapshot['complete']
        for row in snapshot['comments']:
            comment_id = row['id']
            if not row['visible'] or not row['direct'] or not _is_id(comment_id) or comment_id in comment_ids:
                raise InteractionBrowserError('ambiguous_target', '评论列表的目标 ID 不能唯一核实')
            comment_ids.add(comment_id)
            complete = complete and row['repliesComplete']
            if self._uid in row['replyAuthors']:
                reply_status = 'replied'
            elif row['repliesComplete'] and all(_is_id(uid) for uid in row['replyAuthors']):
                reply_status = 'unreplied'
            else:
                # 缺少回复证据时保留云端已有状态。
                complete = False
                continue
            try:
                date = datetime.fromisoformat(row['date'])
                if date.utcoffset() is None:
                    raise ValueError
            except (TypeError, ValueError):
                raise InteractionBrowserError('page_not_ready', '评论缺少可核实的平台时间') from None
            if not row['author'] or not row['content'] or row['pinned'] not in {'true', 'false'}:
                raise InteractionBrowserError('page_not_ready', '评论缺少可核实的内容或置顶状态')
            comment = {'platform_comment_id': comment_id, 'author_name': row['author'], 'content': row['content'],
                       'commented_at': date.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z'),
                       'is_pinned': row['pinned'] == 'true', 'reply_status': reply_status}
            if row.get('parent'):
                if row['parent'] not in comment_ids:
                    raise InteractionBrowserError('ambiguous_target', '回复未绑定到唯一的上层评论')
                comment['extra_json'] = {'parent_comment_id': row['parent']}
            comments.append(comment)
        if sum(comment['is_pinned'] for comment in comments) > 1:
            raise InteractionBrowserError('ambiguous_target', '页面同时显示多条已置顶评论')
        return {'comments': comments, 'complete': complete}

    def _row(self, surface, comment_id):
        return self._feed(surface).locator(f'[role=article][{self._comment_id}="{comment_id}"]')

    def _button(self, parent, label):
        return _one(parent.get_by_role('button', name=label, exact=True))

    def _panel_id(self, control):
        value = control.get_attribute('aria-controls', timeout=self.timeout_ms)
        if not value or not _HTML_ID.fullmatch(value):
            raise InteractionBrowserError('ambiguous_target', '评论操作未指向明确的表单或确认框')
        return value

    def _perform(self, page, button, verify, *, preflight=None):
        if not button.is_enabled() or button.get_attribute('aria-haspopup') in {'true', 'menu', 'listbox'}:
            raise InteractionBrowserError('ambiguous_target', '无法确认该按钮是单步互动操作')
        handle = button.element_handle(timeout=self.timeout_ms)
        self._check_scene(page)
        handle.click(trial=True, timeout=self.timeout_ms)
        self._check_scene(page)
        if preflight is not None:
            preflight()
        if _one(button).evaluate('(current, bound) => current === bound', handle) is not True:
            raise InteractionBrowserError('ambiguous_target', '操作按钮在提交前已发生变化')
        try:
            # 点击超时也可能已触发外部写入，边界内的失败统一保留为待核实。
            handle.click(timeout=self.timeout_ms)
            deadline = monotonic() + self.timeout_ms / 1000
            while True:
                self._check_scene(page)
                result = verify()
                if result is not None:
                    return result
                if monotonic() >= deadline:
                    break
                page.wait_for_timeout(50)
        except Exception:
            # 上游错误可能含浏览器 URL 或评论内容，交接只使用固定原因。
            pass
        self._uncertain_page = page
        raise InteractionBrowserError('result_uncertain', '操作可能已提交，平台结果待人工核实')

    def _post_comment(self, page, surface, row, content, target_id):
        receipts = surface.locator(f'[role=status][{self._comment_id}]:visible').filter(
            has_text=re.compile(r'^已发送$'))
        old_receipts = set(receipts.evaluate_all(
            '(items, key) => items.map(item => item.getAttribute(key))', self._comment_id))
        existing = set(surface.locator(f'[role=article][{self._comment_id}]').evaluate_all(
            '(rows, key) => rows.map(row => row.getAttribute(key))', self._comment_id))
        if not old_receipts <= existing or receipts.count() > 1:
            raise InteractionBrowserError('ambiguous_target', '评论区留有无法核实的发送回执')
        if row is None:
            form = _one(surface.locator(':scope > [role=form][aria-label="发表评论"]'))
        else:
            if row.locator(':scope > [role=form]:visible').count():
                raise InteractionBrowserError('ambiguous_target', '目标评论已经有打开的回复表单')
            opener = self._button(_one(row.locator(':scope > .comment-actions')), '回复')
            panel = self._panel_id(opener)
            opener.click(timeout=self.timeout_ms)
            self._check_scene(page)
            form = _one(row.locator(f':scope > #{panel}[role=form][aria-label="回复评论"]'))
        button = self._button(form, '发送')
        editor = _one(form.get_by_role('textbox', name='评论内容', exact=True))
        if editor.input_value(timeout=self.timeout_ms):
            raise InteractionBrowserError('ambiguous_target', '评论编辑框已有内容')
        editor.fill(content, timeout=self.timeout_ms)
        def confirm_content():
            if editor.input_value(timeout=self.timeout_ms) != content:
                raise InteractionBrowserError('ambiguous_target', '页面编辑框中的评论正文发生变化')

        def read_receipt():
            ids = receipts.evaluate_all(
                '(items, key) => items.map(item => item.getAttribute(key))', self._comment_id)
            if not ids:
                return None
            if len(ids) != 1:
                raise InteractionBrowserError('ambiguous_target', '平台返回多条发送回执')
            new_id = ids[0]
            if new_id in old_receipts:
                return None
            if not _is_id(new_id) or new_id in existing:
                raise InteractionBrowserError('ambiguous_target', '平台回执未确认新评论 ID')
            posted = self._row(surface, new_id)
            if posted.count() == 0:
                return None
            proof = _one(posted).evaluate('''(row, key) => ({
                uid: row.getAttribute('data-author-uid'),
                parent: row.parentElement.closest(`[${key}][role=article]`)?.getAttribute(key) ?? null,
                contents: [...row.querySelectorAll(':scope > .comment-content')].map(node => node.innerText),
            })''', self._comment_id)
            if proof != {'uid': self._uid, 'parent': target_id, 'contents': [content]}:
                raise InteractionBrowserError('ambiguous_target', '新评论未与本次原作者、正文及目标绑定')
            return {'platform_comment_id': new_id}

        return self._perform(page, button, read_receipt, preflight=confirm_content)

    def _moderate(self, page, surface, row, action, target_id):
        actions = _one(row.locator(':scope > .comment-actions'))
        if action == 'delete':
            delete = self._button(actions, '删除')
            panel = self._panel_id(delete)
            dialog = surface.locator(f'#{panel}[role=dialog]')
            if dialog.count() > 1 or (dialog.count() == 1 and dialog.is_visible()):
                raise InteractionBrowserError('ambiguous_target', '互动页面已有打开的删除确认框')
            receipt = _fresh_status(surface, self._comment_id, target_id, '已删除')

            def confirm_delete():
                if dialog.count() == 0:
                    return None
                if dialog.count() != 1:
                    raise InteractionBrowserError('ambiguous_target', '页面返回了多个删除确认框')
                if not dialog.is_visible():
                    return None
                if dialog.get_attribute(self._comment_id, timeout=self.timeout_ms) != target_id:
                    raise InteractionBrowserError('ambiguous_target', '确认框的目标评论 ID 不一致')
                return self._perform(page, self._button(dialog, '确认删除'), lambda: {} if (
                    row.count() == 0 and receipt.count() and _one(receipt)
                ) else None)

            return self._perform(page, delete, confirm_delete)
        pinned = row.get_attribute('data-pinned', timeout=self.timeout_ms)
        if pinned not in {'true', 'false'}:
            raise InteractionBrowserError('ambiguous_target', '目标评论没有明确的置顶状态')
        desired = 'true' if action == 'pin' else 'false'
        if pinned == desired:
            return {}
        label = '置顶' if action == 'pin' else '取消置顶'
        receipt = _fresh_status(surface, self._comment_id, target_id, '已' + label)
        return self._perform(page, self._button(actions, label), lambda: {} if (
            _one(row).get_attribute('data-pinned', timeout=self.timeout_ms) == desired
            and receipt.count() and _one(receipt)
        ) else None)

    def execute_action(self, page, *, action, content=None, target_comment_id=None, original_account=False):
        if not isinstance(action, str) or action not in self._supported_actions:
            raise InteractionBrowserError('unsupported_action', '平台尚未确认支持此互动操作')
        if action == 'like' and original_account is not True:
            raise InteractionBrowserError('account_mismatch', '作品点赞仅对原发布账号授权')
        if action in _POSTS:
            if not isinstance(content, str) or not content.strip():
                raise InteractionBrowserError('invalid_target', '发送评论或回复需要非空正文')
        elif content is not None:
            raise InteractionBrowserError('invalid_target', '当前操作不能携带评论正文')
        if action in _MODERATION or action == 'reply':
            if not _is_id(target_comment_id):
                raise InteractionBrowserError('invalid_target', '需要唯一有效的平台评论 ID')
        elif target_comment_id is not None:
            raise InteractionBrowserError('invalid_target', '当前操作不接受评论目标')
        with self._scene_errors(page):
            self._check_scene(page)
            self._verify_identity(page, self._uid)
            self._check_scene(page)
            if action == 'like':
                return self._like(page)
            surface = self._comments(page)
            self._feed(surface)
            row = _one(self._row(surface, target_comment_id)) if target_comment_id is not None else None
            if action in _POSTS:
                return self._post_comment(page, surface, row, content, target_comment_id)
            return self._moderate(page, surface, row, action, target_comment_id)


class BilibiliInteractionAdapter(_BrowserInteractionAdapter):
    _identity_reader = staticmethod(read_bilibili_identity)
    _supported_actions = _COMMENT_ACTIONS | {'like'}
    _login_hosts = {'passport.bilibili.com'}
    _challenge = '.geetest_panel:visible, .bili-captcha:visible, .bili-mini-login:visible'
    _surface = '#commentapp'
    _author = 'main > .up-info-container a.up-name[rel=author]'
    _comment_id = 'data-rpid'

    @staticmethod
    def _navigation_url(url, work_id):
        try:
            expected = av_url(work_id)
        except BilibiliPublicationError:
            raise InteractionBrowserError('invalid_target', 'B 站作品 ID 无效') from None
        if not isinstance(url, str) or url not in {expected, expected + '/'}:
            raise InteractionBrowserError('invalid_target', 'B 站作品链接与投稿 ID 不一致')
        return expected

    @staticmethod
    def _matches_work(page, work_id):
        if page.url in {av_url(work_id), av_url(work_id) + '/'}:
            return True
        match = re.fullmatch(r'https://www\.bilibili\.com/video/(BV[0-9A-Za-z]{10})/?', page.url)
        if match is None:
            return False
        # av 跳转到 BV 时需同时从页面作品元数据验证两个标识。
        return page.evaluate('''([aid, bvid]) => {
            const video = window.__INITIAL_STATE__?.videoData;
            return video && String(video.aid) === aid && video.bvid === bvid;
        }''', [work_id, match[1]]) is True

    @staticmethod
    def _author_uid(author):
        href = author.get_attribute('href') or ''
        match = re.fullmatch(r'(?:https:)?//space\.bilibili\.com/([1-9][0-9]{0,39})/?', href)
        return match[1] if match else None

    def _like(self, page):
        toolbar = _one(page.locator('main > .video-toolbar[role=toolbar]'))
        like = self._button(toolbar, '点赞')
        state = like.get_attribute('aria-pressed', timeout=self.timeout_ms)
        if state == 'true':
            return {}
        if state != 'false':
            raise InteractionBrowserError('ambiguous_target', 'B 站页面未提供明确的点赞状态')
        receipt = _fresh_status(toolbar, 'data-aid', self._work_id, '已点赞')

        def confirm_unpressed():
            if like.get_attribute('aria-pressed', timeout=self.timeout_ms) != 'false':
                raise InteractionBrowserError('ambiguous_target', '点赞状态在提交前已发生变化')

        return self._perform(page, like, lambda: {} if (
            _one(like).get_attribute('aria-pressed', timeout=self.timeout_ms) == 'true'
            and receipt.count() and _one(receipt)
        ) else None, preflight=confirm_unpressed)
