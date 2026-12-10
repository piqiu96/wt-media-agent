"""Stateless Bilibili protocol constants, ID/cover validators, and response parsers."""

from __future__ import annotations

import base64
from email import policy
from email.parser import BytesParser
import re
from urllib.parse import urlsplit

from wt_media_agent.platforms.core.errors import MetricsError

NAV_URL = "https://api.bilibili.com/x/web-interface/nav"
VIEW_URL = "https://api.bilibili.com/x/web-interface/view"
SPI_URL = "https://api.bilibili.com/x/frontend/finger/spi"
CREATOR_ORIGIN = "https://member.bilibili.com"
ADD_PATH = "/x/vu/web/add/v3"
TYPE_PATH = "/x/vupre/web/archive/human/type2/list"
PRE_PATH = "/x/vupre/web/archive/pre"
DETAIL_PATH = "/x/vupre/web/archive/view"
METRICS_FIELDS = ("view", "like", "favorite", "coin", "reply", "danmaku")


class BilibiliPublicationError(ValueError):
    pass


def decimal_id(value: object) -> bool:
    return (
        isinstance(value, str)
        and value.isascii()
        and value.isdecimal()
        and 0 < len(value) <= 20
        and value[0] != "0"
    )


def submission_id(value: object) -> str:
    if type(value) is int:
        value = str(value)
    if (
        not isinstance(value, str)
        or not value.isascii()
        or not value.isdecimal()
        or len(value) > 20
        or int(value) <= 0
        or str(int(value)) != value
    ):
        raise BilibiliPublicationError("invalid original aid")
    return value


def work_url(aid: object) -> str:
    return "https://www.bilibili.com/video/av" + submission_id(aid)


def response_data(response: object) -> dict:
    body = response.get("json") if isinstance(response, dict) else None
    if (
        not isinstance(response, dict)
        or response.get("status") != 200
        or not isinstance(body, dict)
        or type(body.get("code")) is not int
        or body["code"] != 0
        or not isinstance(body.get("data"), dict)
    ):
        raise BilibiliPublicationError("platform read unavailable")
    return body["data"]


def accepted_receipt(capture: object) -> dict[str, str]:
    if not isinstance(capture, dict) or capture.get("count") != 1 or capture.get("forwarded") != 1:
        raise BilibiliPublicationError("no unique authorized submission")
    data = response_data(capture)
    return {"platform_work_id": submission_id(data.get("aid"))}


def matching_partition(data: dict, partition_id: int, name: str) -> dict:
    rows = data.get("type_list")
    if not isinstance(rows, list):
        raise BilibiliPublicationError("partition catalog unavailable")
    matches = [
        r
        for r in rows
        if isinstance(r, dict) and type(r.get("id")) is int and r["id"] == partition_id and r.get("name") == name
    ]
    if len(matches) != 1:
        raise BilibiliPublicationError("confirmed partition no longer matches platform catalog")
    return matches[0]


def public_cover_url(value: object) -> str:
    if not isinstance(value, str) or len(value) > 2048:
        return ""
    if value.startswith("//"):
        value = "https:" + value
    elif value.startswith("http://"):
        value = "https://" + value[len("http://") :]
    if not re.fullmatch(r"https://i[012]\.hdslb\.com/bfs/archive/[A-Za-z0-9_.-]+", value) or ".." in value:
        return ""
    return value


def identify_bilibili(cookies: list[dict[str, object]], nav_data: dict[str, object] | None = None) -> dict[str, object]:
    """Only a current platform response establishes login and account identity."""
    empty = {"platform_account_id": "", "name": "", "avatar_url": ""}
    nav = nav_data if isinstance(nav_data, dict) else None
    if nav is None:
        return {**empty, "login_status": "environment_error", "message": "B站实时身份接口未取得有效结果，请重试检查"}
    if nav.get("code") == -101:
        return {**empty, "login_status": "not_logged_in", "message": "B站当前未登录"}
    if nav.get("code") != 0:
        return {**empty, "login_status": "environment_error", "message": "B站实时身份接口暂不可用，请重试检查"}
    data = nav.get("data") or {}
    if not data.get("isLogin"):
        return {**empty, "login_status": "not_logged_in", "message": "B站当前未登录"}
    uid = str(data.get("mid") or "").strip()
    if not uid:
        return {**empty, "login_status": "environment_error", "message": "B站实时身份缺少UID，请重试检查"}
    return {
        "platform_account_id": uid,
        "name": str(data.get("uname") or "").strip(),
        "avatar_url": str(data.get("face") or "").strip(),
        "login_status": "normal",
        "message": "已同步B站当前登录账号",
    }


