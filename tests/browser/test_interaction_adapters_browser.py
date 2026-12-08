"""Interaction adapters against local HTML and routed account responses."""
from pathlib import Path
import unittest

from playwright.sync_api import sync_playwright

from wt_media_agent.platforms.baidu.interaction import BaiduInteractionAdapter
from wt_media_agent.platforms.bilibili.interaction import BilibiliInteractionAdapter, InteractionBrowserError


FIXTURES = Path(__file__).parent
WORK_URLS = {
    'bilibili': 'https://www.bilibili.com/video/av123',
    'baidu': 'https://mbd.baidu.com/newspage/data/videolanding?nid=sv_123',
}
ADAPTERS = {'bilibili': BilibiliInteractionAdapter, 'baidu': BaiduInteractionAdapter}
UID = '456'
TOP_FEED = 'main > :is(#commentapp, .comment-container) > [role=feed]'
BVID = 'BV1ab2CD3efG'
BV_URL = 'https://www.bilibili.com/video/' + BVID


class InteractionBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        playwright = cls.enterClassContext(sync_playwright())
        cls.browser = playwright.chromium.launch(
            channel='chrome',
            args=['--host-resolver-rules=MAP * ~NOTFOUND', '--disable-background-networking'],
        )
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        self.context = self.browser.new_context(service_workers='block')
        self.addCleanup(self.context.close)
        self.context.route('**/*', self.route)
        self.page = self.context.new_page()
        self.login_uid = UID
        self.failed_login = False
        self.redirect_aid = None
        self.requested = []
        self.unexpected = []
        self.addCleanup(lambda: self.assertEqual(self.unexpected, []))

    def route(self, route):
        request = route.request
        url = request.url
        self.requested.append((request.method, url))
        if request.method == 'GET':
            for platform, work_url in WORK_URLS.items():
                if url == work_url:
                    html = self.fixture_html(platform)
                    if platform == 'bilibili' and self.redirect_aid is not None:
                        html += (
                            '<script>'
                            f'window.__INITIAL_STATE__={{videoData:{{aid:{self.redirect_aid},bvid:"{BVID}"}}}};'
                            f'history.replaceState(null, "", "/video/{BVID}");'
                            '</script>'
                        )
                    route.fulfill(content_type='text/html', body=html)
                    return
            if url == 'https://api.bilibili.com/x/web-interface/nav':
                route.fulfill(json={'code': -101} if self.failed_login else {
                    'code': 0, 'data': {'isLogin': True, 'mid': int(self.login_uid)},
                })
                return
            if url.startswith('https://image.baidu.com/user/logininfo?'):
                route.fulfill(json={'status': {'code': 1 if self.failed_login else 0},
                                   'data': {'user': {'user_id': int(self.login_uid)}}})
                return
        self.unexpected.append((request.method, url))
        route.abort()

    @staticmethod
    def fixture_html(platform):
        html = (FIXTURES / f'{platform}-interaction.html').read_text()
        script = (FIXTURES / 'interaction-fixture.js').read_text()
        return html + f'<script>{script}</script>'

    def open_work(self, platform, *, url=None, timeout_ms=700):
        adapter = ADAPTERS[platform](timeout_ms=timeout_ms)
        adapter.open_work(self.page, work_url=url or WORK_URLS[platform], platform_work_id='123',
                          platform_account_uid=UID)
        return adapter

    def assert_adapter_error(self, code, operation, *, uncertain=False):
        with self.assertRaises(InteractionBrowserError) as raised:
            operation()
        self.assertEqual(raised.exception.code, code)
        self.assertIs(raised.exception.result_uncertain, uncertain)

    def test_original_profile_reads_comments_with_a_complete_snapshot(self):
        for platform in WORK_URLS:
            with self.subTest(platform=platform):
                adapter = self.open_work(platform)
                self.assertEqual(len(self.context.pages), 1)
                self.assertEqual(adapter.read_comments(self.page), {'complete': True, 'comments': [{
                    'platform_comment_id': '9001', 'author_name': '观众', 'content': '请问是什么游戏？',
                    'commented_at': '2026-12-08T05:20:00Z', 'is_pinned': False, 'reply_status': 'unreplied',
                }]})
                self.page.locator(TOP_FEED).evaluate("el => el.setAttribute('aria-setsize', '2')")
                self.assertFalse(adapter.read_comments(self.page)['complete'])

    def test_reads_later_comments_and_replies_using_only_linked_read_controls(self):
        for platform in ADAPTERS:
            with self.subTest(platform=platform):
                adapter = self.open_work(platform)
                self.page.evaluate("""() => {
                    fixturePaginate(topFeed, [[['9010', '789']], [['9020', '789']]]);
                    fixturePaginate(topFeed.firstElementChild.querySelector('[role=feed]'),
                        [[['9011', '789']], [['9012', '456']]]);
                }""")
                snapshot = adapter.read_comments(self.page)
                self.assertTrue(snapshot['complete'])
                rows = {row['platform_comment_id']: row for row in snapshot['comments']}
                self.assertEqual(set(rows), {'9001', '9010', '9020', '9011', '9012'})
                self.assertEqual(rows['9001']['reply_status'], 'replied')
                self.assertEqual(rows['9012']['extra_json'], {'parent_comment_id': '9001'})
                self.page.evaluate("""() => {
                    const reply = document.querySelector(`[${commentKey}="9012"]`);
                    const feed = reply.parentElement;
                    reply.remove();
                    updateCount(feed);
                }""")
                snapshot = adapter.read_comments(self.page)
                self.assertTrue(snapshot['complete'])
                rows = {row['platform_comment_id']: row for row in snapshot['comments']}
                self.assertNotIn('9012', rows)
                self.assertEqual(rows['9001']['reply_status'], 'unreplied')
                self.assertEqual(self.page.evaluate('fixtureWrites'), [])

    def test_read_traversal_is_bounded_and_does_not_click_unlinked_or_stalled_controls(self):
        adapter = self.open_work('bilibili')
        self.page.evaluate("""() => {
            const stalled = fixturePaginate(topFeed, [[['9010', '789']]]);
            window.readClicks = 0;
            stalled.onclick = () => { ++window.readClicks; };
            const unrelated = stalled.cloneNode(true);
            unrelated.removeAttribute('aria-controls');
            unrelated.onclick = () => { throw new Error('unlinked control clicked'); };
            stalled.after(unrelated);
        }""")
        snapshot = adapter.read_comments(self.page)
        self.assertFalse(snapshot['complete'])
        self.assertEqual([row['platform_comment_id'] for row in snapshot['comments']], ['9001'])
        self.assertEqual(self.page.evaluate('readClicks'), 1)
        adapter = self.open_work('bilibili', timeout_ms=5000)
        self.page.evaluate("""() => {
            fixturePaginate(topFeed, Array.from({length: 30}, (_, i) => [[String(9100 + i), '789']]));
        }""")
        snapshot = adapter.read_comments(self.page)
        self.assertFalse(snapshot['complete'])
        self.assertEqual(len(snapshot['comments']), 13)
        self.assertEqual(self.page.evaluate('fixtureWrites'), [])

    def test_visible_linked_continuation_prevents_a_complete_snapshot_when_totals_disagree(self):
        adapter = self.open_work('bilibili')
        self.page.evaluate("""() => {
            fixturePaginate(topFeed, [[['9010', '789']]]);
            topFeed.setAttribute('aria-setsize', '1');
        }""")
        snapshot = adapter.read_comments(self.page)
        self.assertFalse(snapshot['complete'])
        self.assertEqual([row['platform_comment_id'] for row in snapshot['comments']], ['9001'])

    def test_replied_requires_an_original_author_reply_and_unknown_state_is_partial(self):
        adapter = self.open_work('bilibili')
        row = self.page.locator('[data-rpid="9001"][role=article]')
        row.evaluate("el => el.dataset.replyCount = '1'")
        self.assertEqual(adapter.read_comments(self.page), {'comments': [], 'complete': False})
        self.assertEqual(adapter.execute_action(self.page, action='reply', content='游戏叫《示例》',
                                               target_comment_id='9001'), {'platform_comment_id': '9002'})
        snapshot = adapter.read_comments(self.page)
        self.assertTrue(snapshot['complete'])
        self.assertEqual(snapshot['comments'][0]['reply_status'], 'replied')
        self.assertEqual(snapshot['comments'][1]['extra_json'], {'parent_comment_id': '9001'})

    def test_an_empty_snapshot_requires_an_explicit_loaded_zero(self):
        adapter = self.open_work('bilibili')
        feed = self.page.locator(TOP_FEED)
        feed.evaluate("el => { el.replaceChildren(); el.removeAttribute('aria-setsize'); }")
        self.assertEqual(adapter.read_comments(self.page), {'comments': [], 'complete': False})
        feed.evaluate("el => el.setAttribute('aria-setsize', '0')")
        self.assertEqual(adapter.read_comments(self.page), {'comments': [], 'complete': True})
        feed.evaluate("el => el.setAttribute('aria-busy', 'true')")
        self.assert_adapter_error('page_not_ready', lambda: adapter.read_comments(self.page))

    def test_platform_account_mismatch_or_login_failure_stops_before_work_navigation(self):
        for platform in WORK_URLS:
            with self.subTest(platform=platform):
                self.login_uid = '789'
                self.assert_adapter_error('account_mismatch', lambda: self.open_work(platform))
                self.failed_login = True
                self.assert_adapter_error('awaiting_human', lambda: self.open_work(platform))
                self.assertNotIn(('GET', WORK_URLS[platform]), self.requested)
                self.assertEqual(len(self.context.pages), 1)
                self.failed_login = False

    def test_conflicting_work_link_stops_before_any_request(self):
        for platform, url in WORK_URLS.items():
            with self.subTest(platform=platform):
                self.assert_adapter_error('invalid_target', lambda: self.open_work(platform, url=url.replace('123', '321')))
        self.assertEqual(self.requested, [])

    def test_bilibili_bv_location_requires_matching_aid_metadata(self):
        self.redirect_aid = 321
        self.assert_adapter_error('invalid_target', lambda: self.open_work('bilibili'))
        self.redirect_aid = 123
        adapter = self.open_work('bilibili')
        self.assertEqual(self.page.url, BV_URL)
        self.assertTrue(adapter.read_comments(self.page)['complete'])

    def test_comment_reply_and_moderation_use_exact_ids_and_confirm_state(self):
        for platform in WORK_URLS:
            with self.subTest(platform=platform):
                adapter = self.open_work(platform)
                for action, text, target, result in (
                    ('first_comment', '欢迎留言', None, {'platform_comment_id': '9002'}),
                    ('supplement_comment', '补充说明', None, {'platform_comment_id': '9003'}),
                    ('reply', '游戏叫《示例》', '9001', {'platform_comment_id': '9004'}),
                    ('pin', None, '9002', {}),
                    ('pin', None, '9002', {}),
                    ('unpin', None, '9002', {}),
                    ('delete', None, '9001', {}),
                ):
                    self.assertEqual(adapter.execute_action(self.page, action=action, content=text,
                                                           target_comment_id=target), result)
                self.assertEqual(self.page.evaluate('fixtureWrites'), [
                    ['comment', '9002', '欢迎留言', None], ['comment', '9003', '补充说明', None],
                    ['comment', '9004', '游戏叫《示例》', '9001'], ['pin', '9002'], ['unpin', '9002'], ['delete', '9001'],
                ])
                self.assertEqual([row['platform_comment_id'] for row in adapter.read_comments(self.page)['comments']],
                                 ['9002', '9003'])

    def test_self_like_is_a_single_desired_state_change(self):
        adapter = self.open_work('bilibili')
        self.assert_adapter_error('account_mismatch', lambda: adapter.execute_action(self.page, action='like'))
        for _ in range(2):
            self.assertEqual(adapter.execute_action(self.page, action='like', original_account=True), {})
        self.assertEqual(self.page.evaluate('fixtureWrites'), [['like']])
        self.assert_adapter_error('unsupported_action', lambda: adapter.execute_action(
            self.page, action='favorite', original_account=True))
        adapter = self.open_work('baidu')
        for action in ('like', 'favorite'):
            self.assert_adapter_error('unsupported_action', lambda: adapter.execute_action(
                self.page, action=action, original_account=True))

    def test_optimistic_toggle_without_acknowledgement_has_uncertain_result(self):
        for action, arguments in (('like', {'original_account': True}), ('pin', {'target_comment_id': '9001'})):
            with self.subTest(action=action):
                adapter = self.open_work('bilibili')
                self.page.evaluate('window.fixtureDropReceipt = true')
                self.assert_adapter_error('result_uncertain', lambda: adapter.execute_action(
                    self.page, action=action, **arguments), uncertain=True)
                self.assertEqual(len(self.page.evaluate('fixtureWrites')), 1)

    def test_unknown_or_repeated_target_never_selects_by_text_or_position(self):
        adapter = self.open_work('bilibili')
        delete = lambda target: adapter.execute_action(self.page, action='delete', target_comment_id=target)
        self.assert_adapter_error('ambiguous_target', lambda: delete('900'))
        self.page.locator('[data-rpid="9001"]').evaluate('el => el.after(el.cloneNode(true))')
        self.assert_adapter_error('ambiguous_target', lambda: delete('9001'))
        self.assert_adapter_error('ambiguous_target', lambda: adapter.read_comments(self.page))
        self.assertEqual(self.page.evaluate('fixtureWrites'), [])

    def test_stale_author_or_security_challenge_blocks_writes(self):
        for platform, challenge in (('bilibili', 'bili-captcha'), ('baidu', 'passMod_dialog-wrapper')):
            with self.subTest(platform=platform):
                adapter = self.open_work(platform)
                submit = lambda: adapter.execute_action(self.page, action='first_comment', content='仅限原账号')
                self.login_uid = '789'
                self.assert_adapter_error('account_mismatch', submit)
                self.login_uid = UID
                self.page.locator('main').evaluate("(el, cls) => el.insertAdjacentHTML('afterbegin', `<div class=${cls}>验证</div>`)", challenge)
                self.assert_adapter_error('awaiting_human', submit)
                self.assertEqual(self.page.evaluate('fixtureWrites'), [])

    def test_same_url_with_another_author_stops_before_a_write(self):
        for platform in WORK_URLS:
            with self.subTest(platform=platform):
                adapter = self.open_work(platform)
                self.page.locator('[rel=author]').evaluate("element => { element.href += '1'; element.dataset.userId = '4561'; }")
                self.assert_adapter_error('account_mismatch', lambda: adapter.execute_action(
                    self.page, action='first_comment', content='拒绝'))
                self.assertEqual(self.page.evaluate('fixtureWrites'), [])

    def test_unconfirmed_post_is_uncertain_and_the_scene_cannot_send_again(self):
        adapter = self.open_work('baidu')
        self.page.evaluate('window.fixtureDropReceipt = true')
        post = lambda: adapter.execute_action(self.page, action='first_comment', content='同一条')
        self.assert_adapter_error('result_uncertain', post, uncertain=True)
        self.assert_adapter_error('result_uncertain', post, uncertain=True)
        self.assertEqual(self.page.evaluate('fixtureWrites'), [['comment', '9002', '同一条', None]])

    def test_receipt_for_an_existing_comment_cannot_confirm_a_new_post(self):
        adapter = self.open_work('bilibili')
        self.page.evaluate("window.fixtureReceiptId = '9001'")
        self.assert_adapter_error('result_uncertain', lambda: adapter.execute_action(
            self.page, action='first_comment', content='重复回执'), uncertain=True)
        self.assertEqual(self.page.evaluate('fixtureWrites'), [['comment', '9002', '重复回执', None]])

    def test_confirmation_with_a_different_delete_target_never_confirms(self):
        adapter = self.open_work('bilibili')
        self.page.evaluate("window.fixtureDeleteTarget = '9002'")
        self.assert_adapter_error('result_uncertain', lambda: adapter.execute_action(
            self.page, action='delete', target_comment_id='9001'), uncertain=True)
        self.assertEqual(self.page.evaluate('fixtureWrites'), [])

    def test_closed_page_is_reported_before_action_starts(self):
        adapter = self.open_work('bilibili')
        self.page.close()
        self.assert_adapter_error('scene_closed', lambda: adapter.read_comments(self.page))
