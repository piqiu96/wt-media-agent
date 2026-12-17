"""Optional Bilibili DIRECT_API UPOS publisher (PublishMethod.API, inspired by biliup UPOS)."""

from __future__ import annotations

import base64
import json
import logging
import math
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlencode, urlsplit

from wt_media_agent.drivers.browser.protocol import BrowserFingerprint, EnvironmentConfigError, ProxyConfig
from wt_media_agent.platforms.bilibili.rules import (
    ADD_PATH,
    CREATOR_ORIGIN,
    NAV_URL,
    PRE_PATH,
    TYPE_PATH,
    BilibiliPublicationError,
    cover_upload_url,
    identify_bilibili,
    matching_partition,
    submission_id,
)

logger = logging.getLogger(__name__)
from wt_media_agent.platforms.core.errors import ProfileHttpError
from wt_media_agent.platforms.publish import (
    PublicationAccountActionRequired,
    PublicationAccountUidMismatch,
    PublicationInputError,
    PublishControl,
    PublishPayload,
    PublishReceipt,
)
from wt_media_agent.runtime.constants import PLATFORM_COOKIE_DOMAINS, PlatformId

PREUPLOAD_URL = CREATOR_ORIGIN + "/preupload"
COVER_UPLOAD_URL = CREATOR_ORIGIN + "/x/vu/web/cover/up"
ADD_V3_URL = CREATOR_ORIGIN + ADD_PATH
PARTITION_LIST_URL = CREATOR_ORIGIN + TYPE_PATH
_DEFAULT_CHUNK_SIZE = 4 * 1024 * 1024
_MAX_CHUNK_SIZE = 4 * 1024 * 1024
_UPCDN_CANDIDATES = ("ws", "qn", "bda2")
_ALLOWED_UPOS_HOST_SUFFIXES = (".bilivideo.com", ".hdslb.com", ".bilibili.com", ".acgvideo.com")
_BILIBILI_COOKIE_DOMAINS = PLATFORM_COOKIE_DOMAINS[PlatformId.BILIBILI]


def _cookie_map(raw_cookies: Any) -> list[dict[str, Any]]:
    if isinstance(raw_cookies, str):
        raw_cookies = json.loads(raw_cookies)
    if not isinstance(raw_cookies, list) or not raw_cookies:
        raise PublicationAccountActionRequired()
    return [c for c in raw_cookies if isinstance(c, dict)]


def _extract_csrf(cookies: list[dict[str, Any]]) -> str:
    for c in cookies:
        if c.get("name") == "bili_jct" and isinstance(c.get("value"), str) and c["value"].strip():
            return c["value"].strip()
    raise PublicationAccountActionRequired()


def _encode_cover_data_uri(cover_path: Path) -> str:
    data = cover_path.read_bytes()
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        mime = "image/png"
    elif data.startswith(b"\xff\xd8\xff"):
        mime = "image/jpeg"
    else:
        raise PublicationInputError("B站封面仅支持PNG或JPEG，请重新选择图片")
    return f"data:{mime};base64," + base64.b64encode(data).decode("ascii")


def _upos_filename(upos_uri: str) -> str:
    # upos://ugcfx2lf/n261211xxx.mp4 -> n261211xxx
    leaf = upos_uri.removeprefix("upos://").split("/", 1)[-1]
    return leaf.rsplit(".", 1)[0] if "." in leaf else leaf


def _validate_upos_upload_base(raw_endpoint: object, upos_uri: object) -> str:
    raw = str(raw_endpoint or "").strip()
    if raw.startswith("//"):
        raw = "https:" + raw
    elif raw and "://" not in raw:
        raw = "https://" + raw
    parsed = urlsplit(raw)
    host = (parsed.hostname or "").lower()
    if (
        parsed.scheme != "https"
        or not host
        or not any(host.endswith(suffix) for suffix in _ALLOWED_UPOS_HOST_SUFFIXES)
        or parsed.username is not None
        or parsed.password is not None
        or parsed.port is not None
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
    ):
        raise PublicationInputError("B站 UPOS 上传地址不合法")
    uri = str(upos_uri or "")
    if not uri.startswith("upos://"):
        raise PublicationInputError("B站 UPOS 预上传参数不完整")
    upos_path = uri.removeprefix("upos://").lstrip("/")
    if not upos_path or ".." in upos_path or any(c in upos_path for c in "?# \r\n"):
        raise PublicationInputError("B站 UPOS 预上传路径不合法")
    return f"https://{host}/{upos_path}"


def _resolve_statement_id(options: Mapping[str, Any]) -> int | None:
    raw_id = options.get("statement_id")
    if type(raw_id) is int:
        return raw_id
    statement = options.get("statement")
    if statement == "内容无需标注":
        return -1
    if statement == "内容为转载":
        return -2
    return None