def parse_bilibili_metrics(aid: str, uid: str, body: object) -> dict[str, int]:
    if not decimal_id(aid) or not decimal_id(uid):
        raise MetricsError("identity_mismatch")
    if not isinstance(body, dict) or type(body.get("code")) is not int:
        raise MetricsError("invalid_response")
    if body["code"] == -404:
        raise MetricsError("work_deleted")
    if body["code"] != 0:
        raise MetricsError("rate_limited" if body["code"] in (-412, -509, -799) else "unavailable")
    data = body.get("data")
    if not isinstance(data, dict):
        raise MetricsError("invalid_response")
    owner = data.get("owner")
    if (
        type(data.get("aid")) is not int
        or str(data["aid"]) != aid
        or not isinstance(owner, dict)
        or type(owner.get("mid")) is not int
        or str(owner["mid"]) != uid
    ):
        raise MetricsError("identity_mismatch")
    stat = data.get("stat")
    if not isinstance(stat, dict) or type(stat.get("aid")) is not int or str(stat["aid"]) != aid:
        raise MetricsError("invalid_response")
    if any(type(stat.get(key)) is not int or not 0 <= stat[key] <= 9007199254740991 for key in METRICS_FIELDS):
        raise MetricsError("invalid_response")
    return {key: stat[key] for key in METRICS_FIELDS}


def cover_upload_kind(content_type: object, body: object) -> str:
    if (
        not isinstance(content_type, str)
        or "\r" in content_type
        or "\n" in content_type
        or not content_type.lower().startswith("multipart/form-data;")
        or not isinstance(body, bytes)
        or len(body) > 30 * 1024 * 1024
    ):
        raise ValueError("invalid cover export")
    message = BytesParser(policy=policy.default).parsebytes(
        b"Content-Type: " + content_type.encode("ascii") + b"\r\nMIME-Version: 1.0\r\n\r\n" + body
    )
    parts = list(message.iter_parts())
    images = [p for p in parts if p.get_param("name", header="content-disposition") == "cover"]
    if len(images) != 1 or message.defects or images[0].defects:
        raise ValueError("missing unique cover export")
    value = images[0].get_payload(decode=True)
    prefix, separator, encoded = value.partition(b",")
    if separator != b"," or prefix not in {b"data:image/png;base64", b"data:image/jpeg;base64"}:
        raise ValueError("unsupported cover export")
    image = base64.b64decode(encoded, validate=True)
    if prefix == b"data:image/png;base64" and image.startswith(b"\x89PNG\r\n\x1a\n") and len(image) >= 24:
        width, height = int.from_bytes(image[16:20], "big"), int.from_bytes(image[20:24], "big")
    elif prefix == b"data:image/jpeg;base64" and image.startswith(b"\xff\xd8"):
        width, height, offset = 0, 0, 2
        while offset + 4 <= len(image):
            if image[offset] != 255:
                break
            marker = image[offset + 1]
            length = int.from_bytes(image[offset + 2 : offset + 4], "big")
            if length < 2 or offset + 2 + length > len(image):
                break
            if marker in {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF} and length >= 8:
                height = int.from_bytes(image[offset + 5 : offset + 7], "big")
                width = int.from_bytes(image[offset + 7 : offset + 9], "big")
                break
            offset += 2 + length
    else:
        raise ValueError("invalid cover export bytes")
    if width <= 0 or height <= 0:
        raise ValueError("missing cover dimensions")
    if abs(width * 3 - height * 4) <= 4:
        return "cover43"
    if abs(width * 9 - height * 16) <= 16:
        return "cover"
    raise ValueError("unexpected cover export ratio")


def is_cover_url(value: object) -> bool:
    if not isinstance(value, str) or not value or len(value) > 2048 or any(ord(c) <= 32 for c in value):
        return False
    try:
        parsed = urlsplit(value)
        return bool(
            parsed.hostname
            and parsed.username is None
            and parsed.password is None
            and not parsed.fragment
            and (parsed.scheme in {"http", "https"} or not parsed.scheme and value.startswith("//"))
        )
    except ValueError:
        return False


def cover_upload_url(response: object) -> str:
    body = response.get("json") if isinstance(response, dict) else None
    if not isinstance(body, dict) or response.get("status") != 200:
        raise ValueError("cover response unavailable")
    code = body.get("code")
    data = body.get("data")
    if not (type(code) is int and code == 0 or type(code) is str and code == "0") or not isinstance(data, dict):
        raise ValueError("cover upload did not succeed")
    value = data.get("url")
    if not is_cover_url(value):
        raise ValueError("cover response URL is invalid")
    return value
