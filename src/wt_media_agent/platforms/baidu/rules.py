"""Stateless Baidu (Baijiahao) protocol constants, ID/URL rules, and response parsers."""

from __future__ import annotations

import time
from urllib.parse import parse_qs, urlsplit, urlunsplit

BAIDU_LOGIN_HOST = "https://image.baidu.com"
LOGININFO_URL_TEMPLATE = BAIDU_LOGIN_HOST + "/user/logininfo?time={time_ms}&src=pc&page=index"
AVATAR_BASE_URL = "https://himg.bdimg.com/sys/portraitn/item/"

BAIJIAHAO_ORIGIN = "https://baijiahao.baidu.com"
APPINFO_URL = BAIJIAHAO_ORIGIN + "/builder/app/appinfo"
CREATOR_HOME_REFERER = BAIJIAHAO_ORIGIN + "/builder/rc/home"
CREATOR_REFERER = BAIJIAHAO_ORIGIN + "/builder/rc/content"
AUDIT_DETAIL_PATH = "/pcui/article/auditinfodetail"
ARTICLE_LISTS_PATH = "/pcui/article/lists"
PREVIEW_PATH = "/builder/preview/s"


class BaiduPublicationApiError(RuntimeError):
    """The platform API did not provide a usable original-submission response."""


class BaiduPublicationRateLimited(BaiduPublicationApiError):
    """A platform rate limit does not invalidate a previously verified session."""


def logininfo_url() -> str:
    return LOGININFO_URL_TEMPLATE.format(time_ms=int(time.time() * 1000))


def is_logininfo_url(raw: str) -> bool:
    parsed = urlsplit(raw)
    return (
        parsed.scheme == "https"
        and parsed.netloc == "image.baidu.com"
        and parsed.path == "/user/logininfo"
        and not parsed.fragment
    )


def is_appinfo_url(raw: str) -> bool:
    parsed = urlsplit(raw)
    return (
        parsed.scheme == "https"
        and parsed.netloc == "baijiahao.baidu.com"
        and parsed.path == "/builder/app/appinfo"
        and not parsed.fragment
    )


def _valid_decimal_id(value: object) -> str:
    uid = str(value) if type(value) in (str, int) else ""
    if uid and uid.isascii() and uid.isdecimal() and uid[0] != "0":
        return uid
    return ""


def parse_baidu_identity(payload: object) -> dict[str, object]:
    """Normalize Baidu Passport logininfo shapes without accepting stale UIDs."""
    payload = payload if isinstance(payload, dict) else {}
    status = payload.get("status")
    if isinstance(status, dict) and status.get("code", 0) != 0:
        return {
            "platform_account_id": "",
            "name": "",
            "avatar_url": "",
            "login_status": "expired",
            "message": "百度登录校验失败",
        }
    data = payload.get("data")
    user = data.get("user") if isinstance(data, dict) else None
    user = user if isinstance(user, dict) else {}
    uid = _valid_decimal_id(user.get("user_id"))
    if not uid:
        return {
            "platform_account_id": "",
            "name": "",
            "avatar_url": "",
            "login_status": "not_logged_in",
            "message": "未读取到百度账号UID",
        }
    portrait = str(user.get("portrait") or "").strip()
    return {
        "platform_account_id": uid,
        "name": str(user.get("user_name") or "").strip(),
        "avatar_url": AVATAR_BASE_URL + portrait if portrait else "",
        "login_status": "normal",
        "message": "已读取到百度账号信息",
    }