class BilibiliDirectPublisher:
    """UPOS chunked DIRECT_API publisher for Bilibili (opt-in via PublishMethod.API)."""

    def __init__(self, environment: Mapping[str, Any], *, session_factory=None) -> None:
        self.environment = dict(environment)
        try:
            self.proxy = ProxyConfig.from_raw(environment).to_url()
            self.fingerprint = BrowserFingerprint.from_raw(environment)
        except EnvironmentConfigError as exc:
            raise ProfileHttpError(str(exc)) from None
        self.cookies = _cookie_map(environment.get("cookie"))
        self.csrf = _extract_csrf(self.cookies)
        if session_factory is None:
            from curl_cffi.requests import Session

            session_factory = Session
        self._session_factory = session_factory

    def _open_session(self):
        session = self._session_factory(trust_env=False)
        for c in self.cookies:
            domain = str(c.get("domain", "")).lstrip(".")
            if any(domain == root or domain.endswith("." + root) for root in _BILIBILI_COOKIE_DOMAINS):
                if c.get("name") and isinstance(c.get("value"), str):
                    session.cookies.set(c["name"], c["value"], domain=c.get("domain", ""), path=c.get("path") or "/")
        return session

    def _base_headers(self, extra: Mapping[str, str] | None = None) -> dict[str, str]:
        base = {"Referer": CREATOR_ORIGIN + "/", "Origin": CREATOR_ORIGIN}
        if extra:
            base.update(extra)
        return self.fingerprint.to_headers(base)

    def _call(self, session, method: str, url: str, **kwargs) -> dict[str, Any]:
        headers = self._base_headers(kwargs.pop("headers", None))
        caller = getattr(session, method.lower())
        resp = caller(
            url,
            headers=headers,
            proxy=self.proxy,
            impersonate="chrome",
            default_headers=False,
            allow_redirects=False,
            **kwargs,
        )
        try:
            parsed = resp.json()
        except ValueError:
            parsed = None
        return {"status": resp.status_code, "json": parsed}

    def _upload_cover(self, session, cover_uri: str) -> str:
        cover_resp = self._call(
            session,
            "POST",
            COVER_UPLOAD_URL,
            data={"cover": cover_uri, "csrf": self.csrf},
            timeout=30,
        )
        try:
            return cover_upload_url(cover_resp)
        except ValueError as exc:
            raise PublicationInputError(f"B站封面上传失败: {exc}") from None

    def publish(self, payload: PublishPayload, control: PublishControl) -> PublishReceipt:
        control.check_stopped()
        options = payload.content.get(PlatformId.BILIBILI)
        if not isinstance(options, Mapping):
            raise PublicationInputError("缺少 B 站投稿配置")
        title = str(payload.content.get("title") or "").strip()
        if not title:
            raise PublicationInputError("B站投稿标题不能为空")
        tags = [str(t).strip() for t in (options.get("tags") or ()) if str(t).strip()]
        if not tags:
            raise PublicationInputError("B站投稿至少需要一个标签")
        try:
            partition_id = int(options["partition_id"])
            partition_name = str(options["partition_name"]).strip()
        except (KeyError, TypeError, ValueError):
            raise PublicationInputError("B站分区配置不完整") from None
        if not partition_name:
            raise PublicationInputError("B站分区配置不完整")
        video_path = Path(payload.video)
        if not video_path.is_file():
            raise PublicationInputError("待投稿视频文件不存在")
        total_size = video_path.stat().st_size
        if total_size <= 0:
            raise PublicationInputError("待投稿视频文件为空")
        cover_uri = ""
        cover43_uri = ""
        if payload.cover is not None and payload.space_cover is not None:
            # In WT Media Bilibili payload: cover is 4:3 feed cover, space_cover is 16:9 main/space cover.
            cover43_path = Path(payload.cover)
            if not cover43_path.is_file():
                raise PublicationInputError("B站4:3推荐封面文件不存在")
            cover43_uri = _encode_cover_data_uri(cover43_path)
            space_cover_path = Path(payload.space_cover)
            if not space_cover_path.is_file():
                raise PublicationInputError("B站16:9空间封面文件不存在")
            cover_uri = _encode_cover_data_uri(space_cover_path)
        elif payload.cover is not None:
            cover_path = Path(payload.cover)
            if not cover_path.is_file():
                raise PublicationInputError("B站封面文件不存在")
            cover_uri = _encode_cover_data_uri(cover_path)
        elif payload.space_cover is not None:
            space_cover_path = Path(payload.space_cover)
            if not space_cover_path.is_file():
                raise PublicationInputError("B站16:9空间封面文件不存在")
            cover_uri = _encode_cover_data_uri(space_cover_path)

        session = self._open_session()
        try:
            # 1. Live UID verification before any upload
            nav_resp = self._call(session, "GET", NAV_URL, timeout=15)
            identity = identify_bilibili([], nav_resp.get("json") if nav_resp.get("status") == 200 else None)
            if identity.get("login_status") in ("not_logged_in", "expired"):
                raise PublicationAccountActionRequired(login_status=identity.get("login_status"))
            if identity.get("login_status") != "normal":
                raise PublicationInputError("未能核对B站账号登录状态")
            if identity.get("platform_account_id") != payload.platform_uid:
                raise PublicationAccountUidMismatch("B站当前登录账号与任务账号不一致")

            # 2. Verify partition catalog matches confirmed partition_id + name
            cat_resp = self._call(session, "GET", PARTITION_LIST_URL, timeout=15)
            cat_body = cat_resp.get("json") if isinstance(cat_resp.get("json"), Mapping) else {}
            if cat_resp.get("status") != 200 or cat_body.get("code") != 0 or not isinstance(cat_body.get("data"), dict):
                raise PublicationInputError("B站分区目录暂时不可用")
            try:
                matching_partition(cat_body["data"], partition_id, partition_name)
            except (BilibiliPublicationError, KeyError, TypeError, ValueError) as exc:
                raise PublicationInputError(str(exc)) from None

            control.on_prepared()
            control.check_stopped()
            if control.on_activity is not None:
                control.on_activity("upload_video")

            # 3. UPOS preupload (prefer Tencent/Wangsu/Qiniu CDNs that work reliably over proxy)
            pre_body: Mapping[str, Any] = {}
            upos_uri = ""
            auth = ""
            biz_id = None
            chunk_size = 0
            upload_base = ""
            for upcdn in _UPCDN_CANDIDATES:
                pre_query = urlencode(
                    {
                        "name": video_path.name,
                        "size": total_size,
                        "r": "upos",
                        "profile": "ugcfx/bup",
                        "ssl": 0,
                        "version": "2.14.0.0",
                        "build": 2140000,
                        "upcdn": upcdn,
                        "probe_version": 20221109,
                    }
                )
                try:
                    pre = self._call(session, "GET", PREUPLOAD_URL + "?" + pre_query, timeout=20)
                except Exception:
                    continue
                candidate = pre.get("json") if isinstance(pre.get("json"), Mapping) else {}
                if pre.get("status") != 200 or candidate.get("OK") != 1:
                    continue
                cand_uri = str(candidate.get("upos_uri") or "")
                cand_auth = str(candidate.get("auth") or "")
                cand_biz = candidate.get("biz_id")
                cand_chunk = int(candidate.get("chunk_size") or _DEFAULT_CHUNK_SIZE)
                if not cand_auth or type(cand_biz) is not int or cand_chunk <= 0:
                    continue
                upload_base = _validate_upos_upload_base(candidate.get("endpoint"), cand_uri)
                pre_body, upos_uri, auth, biz_id = candidate, cand_uri, cand_auth, cand_biz
                chunk_size = min(cand_chunk, _MAX_CHUNK_SIZE)
                break
            if not upload_base or not auth or type(biz_id) is not int or chunk_size <= 0:
                raise PublicationInputError("B站 UPOS 预上传申请失败")
            upos_headers = {"X-Upos-Auth": auth}

            # 4. Initialize multipart upload
            init_q = urlencode(
                {
                    "output": "json",
                    "profile": "ugcfx/bup",
                    "filesize": total_size,
                    "partsize": chunk_size,
                    "biz_id": biz_id,
                }
            )
            meta = self._call(session, "POST", upload_base + "?uploads&" + init_q, headers=upos_headers, timeout=20)
            meta_body = meta.get("json") if isinstance(meta.get("json"), Mapping) else {}
            upload_id = str(meta_body.get("upload_id") or "")
            if meta.get("status") != 200 or not upload_id:
                logger.warning("Bilibili UPOS init failed: http_status=%s body_ok=%s", meta.get("status"), meta_body.get("OK"))
                raise PublicationInputError("B站 UPOS 分片初始化失败")

            # 5. Stream chunks with stop/activity signals and per-chunk transient retry
            chunks = max(1, math.ceil(total_size / chunk_size))
            parts: list[dict[str, Any]] = []
            with video_path.open("rb") as stream:
                for index in range(chunks):
                    control.check_stopped()
                    start = index * chunk_size
                    blob = stream.read(chunk_size)
                    end = start + len(blob)
                    q = urlencode(
                        {
                            "partNumber": index + 1,
                            "uploadId": upload_id,
                            "chunk": index,
                            "chunks": chunks,
                            "size": len(blob),
                            "start": start,
                            "end": end,
                            "total": total_size,
                        }
                    )
                    put_resp: dict[str, Any] = {}
                    for attempt_no in range(3):
                        control.check_stopped()
                        try:
                            put_resp = self._call(
                                session,
                                "PUT",
                                upload_base + "?" + q,
                                headers={**upos_headers, "Content-Type": "application/octet-stream"},
                                data=blob,
                                timeout=90,
                            )
                        except Exception:
                            if attempt_no == 2:
                                raise
                            continue
                        if put_resp.get("status") == 200:
                            break
                    if put_resp.get("status") != 200:
                        raise PublicationInputError(f"B站 UPOS 分片 {index + 1}/{chunks} 上传失败")
                    parts.append({"partNumber": index + 1, "eTag": "etag"})

            # 6. Complete multipart upload
            end_q = urlencode(
                {
                    "output": "json",
                    "name": video_path.name,
                    "profile": "ugcfx/bup",
                    "uploadId": upload_id,
                    "biz_id": biz_id,
                }
            )
            end_resp = self._call(
                session,
                "POST",
                upload_base + "?" + end_q,
                headers=upos_headers,
                json={"parts": parts},
                timeout=30,
            )
            end_body = end_resp.get("json") if isinstance(end_resp.get("json"), Mapping) else {}
            if end_resp.get("status") != 200 or end_body.get("OK") != 1:
                raise PublicationInputError("B站 UPOS 合并分片失败")

            # 7. Upload 16:9 main cover and 4:3 feed cover before submission barrier
            if control.on_activity is not None:
                control.on_activity("fill_form")
            cover_url = ""
            if cover_uri:
                control.check_stopped()
                cover_url = self._upload_cover(session, cover_uri)
            cover43_url = ""
            if cover43_uri:
                control.check_stopped()
                cover43_url = self._upload_cover(session, cover43_uri)

            copyright_val = (
                2 if options.get("statement") == "内容为转载" else 1 if options.get("rights_reserved") else 3
            )
            submit_body: dict[str, Any] = {
                "copyright": copyright_val,
                "videos": [
                    {
                        "filename": _upos_filename(upos_uri),
                        "title": title,
                        "desc": "",
                        "cid": biz_id,
                    }
                ],
                "source": str(options.get("source") or ""),
                "tid": partition_id,
                "human_type2": partition_id,
                "cover": cover_url,
                "title": title,
                "tag": ",".join(tags),
                "desc_format_id": 0,
                "desc": str(payload.content.get("description") or ""),
                "no_reprint": int(bool(options.get("rights_reserved"))),
                "recreate": -1,
                "is_only_self": int(options.get("visibility") == "private"),
                "dtime": int(payload.scheduled_publish_at.timestamp()) if payload.scheduled_publish_at else 0,
                "csrf": self.csrf,
            }
            if cover43_url:
                submit_body["cover43"] = cover43_url
            statement_id = _resolve_statement_id(options)
            if statement_id is None and options.get("statement"):
                pre_resp = self._call(session, "GET", CREATOR_ORIGIN + PRE_PATH, timeout=15)
                pre_data = (pre_resp.get("json") or {}).get("data") if pre_resp.get("status") == 200 else None
                mark_list = ((pre_data or {}).get("neutral_mark") or {}).get("mark_list") or []
                matches = [
                    r for r in mark_list
                    if isinstance(r, dict) and r.get("content") == options.get("statement") and type(r.get("id")) is int
                ]
                if len(matches) == 1:
                    statement_id = matches[0]["id"]
            if statement_id is not None:
                submit_body["creation_statement"] = {"id": statement_id}

            # 8. Final authorized submission (no input validation after before_submit barrier)
            control.check_stopped()
            control.before_submit()
            control.check_stopped()
            try:
                add_resp = self._call(
                    session,
                    "POST",
                    ADD_V3_URL + "?" + urlencode({"csrf": self.csrf}),
                    json=submit_body,
                    timeout=30,
                )
            except Exception as exc:
                logger.warning("Bilibili direct add/v3 transport error: %s", type(exc).__name__)
                raise PublicationInputError("投稿结果待核实，请在原任务核验，勿再次投稿") from None
            add_body = add_resp.get("json") if isinstance(add_resp.get("json"), Mapping) else {}
            if add_resp.get("status") != 200 or add_body.get("code") != 0 or not isinstance(add_body.get("data"), Mapping):
                logger.warning(
                    "Bilibili direct add/v3 rejected: http_status=%s code=%s message=%s",
                    add_resp.get("status"),
                    add_body.get("code"),
                    add_body.get("message"),
                )
                raise PublicationInputError("未取得可信投稿回执，请在原任务核验，勿再次投稿")
            try:
                aid = submission_id(add_body["data"].get("aid"))
            except BilibiliPublicationError:
                raise PublicationInputError("未取得可信投稿回执，请在原任务核验，勿再次投稿") from None
            return {"platform_work_id": aid}
        finally:
            session.close()


__all__ = ["BilibiliDirectPublisher"]
