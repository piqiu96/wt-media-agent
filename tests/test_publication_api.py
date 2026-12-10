import unittest
from unittest.mock import Mock
from wt_media_agent.platforms.core.api_client import DirectHttpTransport
from wt_media_agent.platforms.core.errors import ProfileHttpError
from wt_media_agent.platforms.core.proxy_resolver import profile_proxy
from wt_media_agent.platforms.baidu.api import BaiduPublicationClient, read_submission
from wt_media_agent.platforms.baidu.rules import BaiduPublicationApiError

class PublicationApiTests(unittest.TestCase):
 def test_profile_http_accepts_explicit_non_baidu_scope(self):
  session=Mock();factory=Mock(return_value=session)
  session.get.return_value.content=b'{}';session.get.return_value.status_code=200
  session.get.return_value.json.return_value={'ok':True}
  env={'proxyType':'noproxy','browserFingerPrint':{'userAgent':'ProfileAgent'},'cookie':[
   {'name':'owned','value':'yes','domain':'.example.test'},
   {'name':'foreign','value':'no','domain':'.baidu.com'},
   {'name':'expired','value':'no','domain':'.example.test','expires':1}]}
  client=DirectHttpTransport(env,allowed_endpoints={('api.example.test','/read')},
   cookie_domains={'example.test'},headers={'Referer':'https://example.test/'},session_factory=factory)
  self.assertEqual(client.get_json('https://api.example.test/read')['json'],{'ok':True})
  session.cookies.set.assert_called_once_with('owned','yes',domain='.example.test',path='/')
  self.assertEqual(session.get.call_args.kwargs['headers']['Referer'],'https://example.test/')
  for url in ['https://api.example.test/other','https://api.example.test.evil/read',
              'http://api.example.test/read','https://api.example.test/read#fragment',
              'https://user@api.example.test/read']:
   with self.subTest(url=url),self.assertRaises(ProfileHttpError):client.get_json(url)
  self.assertEqual(session.get.call_count,1)
 def test_proxy_is_explicit_and_socks_resolves_remotely(self):
  self.assertEqual(profile_proxy({'proxyType':'socks5','host':'127.0.0.1','port':1080,'proxyUserName':'a@b','proxyPassword':'p:x'}),'socks5h://a%40b:p%3Ax@127.0.0.1:1080')
  self.assertIsNone(profile_proxy({'proxyType':'noproxy'}))
  for c in [{},{'proxyType':'http','host':'','port':80},{'proxyType':'unsupported'}]:
   with self.assertRaises(ProfileHttpError):profile_proxy(c)
 def test_detail_queries_original_id_once_and_matches_data_id(self):
  detail = {'id': '123', 'article_id': '456', 'nid': '456'}
  fetch = Mock(return_value={'status': 200, 'json': {'errno': 0, 'data': detail}})
  self.assertEqual(read_submission(fetch, '123'), detail)
  fetch.assert_called_once_with('https://baijiahao.baidu.com/pcui/article/auditinfodetail?article_id=123')
  with self.assertRaises(BaiduPublicationApiError):
   read_submission(fetch, '456')
 def test_authentication_error_requests_browser_fallback(self):
  with self.assertRaises(BaiduPublicationApiError):
   read_submission(lambda _: {'status': 401, 'json': {}}, '123')

 def test_native_http_disables_environment_proxy_and_redirects(self):
  session=Mock();factory=Mock(return_value=session)
  response=session.get.return_value;response.status_code=200;response.content=b'{}';response.json.return_value={'errno':0}
  env={'proxyType':'http','host':'proxy.example','port':8080,'proxyUserName':'name','proxyPassword':'secret','browserFingerPrint':{'userAgent':'ProfileAgent'},'cookie':[{'name':'BDUSS','value':'private','domain':'.baidu.com'}]}
  client=BaiduPublicationClient(env,session_factory=lambda config,**policy:DirectHttpTransport(config,session_factory=factory,**policy)).session
  client.get_json('https://baijiahao.baidu.com/pcui/article/auditinfodetail?article_id=123')
  factory.assert_called_once_with(trust_env=False)
  options=session.get.call_args.kwargs
  self.assertEqual(options['proxy'],'http://name:secret@proxy.example:8080')
  self.assertFalse(options['allow_redirects'])
  self.assertEqual(options['headers']['User-Agent'],'ProfileAgent')
  self.assertNotIn('Cookie',options['headers'])
  with self.assertRaises(ProfileHttpError):client.get_json('https://baijiahao.baidu.com.evil.test/pcui/article/auditinfodetail')
 def test_missing_proxy_details_never_fall_back_to_direct(self):
  factory=Mock()
  with self.assertRaises(ProfileHttpError):DirectHttpTransport({'proxyType':'http','host':'','browserFingerPrint':{'userAgent':'Agent'}},allowed_endpoints=set(),cookie_domains=set(),session_factory=factory)
  factory.assert_not_called()
