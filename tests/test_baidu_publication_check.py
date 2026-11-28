"""Public-work proof checks use fixtures, never claim platform acceptance."""
import unittest
from wt_media_agent.clients.baidu.publication import is_exact_target_url, read_public_work_id
from wt_media_agent.clients.baidu.publication import BaiduPublicationApiError, read_work_url

TARGET='https://baijiahao.baidu.com/builder/preview/s?id=1882371730190912814'
PUBLIC='https://mbd.baidu.com/newspage/data/videolanding?nid=sv_7000395122085014122'
class PublicProofTests(unittest.TestCase):
    def test_receipt_target_and_public_work_are_distinct_exact_identities(self):
        self.assertTrue(is_exact_target_url('1882371730190912814',TARGET))
        self.assertFalse(is_exact_target_url('7000395122085014122',TARGET))
        self.assertEqual(read_public_work_id(PUBLIC),'7000395122085014122')
        for raw in [PUBLIC+'&token=x',PUBLIC.replace('https:','http:'),PUBLIC.replace('mbd.baidu.com','mbd.baidu.com.evil.test'),PUBLIC+'#changed',TARGET]:
            self.assertEqual(read_public_work_id(raw),'')
    def test_only_official_redirect_matching_work_id_is_accepted(self):
        work_id = '7000395122085014122'
        self.assertEqual(read_work_url(lambda _: {'status': 302, 'location': PUBLIC}, TARGET, work_id), PUBLIC)
        for status, location in [(200, PUBLIC), (302, PUBLIC.replace(work_id, '123')), (302, None),
                                 (302, PUBLIC.replace('mbd.baidu.com', 'unrelated.example'))]:
            with self.subTest(status=status, location=location), self.assertRaises(BaiduPublicationApiError):
                read_work_url(lambda _: {'status': status, 'location': location}, TARGET, work_id)