def parse_baidu_creator_identity(payload: object) -> dict[str, object]:
    """Parse Baijiahao creator `appinfo` response; keep legacy Passport UID when present."""
    if not isinstance(payload, dict):
        return {
            "platform_account_id": "",
            "name": "",
            "avatar_url": "",
            "login_status": "environment_error",
            "message": "百家号创作者接口响应异常",
        }
    errno = payload.get("errno")
    if type(errno) is not int:
        return {
            "platform_account_id": "",
            "name": "",
            "avatar_url": "",
            "login_status": "environment_error",
            "message": "百家号创作者接口返回格式异常",
        }
    if errno != 0:
        # Non-zero errno such as 10000105 / 401 indicates missing or expired login.
        login_status = "not_logged_in" if errno in {10000105, 10000101, 401} else "expired"
        return {
            "platform_account_id": "",
            "name": "",
            "avatar_url": "",
            "login_status": login_status,
            "message": "百家号登录校验失败或未开通创作者账号",
        }
    data = payload.get("data")
    if not isinstance(data, dict):
        return {
            "platform_account_id": "",
            "name": "",
            "avatar_url": "",
            "login_status": "not_logged_in",
            "message": "未读取到百家号创作者档案",
        }
    user = data.get("user") if isinstance(data.get("user"), dict) else data
    creator_id = _valid_decimal_id(user.get("app_id") or data.get("app_id"))
    legacy_uid = _valid_decimal_id(
        user.get("userid")
        or user.get("user_id")
        or user.get("uid")
        or data.get("userid")
        or data.get("user_id")
        or data.get("uid")
    )
    primary_id = creator_id or legacy_uid
    if not primary_id:
        return {
            "platform_account_id": "",
            "name": "",
            "avatar_url": "",
            "login_status": "not_logged_in",
            "message": "未读取到百家号创作者ID",
        }
    name = str(user.get("name") or user.get("nickname") or user.get("user_name") or "").strip()
    avatar = str(user.get("avatar") or user.get("avatar_url") or "").strip()
    if avatar.startswith("//"):
        avatar = "https:" + avatar
    if not avatar:
        portrait = str(user.get("portrait") or "").strip()
        avatar = AVATAR_BASE_URL + portrait if portrait else ""
    result: dict[str, object] = {
        "platform_account_id": primary_id,
        "name": name,
        "avatar_url": avatar,
        "login_status": "normal",
        "message": "已读取到百家号创作者信息",
    }
    if legacy_uid:
        result["legacy_uid"] = legacy_uid
    if creator_id:
        result["creator_app_id"] = creator_id
    creator_status = str(user.get("status") or "").strip()
    if creator_status:
        result["creator_status"] = creator_status
    return result


def matches_baidu_account(identity: object, expected_uid: str) -> bool:
    """Match either primary creator app_id or redundant legacy Passport userid."""
    if not isinstance(identity, dict) or not expected_uid:
        return False
    primary = str(identity.get("platform_account_id") or "")
    legacy = str(identity.get("legacy_uid") or "")
    return expected_uid == primary or (bool(legacy) and expected_uid == legacy)


def is_submission_id(value: object) -> bool:
    return (
        isinstance(value, str)
        and 0 < len(value) <= 255
        and value.isascii()
        and value.isdecimal()
        and value[0] != "0"
    )


def is_exact_target_url(submission_id: object, raw: object) -> bool:
    if not is_submission_id(submission_id) or not isinstance(raw, str) or len(raw) > 2048:
        return False
    try:
        parsed = urlsplit(raw)
        return (
            parsed.scheme == "https"
            and parsed.netloc == "baijiahao.baidu.com"
            and parsed.path == PREVIEW_PATH
            and not parsed.fragment
            and parse_qs(parsed.query, keep_blank_values=True) == {"id": [submission_id]}
        )
    except ValueError:
        return False


def read_public_work_id(raw: object) -> str:
    if not isinstance(raw, str) or len(raw) > 2048:
        return ""
    try:
        parsed = urlsplit(raw)
        query = parse_qs(parsed.query, keep_blank_values=True)
        if (
            parsed.scheme != "https"
            or parsed.netloc != "mbd.baidu.com"
            or parsed.path != "/newspage/data/videolanding"
            or parsed.fragment
            or set(query) != {"nid"}
            or len(query["nid"]) != 1
        ):
            return ""
        nid = query["nid"][0]
        value = nid[3:] if nid.startswith("sv_") else ""
        return value if is_submission_id(value) else ""
    except ValueError:
        return ""


def observed_target(submission_id: object, raw: object) -> str:
    if not isinstance(raw, str):
        return ""
    try:
        parsed = urlsplit(raw)
        if parsed.scheme not in {"http", "https"}:
            return ""
        upgraded = urlunsplit(("https", parsed.netloc, parsed.path, parsed.query, parsed.fragment))
        return upgraded if is_exact_target_url(submission_id, upgraded) else ""
    except ValueError:
        return ""
