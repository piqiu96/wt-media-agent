"""Stateless Xiaohongshu (RED) protocol constants, ID validators, and response parsers."""

from __future__ import annotations

from datetime import datetime, timezone
import re
from typing import Any, Mapping
from urllib.parse import urlsplit

from wt_media_agent.platforms.core.errors import MetricsError

XHS_CREATOR_ORIGIN = "https://creator.xiaohongshu.com"
XHS_WEB_ORIGIN = "https://www.xiaohongshu.com"
CREATOR_ME_URL = XHS_CREATOR_ORIGIN + "/api/galaxy/user/me"
NOTE_LIST_URL = XHS_CREATOR_ORIGIN + "/api/galaxy/creator/note/user/posted"
COMMENT_LIST_URL = XHS_CREATOR_ORIGIN + "/api/galaxy/creator/comment/list"
COMMENT_REPLY_URL = XHS_CREATOR_ORIGIN + "/api/galaxy/creator/comment/reply"
COMMENT_DELETE_URL = XHS_CREATOR_ORIGIN + "/api/galaxy/creator/comment/delete"
PUBLISH_EDITOR_URL = XHS_CREATOR_ORIGIN + "/publish/publish?source=official"

_HEX_ID_RE = re.compile(r"^[0-9a-fA-F]{24}$")
_SAFE_ID_RE = re.compile(r"^[0-9A-Za-z_-]{4,64}$")


class XhsApiError(RuntimeError):
    """Raised when a Xiaohongshu creator API call fails or returns an invalid shape."""


def is_note_id(value: object) -> bool:
    return isinstance(value, str) and _HEX_ID_RE.fullmatch(value) is not None


def is_xhs_id(value: object) -> bool:
    return isinstance(value, str) and _SAFE_ID_RE.fullmatch(value) is not None


def note_url(note_id: str) -> str:
    if not is_note_id(note_id):
        raise XhsApiError("invalid Xiaohongshu note ID")
    return f"{XHS_WEB_ORIGIN}/explore/{note_id}"


def read_note_id_from_url(raw: object) -> str:
    if not isinstance(raw, str) or len(raw) > 2048:
        return ""
    parsed = urlsplit(raw)
    if parsed.scheme != "https" or parsed.netloc != "www.xiaohongshu.com":
        return ""
    parts = [p for p in parsed.path.split("/") if p]
    if len(parts) == 2 and parts[0] in {"explore", "discovery"} and is_note_id(parts[1]):
        return parts[1]
    return ""


def parse_xhs_creator_identity(payload: object) -> dict[str, object]:
    """Parse `/api/galaxy/user/me` into canonical Agent identity dict."""
    empty = {"platform_account_id": "", "name": "", "avatar_url": ""}
    if not isinstance(payload, Mapping):
        return {**empty, "login_status": "environment_error", "message": "小红书创作者接口响应异常"}
    code = payload.get("code")
    success = payload.get("success")
    if code in (-100, -101, 401, 403) or success is False:
        return {**empty, "login_status": "not_logged_in", "message": "小红书当前未登录或登录已失效"}
    data = payload.get("data")
    if not isinstance(data, Mapping):
        return {**empty, "login_status": "environment_error", "message": "小红书创作者信息缺少 data 字段"}
    user = data.get("user") if isinstance(data.get("user"), Mapping) else data
    uid = str(user.get("userId") or user.get("user_id") or "").strip()
    if not is_xhs_id(uid):
        return {**empty, "login_status": "not_logged_in", "message": "未读取到小红书创作者ID"}
    name = str(user.get("userName") or user.get("nickname") or user.get("name") or "").strip()
    avatar = str(user.get("userAvatar") or user.get("avatar") or "").strip()
    if avatar.startswith("//"):
        avatar = "https:" + avatar
    result: dict[str, object] = {
        "platform_account_id": uid,
        "name": name,
        "avatar_url": avatar,
        "login_status": "normal",
        "message": "已同步小红书当前登录创作者账号",
    }
    red_id = str(user.get("redId") or user.get("red_id") or "").strip()
    if red_id:
        result["red_id"] = red_id
    return result


def parse_xhs_note_metrics(note_row: Mapping[str, Any]) -> dict[str, int]:
    """Extract normalized counters from a creator posted-note row."""
    mapping = {
        "view": ("view_count", "views", "imp_count"),
        "like": ("likes", "like_count", "liked_count"),
        "favorite": ("collected_count", "collect_count", "favorites"),
        "reply": ("comments_count", "comment_count", "replies"),
    }
    counts: dict[str, int] = {}
    for metric, candidates in mapping.items():
        for key in candidates:
            val = note_row.get(key)
            if type(val) is int and 0 <= val <= 9007199254740991:
                counts[metric] = val
                break
    if "view" not in counts:
        raise MetricsError("invalid_response")
    return counts


def parse_xhs_timestamp(raw: object) -> str | None:
    if type(raw) is int and raw > 0:
        seconds = raw // 1000 if raw > 10_000_000_000 else raw
        return datetime.fromtimestamp(seconds, tz=timezone.utc).isoformat().replace("+00:00", "Z")
    if isinstance(raw, str) and raw.strip():
        text = raw.strip()
        if text.isdecimal() and int(text) > 0:
            val = int(text)
            seconds = val // 1000 if val > 10_000_000_000 else val
            return datetime.fromtimestamp(seconds, tz=timezone.utc).isoformat().replace("+00:00", "Z")
        try:
            dt = datetime.fromisoformat(text)
            if dt.utcoffset() is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        except ValueError:
            return None
    return None


__all__ = [
    "COMMENT_DELETE_URL",
    "COMMENT_LIST_URL",
    "COMMENT_REPLY_URL",
    "CREATOR_ME_URL",
    "NOTE_LIST_URL",
    "PUBLISH_EDITOR_URL",
    "XHS_CREATOR_ORIGIN",
    "XHS_WEB_ORIGIN",
    "XhsApiError",
    "is_note_id",
    "is_xhs_id",
    "note_url",
    "parse_xhs_creator_identity",
    "parse_xhs_note_metrics",
    "parse_xhs_timestamp",
    "read_note_id_from_url",
]
