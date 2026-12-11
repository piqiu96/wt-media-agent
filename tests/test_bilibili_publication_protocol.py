import unittest

from wt_media_agent.platforms.bilibili.api import read_submission
from wt_media_agent.platforms.bilibili.rules import (
    BilibiliPublicationError,
    accepted_receipt,
    matching_partition,
    submission_id,
    work_url,
)


def reply(data):
    return {'status': 200, 'json': {'code': 0, 'data': data}}


class BilibiliProtocolTest(unittest.TestCase):
    def test_receipt_requires_one_forwarded_request_and_original_aid(self):
        valid = {**reply({'aid': 117590282275872, 'bvid': 'BV135WM6uE4A'}), 'count': 1, 'forwarded': 1}
        self.assertEqual(accepted_receipt(valid), {'platform_work_id': '117590282275872'})
        for change in ({'count': 2}, {'forwarded': 0}, {'status': 403},
                       {'json': {'code': 0, 'data': {'bvid': 'BV135WM6uE4A'}}},
                       {'json': {'code': -1, 'data': {'aid': 123}}},
                       {'json': {'code': False, 'data': {'aid': 123}}}):
            with self.subTest(change=change), self.assertRaises(BilibiliPublicationError):
                accepted_receipt({**valid, **change})

    def test_canonical_identity_never_guesses_from_bvid_or_url(self):
        self.assertEqual(work_url('123'), 'https://www.bilibili.com/video/av123')
        for bad in ('BV135WM6uE4A', '0123', '１２３', '+123', 1.5, True, None, '0'):
            with self.subTest(bad=bad), self.assertRaises(BilibiliPublicationError):
                submission_id(bad)

    def test_partition_matches_both_current_id_and_name(self):
        data = {'type_list': [{'id': 1008, 'name': '游戏'}]}
        matching_partition(data, 1008, '游戏')
        for number, name in ((17, '游戏'), (1008, '生活')):
            with self.assertRaises(BilibiliPublicationError):
                matching_partition(data, number, name)

    def test_reads_one_original_aid_from_creator_detail(self):
        calls = []
        def fetch(url):
            calls.append(url)
            return reply({'archive': {'aid': 11}})
        self.assertEqual(read_submission(fetch, '11')['aid'], 11)
        self.assertEqual(calls, ['https://member.bilibili.com/x/vupre/web/archive/view?aid=11'])

    def test_missing_detail_is_distinct_from_login_failure_or_a_different_aid(self):
        self.assertIsNone(read_submission(lambda _: {'status': 200, 'json': {'code': -404}}, '123'))
        for body in (reply({'archive': {'aid': 999}}), {'status': 200, 'json': {'code': -101}}, reply({})):
            with self.subTest(body=body), self.assertRaises(BilibiliPublicationError):
                read_submission(lambda _: body, '123')


if __name__ == '__main__':
    unittest.main()
