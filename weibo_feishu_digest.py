#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Weibo -> stock digest -> Feishu.

Fetch the recent posts of a Sina Weibo user (default: wu2198 / uid 1216826604),
keep the ones published in the last N hours (default 24), summarize the
stock-related content and push the digest to a Feishu (Lark) custom-bot webhook.

Designed to be run once a day at 09:00 by Windows Task Scheduler, so each run
covers "yesterday 9am -> today 9am".

Standard library only - no `pip install` required.

Usage:
    python weibo_feishu_digest.py                 # fetch + summarize + send
    python weibo_feishu_digest.py --dry-run       # print, do not send
    python weibo_feishu_digest.py --hours 48
    python weibo_feishu_digest.py --self-test     # run the offline unit tests
"""

from __future__ import annotations

import argparse
import base64
import gzip
import hashlib
import hmac
import html as html_mod
import json
import logging
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

__version__ = "1.0.0"

LOG = logging.getLogger("weibo_digest")

# Weibo timestamps are always Beijing time (UTC+8).
CST = timezone(timedelta(hours=8))

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

DEFAULT_UID = "1216826604"          # https://weibo.com/u/1216826604  (wu2198)
DEFAULT_SCREEN_NAME = "wu2198"
DEFAULT_HOURS = 24.0

GETINDEX_URL = "https://m.weibo.cn/api/container/getIndex"
EXTEND_URL = "https://m.weibo.cn/statuses/extend"

MOBILE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 16_6 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.6 Mobile/15E148 Safari/604.1"
)


# --------------------------------------------------------------------------- #
# .env loading + configuration
# --------------------------------------------------------------------------- #
def load_dotenv(path: Optional[str] = None) -> None:
    """Populate os.environ from a simple KEY=VALUE .env file (never overrides)."""
    path = path or os.path.join(BASE_DIR, ".env")
    if not os.path.isfile(path):
        return
    try:
        with open(path, "r", encoding="utf-8-sig") as handle:
            for raw_line in handle:
                line = raw_line.strip()
                if not line or line.startswith("#"):
                    continue
                if line.lower().startswith("export "):
                    line = line[7:].strip()
                if "=" not in line:
                    continue
                key, value = line.split("=", 1)
                key = key.strip()
                value = value.strip()
                if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
                    value = value[1:-1]
                if key and key not in os.environ:
                    os.environ[key] = value
    except OSError as exc:  # pragma: no cover - defensive
        LOG.warning("could not read %s: %s", path, exc)


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def _env_bool(name: str, default: bool = False) -> bool:
    raw = _env(name)
    if not raw:
        return default
    return raw.lower() in ("1", "true", "yes", "y", "on")


@dataclass
class Config:
    uid: str = DEFAULT_UID
    screen_name: str = DEFAULT_SCREEN_NAME
    hours: float = DEFAULT_HOURS
    max_pages: int = 4
    max_posts: int = 120
    request_delay: float = 1.2
    timeout: int = 25
    weibo_cookie: str = ""
    backend: str = "auto"           # auto | mobile | pc
    auto_refresh_cookie: bool = True
    cookie_refresh_every_run: bool = False
    cookie_refresh_days: float = 10.0   # renew once fewer than N days remain
    cookie_warn_days: float = 5.0       # ping Feishu if renewal is impossible

    stock_filter: bool = True
    stock_threshold: float = 1.0

    summarizer: str = "auto"        # auto | llm | heuristic | none
    llm_base_url: str = "https://api.openai.com/v1"
    llm_api_key: str = ""
    llm_model: str = "gpt-4o-mini"
    llm_timeout: int = 120
    llm_max_tokens: int = 1600

    feishu_webhook: str = ""
    feishu_secret: str = ""
    feishu_use_card: bool = True

    state_file: str = os.path.join(BASE_DIR, "state.json")
    dedupe: bool = True
    dry_run: bool = False
    notify_when_empty: bool = True

    @classmethod
    def from_env(cls) -> "Config":
        cfg = cls()
        cfg.uid = _env("WEIBO_UID", cfg.uid)
        cfg.screen_name = _env("WEIBO_SCREEN_NAME", cfg.screen_name)
        cfg.hours = _float(_env("DIGEST_HOURS"), cfg.hours)
        cfg.max_pages = int(_float(_env("WEIBO_MAX_PAGES"), cfg.max_pages))
        cfg.max_posts = int(_float(_env("WEIBO_MAX_POSTS"), cfg.max_posts))
        cfg.request_delay = _float(_env("WEIBO_REQUEST_DELAY"), cfg.request_delay)
        cfg.timeout = int(_float(_env("HTTP_TIMEOUT"), cfg.timeout))
        cfg.weibo_cookie = _env("WEIBO_COOKIE", cfg.weibo_cookie)
        cfg.backend = (_env("WEIBO_BACKEND", cfg.backend) or "auto").lower()
        cfg.auto_refresh_cookie = _env_bool("AUTO_REFRESH_COOKIE", cfg.auto_refresh_cookie)
        cfg.cookie_refresh_every_run = _env_bool(
            "COOKIE_REFRESH_EVERY_RUN", cfg.cookie_refresh_every_run
        )
        cfg.cookie_refresh_days = _float(_env("COOKIE_REFRESH_DAYS"), cfg.cookie_refresh_days)
        cfg.cookie_warn_days = _float(_env("COOKIE_WARN_DAYS"), cfg.cookie_warn_days)

        cfg.stock_filter = _env_bool("STOCK_FILTER", cfg.stock_filter)
        cfg.stock_threshold = _float(_env("STOCK_THRESHOLD"), cfg.stock_threshold)

        cfg.summarizer = _env("SUMMARIZER", cfg.summarizer).lower() or "auto"
        cfg.llm_base_url = _env("LLM_BASE_URL", cfg.llm_base_url)
        cfg.llm_api_key = _env("LLM_API_KEY", cfg.llm_api_key)
        cfg.llm_model = _env("LLM_MODEL", cfg.llm_model)
        cfg.llm_timeout = int(_float(_env("LLM_TIMEOUT"), cfg.llm_timeout))
        cfg.llm_max_tokens = int(_float(_env("LLM_MAX_TOKENS"), cfg.llm_max_tokens))

        cfg.feishu_webhook = _env("FEISHU_WEBHOOK_URL", cfg.feishu_webhook)
        cfg.feishu_secret = _env("FEISHU_WEBHOOK_SECRET", cfg.feishu_secret)
        cfg.feishu_use_card = _env_bool("FEISHU_USE_CARD", cfg.feishu_use_card)

        cfg.state_file = _env("STATE_FILE", cfg.state_file)
        cfg.dedupe = _env_bool("DEDUPE", cfg.dedupe)
        cfg.notify_when_empty = _env_bool("NOTIFY_WHEN_EMPTY", cfg.notify_when_empty)
        return cfg


def _float(raw: str, default: float) -> float:
    try:
        return float(raw)
    except (TypeError, ValueError):
        return default


@dataclass(frozen=True)
class CookieRefreshResult:
    refreshed: bool = False
    manual_action: str = ""

    def __bool__(self) -> bool:
        return self.refreshed


# --------------------------------------------------------------------------- #
# HTTP helpers (stdlib only)
# --------------------------------------------------------------------------- #
class HttpError(RuntimeError):
    def __init__(self, message: str, status: Optional[int] = None, body: str = ""):
        super().__init__(message)
        self.status = status
        self.body = body


def _read_body(resp: Any) -> str:
    raw = resp.read()
    encoding = (resp.headers.get("Content-Encoding") or "").lower()
    if "gzip" in encoding:
        try:
            raw = gzip.decompress(raw)
        except OSError:
            pass
    elif "deflate" in encoding:
        try:
            raw = zlib.decompress(raw)
        except zlib.error:
            try:
                raw = zlib.decompress(raw, -zlib.MAX_WBITS)
            except zlib.error:
                pass
    charset = resp.headers.get_content_charset() or "utf-8"
    return raw.decode(charset, errors="replace")


def http_request(
    url: str,
    *,
    method: str = "GET",
    headers: Optional[Dict[str, str]] = None,
    params: Optional[Dict[str, Any]] = None,
    json_body: Optional[Any] = None,
    timeout: int = 25,
    retries: int = 3,
    backoff: float = 1.6,
) -> str:
    if params:
        clean = {k: v for k, v in params.items() if v not in (None, "")}
        if clean:
            sep = "&" if urllib.parse.urlparse(url).query else "?"
            url = url + sep + urllib.parse.urlencode(clean)

    data: Optional[bytes] = None
    hdrs: Dict[str, str] = {"Accept-Encoding": "gzip, deflate", "User-Agent": MOBILE_UA}
    if json_body is not None:
        data = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
        hdrs["Content-Type"] = "application/json; charset=utf-8"
    if headers:
        hdrs.update(headers)

    last_error: Optional[HttpError] = None
    for attempt in range(1, max(1, retries) + 1):
        req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return _read_body(resp)
        except urllib.error.HTTPError as exc:
            body = ""
            try:
                body = _read_body(exc)
            except Exception:  # pragma: no cover - defensive
                body = ""
            last_error = HttpError(
                "HTTP {} for {}".format(exc.code, url), status=exc.code, body=body
            )
            if exc.code < 500 and exc.code != 429:
                raise last_error
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_error = HttpError("network error for {}: {}".format(url, exc))
        if attempt < retries:
            sleep_for = backoff ** attempt
            LOG.debug("retry %s/%s in %.1fs (%s)", attempt, retries, sleep_for, last_error)
            time.sleep(sleep_for)
    assert last_error is not None
    raise last_error


def http_get_json(url: str, **kwargs: Any) -> Any:
    return json.loads(http_request(url, **kwargs))


def http_post_json(url: str, json_body: Any, **kwargs: Any) -> Any:
    body = http_request(url, method="POST", json_body=json_body, **kwargs)
    return json.loads(body)


# --------------------------------------------------------------------------- #
# Weibo timestamp parsing
# --------------------------------------------------------------------------- #
_MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}

_ABS_RE = re.compile(
    r"^[A-Za-z]{3}\s+([A-Za-z]{3})\s+(\d{1,2})\s+(\d{2}):(\d{2}):(\d{2})\s+([+-]\d{4})\s+(\d{4})$"
)
_SEC_RE = re.compile(r"^(\d+)\s*秒前")
_MIN_RE = re.compile(r"^(\d+)\s*分钟?前")
_HOUR_RE = re.compile(r"^(\d+)\s*(?:个)?小时前")
_DAY_RE = re.compile(r"^(\d+)\s*天前")
_TODAY_RE = re.compile(r"^今天\s*(\d{1,2}):(\d{2})")
_YESTERDAY_RE = re.compile(r"^昨天\s*(\d{1,2}):(\d{2})")
_FULL_DATE_RE = re.compile(r"^(\d{4})-(\d{1,2})-(\d{1,2})(?:\s+(\d{1,2}):(\d{2}))?$")
_SHORT_DATE_RE = re.compile(r"^(\d{1,2})-(\d{1,2})(?:\s+(\d{1,2}):(\d{2}))?$")


def parse_created_at(raw: Any, now: Optional[datetime] = None) -> Optional[datetime]:
    """Parse the many `created_at` shapes returned by m.weibo.cn into CST datetimes."""
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        try:
            return datetime.fromtimestamp(float(raw), tz=CST)
        except (OverflowError, OSError, ValueError):
            return None

    text = str(raw).strip()
    if not text:
        return None
    now = now or datetime.now(CST)

    match = _ABS_RE.match(text)
    if match:
        mon = _MONTHS.get(match.group(1).lower())
        if mon:
            offset_raw = match.group(6)
            sign = 1 if offset_raw[0] == "+" else -1
            tz = timezone(
                sign * timedelta(hours=int(offset_raw[1:3]), minutes=int(offset_raw[3:5]))
            )
            try:
                return datetime(
                    int(match.group(7)), mon, int(match.group(2)),
                    int(match.group(3)), int(match.group(4)), int(match.group(5)),
                    tzinfo=tz,
                ).astimezone(CST)
            except ValueError:
                return None

    if text.startswith("刚刚") or text.lower() in ("just now", "now"):
        return now

    for pattern, unit in (
        (_SEC_RE, "seconds"),
        (_MIN_RE, "minutes"),
        (_HOUR_RE, "hours"),
        (_DAY_RE, "days"),
    ):
        match = pattern.match(text)
        if match:
            return now - timedelta(**{unit: int(match.group(1))})

    match = _TODAY_RE.match(text)
    if match:
        return now.replace(
            hour=int(match.group(1)), minute=int(match.group(2)), second=0, microsecond=0
        )

    match = _YESTERDAY_RE.match(text)
    if match:
        base = now - timedelta(days=1)
        return base.replace(
            hour=int(match.group(1)), minute=int(match.group(2)), second=0, microsecond=0
        )

    match = _FULL_DATE_RE.match(text)
    if match:
        return _safe_datetime(
            int(match.group(1)), int(match.group(2)), int(match.group(3)),
            int(match.group(4) or 0), int(match.group(5) or 0),
        )

    match = _SHORT_DATE_RE.match(text)
    if match:
        parsed = _safe_datetime(
            now.year, int(match.group(1)), int(match.group(2)),
            int(match.group(3) or 0), int(match.group(4) or 0),
        )
        if parsed and parsed > now + timedelta(days=1):
            parsed = _safe_datetime(
                now.year - 1, int(match.group(1)), int(match.group(2)),
                int(match.group(3) or 0), int(match.group(4) or 0),
            )
        return parsed

    LOG.debug("unrecognized created_at value: %r", text)
    return None


def _safe_datetime(year: int, month: int, day: int, hour: int, minute: int) -> Optional[datetime]:
    try:
        return datetime(year, month, day, hour, minute, tzinfo=CST)
    except ValueError:
        return None


# --------------------------------------------------------------------------- #
# HTML -> plain text
# --------------------------------------------------------------------------- #
_BR_RE = re.compile(r"<\s*br\s*/?\s*>", re.I)
_BLOCK_END_RE = re.compile(r"</\s*(?:p|div|li|tr|h[1-6])\s*>", re.I)
_IMG_ALT_RE = re.compile(r"<img\b[^>]*?\balt\s*=\s*(\"|')(.*?)\1[^>]*>", re.I | re.S)
_IMG_RE = re.compile(r"<img\b[^>]*>", re.I)
_ANCHOR_RE = re.compile(r"<a\b[^>]*>(.*?)</a>", re.I | re.S)
_TAG_RE = re.compile(r"<[^>]+>")
_SPACE_RE = re.compile(r"[ \t\u3000]+")
_MULTI_NL_RE = re.compile(r"\n{3,}")
_FULLTEXT_TAIL_RE = re.compile(r"\s*全文\s*$")


def html_to_text(raw: Any) -> str:
    """Convert Weibo's HTML fragment into readable plain text."""
    if not raw:
        return ""
    text = str(raw)
    text = _BR_RE.sub("\n", text)
    text = _BLOCK_END_RE.sub("\n", text)
    text = _IMG_ALT_RE.sub(lambda m: m.group(2) or "", text)
    text = _IMG_RE.sub("", text)
    text = _ANCHOR_RE.sub(lambda m: m.group(1), text)
    text = _TAG_RE.sub("", text)
    text = html_mod.unescape(text)
    text = text.replace("\u200b", "").replace("\xa0", " ").replace("\r", "")
    text = _SPACE_RE.sub(" ", text)
    text = "\n".join(line.strip() for line in text.split("\n"))
    text = _MULTI_NL_RE.sub("\n\n", text)
    text = _FULLTEXT_TAIL_RE.sub("", text)
    return text.strip()


def truncate(text: str, limit: int, suffix: str = "…") -> str:
    text = (text or "").strip()
    if limit <= 0 or len(text) <= limit:
        return text
    return text[: max(0, limit - len(suffix))].rstrip() + suffix


# --------------------------------------------------------------------------- #
# Post model
# --------------------------------------------------------------------------- #
@dataclass
class Post:
    id: str
    bid: str = ""
    created_at: datetime = field(default_factory=lambda: datetime.now(CST))
    raw_created_at: str = ""
    text: str = ""
    retweet_text: str = ""
    retweet_author: str = ""
    retweet_id: str = ""
    is_long: bool = False
    retweet_is_long: bool = False
    pinned: bool = False
    url: str = ""
    source: str = ""
    reposts: int = 0
    comments: int = 0
    likes: int = 0

    @property
    def is_retweet(self) -> bool:
        return bool(self.retweet_id or self.retweet_text)

    @property
    def display_text(self) -> str:
        parts: List[str] = []
        own = (self.text or "").strip()
        if own:
            parts.append(own)
        rt = (self.retweet_text or "").strip()
        if rt:
            author = "@{}".format(self.retweet_author) if self.retweet_author else "原微博"
            parts.append("[转发 {}] {}".format(author, rt))
        return "\n\n".join(parts)

    @property
    def local_time(self) -> str:
        return self.created_at.astimezone(CST).strftime("%Y-%m-%d %H:%M")

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "bid": self.bid,
            "created_at": self.created_at.astimezone(CST).isoformat(),
            "text": self.display_text,
            "url": self.url,
            "is_retweet": self.is_retweet,
            "reposts": self.reposts,
            "comments": self.comments,
            "likes": self.likes,
        }


# --------------------------------------------------------------------------- #
# Weibo client
# --------------------------------------------------------------------------- #
def iter_mblogs(cards: Any) -> Iterator[Dict[str, Any]]:
    """Yield every `mblog` dict inside a (possibly nested) `cards` payload."""
    if not isinstance(cards, list):
        return
    for card in cards:
        if not isinstance(card, dict):
            continue
        mblog = card.get("mblog")
        if isinstance(mblog, dict):
            yield mblog
        group = card.get("card_group")
        if isinstance(group, list):
            for nested in iter_mblogs(group):
                yield nested


def _as_int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def cookie_value(cookie: str, name: str) -> str:
    """Read a single value out of a raw `Cookie:` header string."""
    if not cookie or not name:
        return ""
    match = re.search(r"(?:^|;)\s*" + re.escape(name) + r"=([^;]*)", cookie)
    return match.group(1).strip() if match else ""


class WeiboClient:
    """Read-only client for the m.weibo.cn container API (mobile cookie)."""

    name = "m.weibo.cn"

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.uid = str(cfg.uid)
        self.container_id = "107603{}".format(self.uid)

    # -- low level ---------------------------------------------------------- #
    def _headers(self) -> Dict[str, str]:
        headers = {
            "User-Agent": MOBILE_UA,
            "Accept": "application/json, text/plain, */*",
            "Referer": "https://m.weibo.cn/u/{}".format(self.uid),
            "X-Requested-With": "XMLHttpRequest",
            "MWeibo-Pwa": "1",
        }
        if self.cfg.weibo_cookie:
            headers["Cookie"] = self.cfg.weibo_cookie
        return headers

    def _get_index(self, page: int, since_id: Optional[str]) -> Dict[str, Any]:
        params: Dict[str, Any] = {
            "type": "uid",
            "value": self.uid,
            "containerid": self.container_id,
        }
        if since_id:
            params["since_id"] = since_id
        elif page > 1:
            params["page"] = page

        payload = http_get_json(
            GETINDEX_URL,
            headers=self._headers(),
            params=params,
            timeout=self.cfg.timeout,
        )
        if not isinstance(payload, dict):
            raise HttpError("unexpected getIndex payload type: {}".format(type(payload)))
        if payload.get("ok") not in (1, "1"):
            msg = payload.get("msg") or payload.get("errmsg") or "unknown error"
            raise HttpError(
                "Weibo API returned ok={} ({}). A valid WEIBO_COOKIE is often required.".format(
                    payload.get("ok"), msg
                )
            )
        return payload

    def _fetch_long_text(self, mid: str) -> str:
        if not mid:
            return ""
        try:
            payload = http_get_json(
                EXTEND_URL,
                headers=self._headers(),
                params={"id": mid},
                timeout=self.cfg.timeout,
                retries=2,
            )
        except (HttpError, ValueError) as exc:
            LOG.warning("long-text fetch failed for %s: %s", mid, exc)
            return ""
        if not isinstance(payload, dict) or payload.get("ok") not in (1, "1"):
            return ""
        data = payload.get("data") or {}
        return html_to_text(data.get("longTextContent") or "")

    # -- parsing ------------------------------------------------------------ #
    def to_post(self, mblog: Dict[str, Any], now: Optional[datetime] = None) -> Optional[Post]:
        mid = str(mblog.get("id") or mblog.get("mid") or "").strip()
        if not mid:
            return None
        created = parse_created_at(mblog.get("created_at"), now=now)
        if created is None:
            return None

        user = mblog.get("user")
        user = user if isinstance(user, dict) else {}
        user_id = str(user.get("id") or self.uid)
        bid = str(mblog.get("bid") or "")
        url = (
            "https://weibo.com/{}/{}".format(user_id, bid)
            if bid
            else "https://m.weibo.cn/detail/{}".format(mid)
        )

        title = mblog.get("title") or {}
        pinned = isinstance(title, dict) and "置顶" in str(title.get("text") or "")

        post = Post(
            id=mid,
            bid=bid,
            created_at=created,
            raw_created_at=str(mblog.get("created_at") or ""),
            text=html_to_text(mblog.get("text")),
            is_long=bool(mblog.get("isLongText")),
            pinned=pinned,
            url=url,
            source=html_to_text(mblog.get("source")),
            reposts=_as_int(mblog.get("reposts_count")),
            comments=_as_int(mblog.get("comments_count")),
            likes=_as_int(mblog.get("attitudes_count")),
        )

        retweet = mblog.get("retweeted_status")
        if isinstance(retweet, dict):
            rt_user = retweet.get("user")
            rt_user = rt_user if isinstance(rt_user, dict) else {}
            post.retweet_id = str(retweet.get("id") or retweet.get("mid") or "")
            post.retweet_author = str(rt_user.get("screen_name") or "")
            post.retweet_text = html_to_text(retweet.get("text"))
            post.retweet_is_long = bool(retweet.get("isLongText"))
        return post

    # -- high level --------------------------------------------------------- #
    def fetch_since(self, since: datetime) -> List[Post]:
        """Page through the timeline until every fresh post has been collected."""
        collected: "Dict[str, Post]" = {}
        since_id: Optional[str] = None
        page = 1
        now = datetime.now(CST)

        for page_index in range(1, max(1, self.cfg.max_pages) + 1):
            LOG.info("fetching weibo page %s (uid=%s)", page_index, self.uid)
            payload = self._get_index(page=page, since_id=since_id)
            data = payload.get("data") or {}
            mblogs = list(iter_mblogs(data.get("cards")))
            if not mblogs:
                LOG.info("page %s contained no posts, stopping", page_index)
                break

            page_has_fresh = False
            for mblog in mblogs:
                post = self.to_post(mblog, now=now)
                if post is None or post.id in collected:
                    continue
                collected[post.id] = post
                if not post.pinned and post.created_at >= since:
                    page_has_fresh = True

            if not page_has_fresh:
                LOG.info("page %s had no post newer than the cutoff, stopping", page_index)
                break
            if len(collected) >= self.cfg.max_posts:
                LOG.info("reached max_posts=%s, stopping", self.cfg.max_posts)
                break

            info = data.get("cardlistInfo") or {}
            next_since = info.get("since_id")
            since_id = str(next_since) if next_since else None
            page += 1
            time.sleep(max(0.0, self.cfg.request_delay))

        fresh = [p for p in collected.values() if p.created_at >= since]
        fresh.sort(key=lambda p: p.created_at, reverse=True)
        self._hydrate(fresh)
        LOG.info("collected %s posts, %s within the time window", len(collected), len(fresh))
        return fresh

    def _hydrate(self, posts: Sequence[Post]) -> None:
        """Replace truncated bodies with their full "全文" content."""
        for post in posts:
            if post.is_long:
                full = self._fetch_long_text(post.id)
                if full:
                    post.text = full
                time.sleep(max(0.0, self.cfg.request_delay * 0.5))
            if post.retweet_is_long and post.retweet_id:
                full = self._fetch_long_text(post.retweet_id)
                if full:
                    post.retweet_text = full
                time.sleep(max(0.0, self.cfg.request_delay * 0.5))

    def probe(self) -> int:
        """Fetch page 1 only; return how many posts are visible. Raises on failure."""
        payload = self._get_index(page=1, since_id=None)
        return len(list(iter_mblogs((payload.get("data") or {}).get("cards"))))


class WeiboComClient:
    """Read-only client for the weibo.com PC AJAX API (desktop cookie)."""

    name = "weibo.com"

    LIST_URL = "https://weibo.com/ajax/statuses/mymblog"
    LONGTEXT_URL = "https://weibo.com/ajax/statuses/longtext"

    PC_UA = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    )

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.uid = str(cfg.uid)

    def _headers(self) -> Dict[str, str]:
        headers = {
            "User-Agent": self.PC_UA,
            "Accept": "application/json, text/plain, */*",
            "Referer": "https://weibo.com/u/{}".format(self.uid),
            "X-Requested-With": "XMLHttpRequest",
            "client-version": "v2.47.42",
            "server-version": "v2024.11.20.1",
        }
        cookie = self.cfg.weibo_cookie
        if cookie:
            headers["Cookie"] = cookie
            token = cookie_value(cookie, "XSRF-TOKEN")
            if token:
                headers["x-xsrf-token"] = token
        return headers

    def _get_page(self, page: int) -> Dict[str, Any]:
        payload = http_get_json(
            self.LIST_URL,
            headers=self._headers(),
            params={"uid": self.uid, "page": page, "feature": 0},
            timeout=self.cfg.timeout,
        )
        if not isinstance(payload, dict):
            raise HttpError("unexpected mymblog payload type: {}".format(type(payload)))
        if payload.get("ok") not in (1, "1"):
            raise HttpError(
                "weibo.com returned ok={} ({})".format(
                    payload.get("ok"), payload.get("msg") or "unknown error"
                )
            )
        return payload

    def _fetch_long_text(self, mblogid: str) -> str:
        if not mblogid:
            return ""
        try:
            payload = http_get_json(
                self.LONGTEXT_URL,
                headers=self._headers(),
                params={"id": mblogid},
                timeout=self.cfg.timeout,
                retries=2,
            )
        except (HttpError, ValueError) as exc:
            LOG.warning("long-text fetch failed for %s: %s", mblogid, exc)
            return ""
        if not isinstance(payload, dict) or payload.get("ok") not in (1, "1"):
            return ""
        data = payload.get("data") or {}
        return html_to_text(data.get("longTextContent") or "")

    def to_post(self, item: Dict[str, Any], now: Optional[datetime] = None) -> Optional[Post]:
        mid = str(item.get("idstr") or item.get("id") or "").strip()
        if not mid:
            return None
        created = parse_created_at(item.get("created_at"), now=now)
        if created is None:
            return None

        user = item.get("user")
        user = user if isinstance(user, dict) else {}
        user_id = str(user.get("idstr") or user.get("id") or self.uid)
        bid = str(item.get("mblogid") or "")
        url = (
            "https://weibo.com/{}/{}".format(user_id, bid)
            if bid
            else "https://weibo.com/detail/{}".format(mid)
        )

        text = str(item.get("text_raw") or "").strip() or html_to_text(item.get("text"))
        post = Post(
            id=mid,
            bid=bid,
            created_at=created,
            raw_created_at=str(item.get("created_at") or ""),
            text=text,
            is_long=bool(item.get("isLongText")),
            pinned=bool(item.get("isTop")),
            url=url,
            source=html_to_text(item.get("source")),
            reposts=_as_int(item.get("reposts_count")),
            comments=_as_int(item.get("comments_count")),
            likes=_as_int(item.get("attitudes_count")),
        )

        retweet = item.get("retweeted_status")
        if isinstance(retweet, dict):
            rt_user = retweet.get("user")
            rt_user = rt_user if isinstance(rt_user, dict) else {}
            post.retweet_id = str(retweet.get("mblogid") or retweet.get("idstr") or "")
            post.retweet_author = str(rt_user.get("screen_name") or "")
            post.retweet_text = (
                str(retweet.get("text_raw") or "").strip() or html_to_text(retweet.get("text"))
            )
            post.retweet_is_long = bool(retweet.get("isLongText"))
        return post

    def fetch_since(self, since: datetime) -> List[Post]:
        collected: "Dict[str, Post]" = {}
        now = datetime.now(CST)

        for page in range(1, max(1, self.cfg.max_pages) + 1):
            LOG.info("fetching weibo.com page %s (uid=%s)", page, self.uid)
            payload = self._get_page(page)
            items = (payload.get("data") or {}).get("list")
            if not isinstance(items, list) or not items:
                LOG.info("page %s contained no posts, stopping", page)
                break

            page_has_fresh = False
            for item in items:
                if not isinstance(item, dict):
                    continue
                post = self.to_post(item, now=now)
                if post is None or post.id in collected:
                    continue
                collected[post.id] = post
                if not post.pinned and post.created_at >= since:
                    page_has_fresh = True

            if not page_has_fresh:
                LOG.info("page %s had no post newer than the cutoff, stopping", page)
                break
            if len(collected) >= self.cfg.max_posts:
                LOG.info("reached max_posts=%s, stopping", self.cfg.max_posts)
                break
            time.sleep(max(0.0, self.cfg.request_delay))

        fresh = [p for p in collected.values() if p.created_at >= since]
        fresh.sort(key=lambda p: p.created_at, reverse=True)
        self._hydrate(fresh)
        LOG.info("collected %s posts, %s within the time window", len(collected), len(fresh))
        return fresh

    def _hydrate(self, posts: Sequence[Post]) -> None:
        for post in posts:
            if post.is_long and post.bid:
                full = self._fetch_long_text(post.bid)
                if full:
                    post.text = full
                time.sleep(max(0.0, self.cfg.request_delay * 0.5))
            if post.retweet_is_long and post.retweet_id:
                full = self._fetch_long_text(post.retweet_id)
                if full:
                    post.retweet_text = full
                time.sleep(max(0.0, self.cfg.request_delay * 0.5))

    def probe(self) -> int:
        payload = self._get_page(1)
        items = (payload.get("data") or {}).get("list")
        return len(items) if isinstance(items, list) else 0


COOKIE_HELP = (
    "微博现已要求登录后才能读取用户时间线（匿名访问会被重定向到 passport 登录页）。\n"
    "请按以下步骤把浏览器 Cookie 填到 .env 的 WEIBO_COOKIE= 里：\n"
    "  1. 在浏览器登录 https://weibo.com/u/{uid} （或 https://m.weibo.cn/u/{uid}）\n"
    "  2. F12 打开开发者工具 -> Network 网络 -> 刷新页面\n"
    "  3. 点开任意一个 weibo 请求 -> Request Headers -> 复制整行 Cookie 的值\n"
    "  4. 粘贴到 .env：WEIBO_COOKIE=SUB=...; SUBP=...; XSRF-TOKEN=...\n"
    "Cookie 通常可用数周，过期后重复上述步骤即可。"
)


def build_clients(cfg: Config) -> List[Any]:
    """Return the backends to try, best-guess first based on the cookie shape."""
    backend = (getattr(cfg, "backend", "auto") or "auto").lower()
    if backend == "mobile":
        return [WeiboClient(cfg)]
    if backend in ("pc", "web", "weibo.com"):
        return [WeiboComClient(cfg)]

    cookie = cfg.weibo_cookie or ""
    looks_like_pc = bool(cookie_value(cookie, "XSRF-TOKEN") or cookie_value(cookie, "WBPSESS"))
    looks_like_mobile = bool(cookie_value(cookie, "_T_WM") or cookie_value(cookie, "MLOGIN"))
    if looks_like_pc and not looks_like_mobile:
        return [WeiboComClient(cfg), WeiboClient(cfg)]
    return [WeiboClient(cfg), WeiboComClient(cfg)]


def fetch_posts(cfg: Config, since: datetime) -> Tuple[List[Post], str]:
    """Try each backend in turn; return (posts, backend_name) from the first that works."""
    errors: List[str] = []
    for client in build_clients(cfg):
        try:
            return client.fetch_since(since), client.name
        except (HttpError, ValueError) as exc:
            LOG.warning("backend %s failed: %s", client.name, exc)
            errors.append("{}: {}".format(client.name, exc))
    raise HttpError(
        "所有微博接口都失败了。\n  - {}\n\n{}".format(
            "\n  - ".join(errors), COOKIE_HELP.format(uid=cfg.uid)
        )
    )


# --------------------------------------------------------------------------- #
# Stock relevance + entity extraction
# --------------------------------------------------------------------------- #
MARKET_TERMS = [
    "A股", "大盘", "股市", "股票", "指数", "上证", "深证", "沪深", "沪指", "深指",
    "创业板", "科创板", "北交所", "中小板", "两市", "沪市", "深市", "恒生", "港股",
    "美股", "纳斯达克", "道琼斯", "标普", "证监会", "IPO", "新股", "打新", "券商",
    "基金", "ETF", "债市", "国债", "汇率", "人民币", "外资", "北向", "南向",
]
TRADING_TERMS = [
    "涨停", "跌停", "涨幅", "跌幅", "放量", "缩量", "成交量", "成交额", "换手",
    "主力", "资金", "游资", "机构", "融资", "融券", "仓位", "满仓", "空仓",
    "建仓", "补仓", "加仓", "减仓", "清仓", "持股", "持仓", "抄底", "追高",
    "止损", "止盈", "波段", "反弹", "反转", "调整", "回调", "筑底", "见底",
    "突破", "破位", "趋势", "支撑", "压力位", "牛市", "熊市", "震荡", "高开",
    "低开", "收盘", "开盘", "尾盘", "阳线", "阴线", "均线", "MACD", "KDJ",
    "K线", "estimate", "市盈率", "估值", "业绩", "财报", "分红", "解禁", "减持",
    "回购", "利好", "利空", "套牢", "割肉", "买入", "卖出", "做多", "做空",
]
SECTOR_TERMS = [
    "板块", "题材", "概念", "赛道", "龙头", "半导体", "新能源", "光伏", "锂电",
    "储能", "医药", "白酒", "军工", "地产", "银行", "保险", "汽车", "芯片",
    "人工智能", "AI", "算力", "机器人", "有色", "煤炭", "石油", "化工", "钢铁",
    "消费", "食品", "传媒", "游戏", "通信", "5G", "云计算", "数字经济", "国企改革",
]
ALL_STOCK_TERMS = MARKET_TERMS + TRADING_TERMS + SECTOR_TERMS

BULLISH_TERMS = [
    "看多", "做多", "买入", "加仓", "建仓", "抄底", "低吸", "反弹", "上涨", "新高",
    "牛市", "机会", "布局", "涨停", "强势", "突破", "回暖", "利好", "反转", "上攻",
]
BEARISH_TERMS = [
    "看空", "做空", "卖出", "减仓", "清仓", "止损", "下跌", "新低", "熊市", "风险",
    "回调", "调整", "跌停", "弱势", "破位", "利空", "套牢", "崩盘", "杀跌", "下杀",
]

STOCK_CODE_RE = re.compile(
    r"(?<![0-9A-Za-z])"
    r"(?:(?:sh|sz|bj|SH|SZ|BJ)\.?)?"
    r"(60[013]\d{3}|68[89]\d{3}|00[0-3]\d{3}|30[01]\d{3}|8[3-9]\d{4}|4[3-9]\d{4}|92\d{4})"
    r"(?![0-9A-Za-z])"
)
CASHTAG_RE = re.compile(r"\$([^$\n]{1,24})\$")
TOPIC_RE = re.compile(r"#([^#\n]{1,30})#")


def extract_entities(text: str) -> Dict[str, List[str]]:
    """Pull stock codes, cashtags, topics and matched sector keywords out of a post."""
    text = text or ""
    codes = _dedupe_keep_order(STOCK_CODE_RE.findall(text))
    cashtags = _dedupe_keep_order(m.strip() for m in CASHTAG_RE.findall(text))
    topics = _dedupe_keep_order(m.strip() for m in TOPIC_RE.findall(text))
    sectors = _dedupe_keep_order(term for term in SECTOR_TERMS if term in text)
    return {"codes": codes, "cashtags": cashtags, "topics": topics, "sectors": sectors}


def _dedupe_keep_order(items: Iterable[str]) -> List[str]:
    seen: set = set()
    out: List[str] = []
    for item in items:
        item = (item or "").strip()
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


def relevance_score(text: str) -> float:
    """Heuristic 0..N score of how stock-related a post is."""
    if not text:
        return 0.0
    score = 0.0
    matched: set = set()
    for term in ALL_STOCK_TERMS:
        if term in text and term not in matched:
            matched.add(term)
            score += 1.0
    score += 1.5 * len(set(STOCK_CODE_RE.findall(text)))
    score += 1.5 * len(set(CASHTAG_RE.findall(text)))
    return score


def is_stock_related(text: str, threshold: float = 1.0) -> bool:
    return relevance_score(text) >= threshold


def sentiment_of(text: str) -> Tuple[str, int, int]:
    bull = sum(1 for term in BULLISH_TERMS if term in (text or ""))
    bear = sum(1 for term in BEARISH_TERMS if term in (text or ""))
    if bull > bear:
        label = "偏多"
    elif bear > bull:
        label = "偏空"
    else:
        label = "中性"
    return label, bull, bear


# --------------------------------------------------------------------------- #
# Summarization
# --------------------------------------------------------------------------- #
@dataclass
class Summary:
    body: str
    engine: str
    post_count: int
    stats: Dict[str, Any] = field(default_factory=dict)


SYSTEM_PROMPT = (
    "你是一名严谨的 A 股市场研究助理。你会收到某位财经博主在过去一段时间发布的微博原文，"
    "请把它们整理成一份简明的中文投研摘要。"
    "只依据原文内容，不要编造数据、价格或时间；原文没提到的不要写。"
    "如果博主观点前后矛盾，如实指出。"
)

USER_PROMPT_TEMPLATE = """请阅读以下微博原文，输出一份结构化摘要。

输出要求：
1) 使用中文；总长度控制在 600 字以内。
2) 只用飞书卡片支持的简单 Markdown：**加粗**、普通文字、以 "• " 开头的列表、[文字](链接)。
   不要使用 #/## 标题、表格、代码块、有序列表编号之外的复杂语法。
3) 按下面的固定小节输出，没有内容的小节写 "无"：

**一、市场总体观点**
（对大盘/指数走势的核心判断，2-4 条）

**二、提及的个股与板块**
（列出原文出现的股票、代码、板块题材，并附上博主对它的态度）

**三、操作倾向**
（仓位、买卖、加减仓等操作性表述，注明这是博主观点）

**四、风险与提示**
（原文提到的风险点；若无则写 "无"）

**五、原文要点速览**
（每条微博一行，格式：• HH:MM 一句话概括）

以下是原文（共 {count} 条，时间为北京时间）：

{posts}
"""


def build_llm_input(posts: Sequence[Post], per_post_limit: int = 1200) -> str:
    blocks: List[str] = []
    for index, post in enumerate(posts, start=1):
        body = truncate(post.display_text, per_post_limit)
        blocks.append(
            "[{}] {} (互动 转{}/评{}/赞{})\n{}".format(
                index, post.local_time, post.reposts, post.comments, post.likes, body
            )
        )
    return "\n\n---\n\n".join(blocks)


def summarize_with_llm(posts: Sequence[Post], cfg: Config) -> str:
    if not cfg.llm_api_key:
        raise RuntimeError("LLM_API_KEY is not configured")
    base = cfg.llm_base_url.rstrip("/")
    if not base.endswith("/chat/completions"):
        base = base + "/chat/completions"

    payload = {
        "model": cfg.llm_model,
        "temperature": 0.3,
        "max_tokens": cfg.llm_max_tokens,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {
                "role": "user",
                "content": USER_PROMPT_TEMPLATE.format(
                    count=len(posts), posts=build_llm_input(posts)
                ),
            },
        ],
    }
    data = http_post_json(
        base,
        payload,
        headers={"Authorization": "Bearer {}".format(cfg.llm_api_key)},
        timeout=cfg.llm_timeout,
        retries=2,
    )
    choices = (data or {}).get("choices") or []
    if not choices:
        raise RuntimeError("LLM returned no choices: {}".format(truncate(json.dumps(data, ensure_ascii=False), 300)))
    content = ((choices[0] or {}).get("message") or {}).get("content") or ""
    content = content.strip()
    if not content:
        raise RuntimeError("LLM returned an empty message")
    return content


def summarize_heuristic(posts: Sequence[Post]) -> str:
    """Offline extractive summary - no API key needed."""
    if not posts:
        return "过去时间窗口内没有抓取到相关微博。"

    code_counter: Dict[str, int] = {}
    tag_counter: Dict[str, int] = {}
    sector_counter: Dict[str, int] = {}
    bull_total = 0
    bear_total = 0

    lines: List[str] = []
    today = datetime.now(CST).date()
    for post in posts:
        text = post.display_text
        entities = extract_entities(text)
        for code in entities["codes"]:
            code_counter[code] = code_counter.get(code, 0) + 1
        for tag in entities["cashtags"] + entities["topics"]:
            tag_counter[tag] = tag_counter.get(tag, 0) + 1
        for sector in entities["sectors"]:
            sector_counter[sector] = sector_counter.get(sector, 0) + 1

        label, bull, bear = sentiment_of(text)
        bull_total += bull
        bear_total += bear

        gist = key_sentences(text, max_sentences=2, max_chars=160)
        local = post.created_at.astimezone(CST)
        stamp = local.strftime("%H:%M") if local.date() == today else local.strftime("%m-%d %H:%M")
        lines.append("• **{}** [{}] {}  [原文]({})".format(stamp, label, gist, post.url))

    if bull_total > bear_total * 1.2:
        overall = "整体表述偏多（看多信号 {} 次 / 看空 {} 次）".format(bull_total, bear_total)
    elif bear_total > bull_total * 1.2:
        overall = "整体表述偏空（看空信号 {} 次 / 看多 {} 次）".format(bear_total, bull_total)
    else:
        overall = "整体表述中性偏观望（看多 {} 次 / 看空 {} 次）".format(bull_total, bear_total)

    parts: List[str] = []
    parts.append("**一、市场总体观点**")
    parts.append("• 共 {} 条与股市相关的微博。".format(len(posts)))
    parts.append("• {}。".format(overall))
    parts.append("")

    parts.append("**二、提及的个股与板块**")
    codes = _top_items(code_counter, 12)
    sectors = _top_items(sector_counter, 12)
    tags = _top_items(tag_counter, 10)
    parts.append("• 股票代码：{}".format("、".join(codes) if codes else "无"))
    parts.append("• 板块题材：{}".format("、".join(sectors) if sectors else "无"))
    parts.append("• 话题标签：{}".format("、".join(tags) if tags else "无"))
    parts.append("")

    parts.append("**三、原文要点速览**")
    parts.extend(lines)
    parts.append("")
    parts.append("_（本摘要由关键词规则自动生成，未配置 LLM_API_KEY；仅供参考，不构成投资建议。）_")
    return "\n".join(parts)


def _top_items(counter: Dict[str, int], limit: int) -> List[str]:
    ordered = sorted(counter.items(), key=lambda kv: (-kv[1], kv[0]))
    return ["{}({})".format(name, count) if count > 1 else name for name, count in ordered[:limit]]


_SENTENCE_SPLIT_RE = re.compile(r"[。！？!?；;\n]+")


def key_sentences(text: str, max_sentences: int = 2, max_chars: int = 160) -> str:
    """Pick the most stock-dense sentences of a post, preserving original order."""
    candidates = [s.strip() for s in _SENTENCE_SPLIT_RE.split(text or "") if s.strip()]
    if not candidates:
        return truncate(text, max_chars)
    scored = [(relevance_score(s), idx, s) for idx, s in enumerate(candidates)]
    best = sorted(scored, key=lambda item: (-item[0], item[1]))[:max_sentences]
    best.sort(key=lambda item: item[1])
    joined = "。".join(sentence for _, _, sentence in best)
    return truncate(joined, max_chars)


def summarize(posts: Sequence[Post], cfg: Config) -> Summary:
    stats = {
        "posts": len(posts),
        "codes": _top_items(_count_all(posts, "codes"), 15),
        "sectors": _top_items(_count_all(posts, "sectors"), 15),
    }
    mode = (cfg.summarizer or "auto").lower()

    if mode == "none":
        return Summary(body=summarize_heuristic(posts), engine="none", post_count=len(posts), stats=stats)

    want_llm = mode == "llm" or (mode == "auto" and bool(cfg.llm_api_key))
    if want_llm:
        try:
            body = summarize_with_llm(posts, cfg)
            return Summary(
                body=body, engine="llm:{}".format(cfg.llm_model), post_count=len(posts), stats=stats
            )
        except Exception as exc:  # noqa: BLE001 - fall back, never crash the run
            LOG.warning("LLM summarization failed (%s); falling back to heuristic", exc)
            body = summarize_heuristic(posts)
            return Summary(
                body=body + "\n\n_（LLM 摘要失败，已回退到关键词摘要：{}）_".format(truncate(str(exc), 120)),
                engine="heuristic (llm failed)",
                post_count=len(posts),
                stats=stats,
            )

    return Summary(body=summarize_heuristic(posts), engine="heuristic", post_count=len(posts), stats=stats)


def _count_all(posts: Sequence[Post], key: str) -> Dict[str, int]:
    counter: Dict[str, int] = {}
    for post in posts:
        for item in extract_entities(post.display_text).get(key, []):
            counter[item] = counter.get(item, 0) + 1
    return counter


# --------------------------------------------------------------------------- #
# Feishu webhook
# --------------------------------------------------------------------------- #
FEISHU_CHUNK_CHARS = 3000
FEISHU_MESSAGE_CHARS = 12000


def feishu_sign(secret: str, timestamp: str) -> str:
    string_to_sign = "{}\n{}".format(timestamp, secret)
    digest = hmac.new(string_to_sign.encode("utf-8"), digestmod=hashlib.sha256).digest()
    return base64.b64encode(digest).decode("utf-8")


def chunk_markdown(body: str, chunk_size: int = FEISHU_CHUNK_CHARS) -> List[str]:
    """Split markdown on line boundaries so no chunk exceeds `chunk_size`."""
    chunks: List[str] = []
    current: List[str] = []
    current_len = 0
    for line in (body or "").split("\n"):
        while len(line) > chunk_size:
            if current:
                chunks.append("\n".join(current))
                current, current_len = [], 0
            chunks.append(line[:chunk_size])
            line = line[chunk_size:]
        if current_len + len(line) + 1 > chunk_size and current:
            chunks.append("\n".join(current))
            current, current_len = [], 0
        current.append(line)
        current_len += len(line) + 1
    if current:
        chunks.append("\n".join(current))
    return [c for c in chunks if c.strip()] or [""]


def split_message(body: str, limit: int = FEISHU_MESSAGE_CHARS) -> List[str]:
    """Split a long digest into several webhook messages."""
    if len(body) <= limit:
        return [body]
    messages: List[str] = []
    current: List[str] = []
    current_len = 0
    for chunk in chunk_markdown(body, chunk_size=limit // 2 or 1):
        if current_len + len(chunk) + 1 > limit and current:
            messages.append("\n".join(current))
            current, current_len = [], 0
        current.append(chunk)
        current_len += len(chunk) + 1
    if current:
        messages.append("\n".join(current))
    return messages


def build_card(title: str, body: str, footer: str) -> Dict[str, Any]:
    elements: List[Dict[str, Any]] = []
    for chunk in chunk_markdown(body):
        elements.append({"tag": "div", "text": {"tag": "lark_md", "content": chunk}})
    elements.append({"tag": "hr"})
    elements.append({"tag": "note", "elements": [{"tag": "plain_text", "content": footer}]})
    return {
        "msg_type": "interactive",
        "card": {
            "config": {"wide_screen_mode": True, "enable_forward": True},
            "header": {
                "title": {"tag": "plain_text", "content": title},
                "template": "blue",
            },
            "elements": elements,
        },
    }


def build_text_message(title: str, body: str, footer: str) -> Dict[str, Any]:
    return {
        "msg_type": "text",
        "content": {"text": "{}\n\n{}\n\n{}".format(title, body, footer)},
    }


def send_to_feishu(
    webhook: str,
    payload: Dict[str, Any],
    secret: str = "",
    timeout: int = 20,
) -> Dict[str, Any]:
    if not webhook:
        raise RuntimeError("FEISHU_WEBHOOK_URL is not configured")
    attempts = 4
    for attempt in range(1, attempts + 1):
        body = dict(payload)
        if secret:
            timestamp = str(int(time.time()))
            body["timestamp"] = timestamp
            body["sign"] = feishu_sign(secret, timestamp)

        data = http_post_json(webhook, body, timeout=timeout, retries=3)
        if not isinstance(data, dict):
            raise RuntimeError("unexpected Feishu response: {}".format(data))
        code = data.get("code", data.get("StatusCode", data.get("statusCode")))
        if code in (0, "0", None):
            return data
        if code in (11232, "11232", 11233, "11233") and attempt < attempts:
            sleep_for = 30.0 * (2 ** (attempt - 1))
            LOG.warning(
                "Feishu frequency limited the message; retrying %s/%s in %.0fs",
                attempt,
                attempts,
                sleep_for,
            )
            time.sleep(sleep_for)
            continue
        raise RuntimeError(
            "Feishu rejected the message (code={}, msg={})".format(code, data.get("msg") or data.get("StatusMessage"))
        )
    raise AssertionError("unreachable")


def publish_digest(cfg: Config, title: str, body: str, footer: str) -> None:
    parts = split_message(body)
    total = len(parts)
    for index, part in enumerate(parts, start=1):
        part_title = title if total == 1 else "{} ({}/{})".format(title, index, total)
        payload = (
            build_card(part_title, part, footer)
            if cfg.feishu_use_card
            else build_text_message(part_title, part, footer)
        )
        send_to_feishu(cfg.feishu_webhook, payload, secret=cfg.feishu_secret, timeout=cfg.timeout)
        LOG.info("sent message %s/%s to Feishu", index, total)
        if index < total:
            time.sleep(1.0)


# --------------------------------------------------------------------------- #
# De-duplication state
# --------------------------------------------------------------------------- #
def load_state(path: str) -> Dict[str, Any]:
    if not path or not os.path.isfile(path):
        return {"sent_ids": [], "last_run": None}
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        if isinstance(data, dict):
            data.setdefault("sent_ids", [])
            return data
    except (OSError, ValueError) as exc:
        LOG.warning("could not read state file %s: %s", path, exc)
    return {"sent_ids": [], "last_run": None}


def save_state(path: str, state: Dict[str, Any], keep: int = 500) -> None:
    if not path:
        return
    state = dict(state)
    state["sent_ids"] = list(state.get("sent_ids", []))[-keep:]
    state["last_run"] = datetime.now(CST).isoformat()
    try:
        directory = os.path.dirname(os.path.abspath(path))
        if directory and not os.path.isdir(directory):
            os.makedirs(directory, exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(state, handle, ensure_ascii=False, indent=2)
    except OSError as exc:
        LOG.warning("could not write state file %s: %s", path, exc)


# --------------------------------------------------------------------------- #
# Pipeline
# --------------------------------------------------------------------------- #
def run(cfg: Config) -> int:
    ensure_utf8_stdout()
    now = datetime.now(CST)
    since = now - timedelta(hours=cfg.hours)
    window = "{} ~ {}".format(since.strftime("%Y-%m-%d %H:%M"), now.strftime("%Y-%m-%d %H:%M"))
    LOG.info("time window (Beijing): %s", window)

    maintenance = maintain_cookie(cfg)
    manual_action = getattr(maintenance, "manual_action", "")

    try:
        posts, backend = fetch_posts(cfg, since)
    except HttpError as exc:
        refresh = try_refresh_cookie(cfg, "抓取失败后重试")
        if refresh:
            manual_action = ""
            try:
                posts, backend = fetch_posts(cfg, since)
            except HttpError as retry_exc:
                exc = retry_exc
            else:
                return _run_with_posts(
                    cfg, posts, backend, now, since, window, manual_action=manual_action
                )
        else:
            manual_action = getattr(refresh, "manual_action", "") or manual_action
        LOG.error("failed to fetch Weibo posts: %s", exc)
        if not cfg.dry_run and cfg.feishu_webhook:
            try:
                body = "抓取 @{} 微博时出错：\n{}".format(
                    cfg.screen_name, truncate(str(exc), 900)
                )
                body = _append_manual_action(body, manual_action)
                send_to_feishu(
                    cfg.feishu_webhook,
                    build_text_message(
                        "⚠️ 微博抓取失败",
                        body,
                        "时间窗口 {}（北京时间）".format(window),
                    ),
                    secret=cfg.feishu_secret,
                    timeout=cfg.timeout,
                )
                LOG.info("sent failure and manual-action report to Feishu")
            except Exception as send_exc:  # noqa: BLE001
                LOG.error("could not report the failure to Feishu: %s", send_exc)
        return 2

    return _run_with_posts(
        cfg, posts, backend, now, since, window, manual_action=manual_action
    )


def _run_with_posts(
    cfg: Config,
    posts: List[Post],
    backend: str,
    now: datetime,
    since: datetime,
    window: str,
    manual_action: str = "",
) -> int:
    state = load_state(cfg.state_file) if cfg.dedupe else {"sent_ids": []}
    already_sent = set(state.get("sent_ids", []))

    total_fetched = len(posts)
    if cfg.dedupe:
        posts = [p for p in posts if p.id not in already_sent]

    if cfg.stock_filter:
        kept = [p for p in posts if is_stock_related(p.display_text, cfg.stock_threshold)]
        LOG.info("stock filter kept %s of %s posts", len(kept), len(posts))
        posts = kept

    title_prefix = "⚠️" if manual_action else "📈"
    title_suffix = " · 需要手动操作" if manual_action else ""
    title = "{} @{} 微博股市摘要 · 近{}小时{}".format(
        title_prefix, cfg.screen_name, _fmt_hours(cfg.hours), title_suffix
    )

    if not posts:
        LOG.info("no posts to report")
        body = "过去 {} 小时内没有抓取到与股市相关的新微博。".format(
            _fmt_hours(cfg.hours)
        )
        body = _append_manual_action(body, manual_action)
        if cfg.dry_run:
            print("[dry-run] {}".format(body))
            return 0
        if (cfg.notify_when_empty or manual_action) and cfg.feishu_webhook:
            publish_digest(
                cfg,
                title,
                body,
                "时间窗口 {}（北京时间） · 抓取 {} 条".format(window, total_fetched),
            )
        if cfg.dedupe:
            save_state(cfg.state_file, state)
        return 0

    summary = summarize(posts, cfg)
    report_body = _append_manual_action(summary.body, manual_action)
    footer = "来源 weibo.com/u/{} · 时间窗口 {}（北京时间） · {} 条 · 数据源 {} · 摘要引擎 {} · 仅供参考，不构成投资建议".format(
        cfg.uid, window, len(posts), backend, summary.engine
    )

    if cfg.dry_run:
        print("=" * 72)
        print(title)
        print("=" * 72)
        print(report_body)
        print("-" * 72)
        print(footer)
        print("=" * 72)
        print("[dry-run] 未发送到飞书。")
        return 0

    publish_digest(cfg, title, report_body, footer)

    if cfg.dedupe:
        state["sent_ids"] = sorted(already_sent | {p.id for p in posts})
        save_state(cfg.state_file, state)
    return 0


def _fmt_hours(hours: float) -> str:
    return str(int(hours)) if float(hours).is_integer() else "{:g}".format(hours)


def _append_manual_action(body: str, manual_action: str) -> str:
    if not manual_action:
        return body
    return "{}\n\n---\n\n**⚠️ 需要手动操作**\n{}".format(body, manual_action)


def ensure_utf8_stdout() -> None:
    """Make Chinese output safe on Windows consoles / redirected files."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except Exception:  # pragma: no cover - non-reconfigurable stream
            pass


# --------------------------------------------------------------------------- #
# Setup / diagnostics commands
# --------------------------------------------------------------------------- #
def update_dotenv(path: str, key: str, value: str) -> None:
    """Insert or replace a single KEY=VALUE line, leaving the rest of .env intact."""
    lines: List[str] = []
    if os.path.isfile(path):
        with open(path, "r", encoding="utf-8-sig") as handle:
            lines = handle.read().split("\n")

    replaced = False
    for index, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("export "):
            stripped = stripped[7:].strip()
        if stripped.split("=", 1)[0].strip() == key:
            lines[index] = "{}={}".format(key, value)
            replaced = True
            break
    if not replaced:
        if lines and lines[-1].strip() == "":
            lines[-1] = "{}={}".format(key, value)
            lines.append("")
        else:
            lines.append("{}={}".format(key, value))

    with open(path, "w", encoding="utf-8") as handle:
        handle.write("\n".join(lines))


def persist_cookie(cfg: Config, cookie: str) -> None:
    """Store a freshly obtained cookie in memory and in ``.env``."""
    cfg.weibo_cookie = cookie
    update_dotenv(os.path.join(BASE_DIR, ".env"), "WEIBO_COOKIE", cookie)


def _cookie_login_action(detail: str, install_playwright: bool = False) -> str:
    commands = []
    if install_playwright:
        commands.extend(
            [
                "`pip install playwright`",
                "`python -m playwright install chromium`",
            ]
        )
    commands.extend(
        [
            "`cd {}`".format(BASE_DIR),
            "`python weibo_feishu_digest.py --login`",
            "`python weibo_feishu_digest.py --check`",
        ]
    )
    return "{}\n\n请在运行定时任务的电脑上依次执行：\n{}".format(
        truncate(detail, 500),
        "\n".join("{}. {}".format(index, command) for index, command in enumerate(commands, 1)),
    )


def try_refresh_cookie(cfg: Config, reason: str) -> CookieRefreshResult:
    """Best-effort headless cookie renewal. Never raises."""
    if not cfg.auto_refresh_cookie:
        return CookieRefreshResult(
            manual_action=_cookie_login_action(
                "微博 Cookie 自动续期已关闭。请先把 .env 中的 AUTO_REFRESH_COOKIE 设为 true。"
            )
        )
    try:
        import weibo_cookie_refresh as wcr
    except Exception as exc:  # noqa: BLE001
        LOG.debug("cookie refresh module unavailable: %s", exc)
        return CookieRefreshResult(
            manual_action=_cookie_login_action(
                "无法加载微博 Cookie 自动续期模块：{}".format(exc),
                install_playwright=True,
            )
        )
    if not wcr.playwright_available():
        return CookieRefreshResult(
            manual_action=_cookie_login_action(
                "未安装 Playwright，无法自动维护微博登录状态。",
                install_playwright=True,
            )
        )
    if not wcr.profile_exists():
        return CookieRefreshResult(
            manual_action=_cookie_login_action(
                "尚未创建专用微博浏览器配置，需要完成一次登录。"
            )
        )

    LOG.info("refreshing the Weibo cookie from the browser profile (%s)", reason)
    try:
        cookie = wcr.refresh_cookie(cfg.uid, headless=True, timeout_ms=cfg.timeout * 1000)
    except Exception as exc:  # noqa: BLE001
        LOG.warning("automatic cookie refresh failed: %s", exc)
        return CookieRefreshResult(
            manual_action=_cookie_login_action(
                "专用微博浏览器配置已无法自动登录：{}".format(exc)
            )
        )
    persist_cookie(cfg, cookie)
    LOG.info("cookie refreshed - %s", wcr.expiry_note(cookie))
    return CookieRefreshResult(refreshed=True)


def maintain_cookie(cfg: Config) -> CookieRefreshResult:
    """Renew the cookie when configured and return any required human action."""
    if cfg.cookie_refresh_every_run:
        return try_refresh_cookie(cfg, "每日保活")

    try:
        import weibo_cookie_refresh as wcr
    except Exception as exc:  # noqa: BLE001
        if not cfg.weibo_cookie:
            return CookieRefreshResult(
                manual_action=_cookie_login_action(
                    "无法加载微博 Cookie 自动续期模块：{}".format(exc),
                    install_playwright=True,
                )
            )
        return CookieRefreshResult()

    if not cfg.weibo_cookie:
        return try_refresh_cookie(cfg, "尚未配置 Cookie")

    left = wcr.days_left(cfg.weibo_cookie)
    if left is None:
        return CookieRefreshResult()
    if left > cfg.cookie_refresh_days:
        LOG.debug("cookie still valid for %.1f days", left)
        return CookieRefreshResult()

    if cfg.auto_refresh_cookie:
        LOG.info("cookie expires in %.1f days, renewing", left)
        refresh = try_refresh_cookie(cfg, "临近过期")
        if refresh:
            return refresh
        return refresh
    else:
        LOG.info("cookie expires in %.1f days; automatic renewal is disabled", left)

    if left <= cfg.cookie_warn_days:
        return CookieRefreshResult(
            manual_action=_cookie_login_action(
                "微博 Cookie 只剩 {:.1f} 天，并且自动续期已关闭。"
                "请把 .env 中的 AUTO_REFRESH_COOKIE 设为 true。".format(left)
            )
        )
    return CookieRefreshResult()


def cmd_login(cfg: Config) -> int:
    """One-off interactive login into the script's own browser profile."""
    ensure_utf8_stdout()
    try:
        import weibo_cookie_refresh as wcr
    except Exception as exc:  # noqa: BLE001
        print("无法加载 weibo_cookie_refresh 模块：{}".format(exc))
        return 1

    # If a working cookie already exists, adopt it into the profile silently -
    # no login window, no QR code.
    if cfg.weibo_cookie and not wcr.profile_exists():
        print("检测到现有 Cookie，正在用它初始化专用浏览器配置（无需扫码）…")
        try:
            cookie = wcr.seed_profile(cfg.uid, cfg.weibo_cookie, timeout_ms=cfg.timeout * 1000)
        except Exception as exc:  # noqa: BLE001
            print("自动初始化失败（{}），改为打开浏览器手动登录。\n".format(exc))
        else:
            persist_cookie(cfg, cookie)
            print("初始化成功。{}".format(wcr.expiry_note(cookie)))
            print("正在验证配置能否持久保存登录状态…")
            try:
                verified = wcr.refresh_cookie(cfg.uid, headless=True, timeout_ms=cfg.timeout * 1000)
            except Exception as exc:  # noqa: BLE001
                print("验证失败（{}）。请改用手动登录：--login（先删除 {}）".format(exc, wcr.PROFILE_DIR))
                return 2
            persist_cookie(cfg, verified)
            print("验证通过，浏览器配置保存在 {}".format(wcr.PROFILE_DIR))
            print("之后每天的定时任务会自动续期，无需再手动操作。")
            return 0

    try:
        cookie = wcr.interactive_login(cfg.uid)
    except wcr.RefreshError as exc:
        print("\n登录失败：{}".format(exc))
        return 2
    except Exception as exc:  # noqa: BLE001
        print("\n登录出错：{}: {}".format(type(exc).__name__, exc))
        return 2

    persist_cookie(cfg, cookie)
    print("已写入 {}".format(os.path.join(BASE_DIR, ".env")))
    print(wcr.expiry_note(cookie))
    print("\n浏览器配置保存在 {}".format(wcr.PROFILE_DIR))
    print("之后每天的定时任务会自动续期，无需再手动操作。")
    return 0


def cmd_refresh_cookie(cfg: Config) -> int:
    """Headless renewal, the same path the daily job uses."""
    ensure_utf8_stdout()
    try:
        import weibo_cookie_refresh as wcr
    except Exception as exc:  # noqa: BLE001
        print("无法加载 weibo_cookie_refresh 模块：{}".format(exc))
        return 1

    print("旧 Cookie：{}".format(wcr.expiry_note(cfg.weibo_cookie) if cfg.weibo_cookie else "未配置"))
    try:
        cookie = wcr.refresh_cookie(cfg.uid, headless=True, timeout_ms=cfg.timeout * 1000)
    except wcr.RefreshError as exc:
        print("\n刷新失败：{}".format(exc))
        return 2
    except Exception as exc:  # noqa: BLE001
        print("\n刷新出错：{}: {}".format(type(exc).__name__, exc))
        return 2

    persist_cookie(cfg, cookie)
    print("刷新成功。新 Cookie：{}".format(wcr.expiry_note(cookie)))
    return 0


def _print_cookie_health(cfg: Config) -> None:
    try:
        import weibo_cookie_refresh as wcr
    except Exception:  # noqa: BLE001
        return
    if cfg.weibo_cookie:
        print("Cookie 有效期: {}".format(wcr.expiry_note(cfg.weibo_cookie)))
    has_pw = wcr.playwright_available()
    has_profile = wcr.profile_exists()
    if has_pw and has_profile:
        status = (
            "已启用（每次运行自动续期，无需手动贴 Cookie）"
            if cfg.cookie_refresh_every_run
            else "已启用（Cookie 剩余 {:.1f} 天时自动续期）".format(
                cfg.cookie_refresh_days
            )
        )
    elif has_pw:
        status = "playwright 已装，但还没登录 → 运行一次 --login"
    else:
        status = "未启用 → pip install playwright && python -m playwright install chromium && --login"
    print("自动续期    : {}".format(status if cfg.auto_refresh_cookie else "已被 AUTO_REFRESH_COOKIE=false 关闭"))
    reminder = (
        "已启用（需要手动操作时写入飞书日报）"
        if cfg.feishu_webhook
        else "未启用（未配置飞书 Webhook）"
    )
    print("到期提醒    : {}".format(reminder))


def check_weibo(cfg: Config) -> List[Tuple[str, bool, str]]:
    """Probe every configured backend; return (name, ok, detail) per backend."""
    results: List[Tuple[str, bool, str]] = []
    for client in build_clients(cfg):
        try:
            count = client.probe()
            results.append((client.name, True, "page 1 returned {} posts".format(count)))
        except Exception as exc:  # noqa: BLE001 - report, never raise
            results.append((client.name, False, str(exc)))
    return results


def cmd_check(cfg: Config) -> int:
    ensure_utf8_stdout()
    maintenance = maintain_cookie(cfg)
    print("=" * 72)
    print("配置自检")
    print("=" * 72)
    print("微博用户    : {} (uid={})".format(cfg.screen_name, cfg.uid))
    print("时间窗口    : 最近 {} 小时".format(_fmt_hours(cfg.hours)))
    print("Cookie      : {}".format("已配置 ({} 字符)".format(len(cfg.weibo_cookie))
                                    if cfg.weibo_cookie else "未配置 ← 时间线抓取需要它"))
    _print_cookie_health(cfg)
    print("飞书 Webhook: {}".format("已配置" if cfg.feishu_webhook else "未配置"))
    print("摘要引擎    : {}{}".format(
        cfg.summarizer, "（已配置 LLM_API_KEY）" if cfg.llm_api_key else "（无 LLM_API_KEY，用关键词摘要）"))
    print("-" * 72)
    if maintenance.manual_action:
        print("需要手动操作:\n{}".format(maintenance.manual_action.replace("`", "")))
        print("-" * 72)

    ok_any = False
    for name, ok, detail in check_weibo(cfg):
        print("[{}] {:<12} {}".format("OK " if ok else "FAIL", name, detail))
        ok_any = ok_any or ok
    print("=" * 72)

    if not ok_any:
        print(COOKIE_HELP.format(uid=cfg.uid))
        print("\n设置好 Cookie 后运行： python weibo_feishu_digest.py --set-cookie")
        return 2
    print("微博抓取正常，可以运行： python weibo_feishu_digest.py --dry-run")
    return 0


def cmd_set_cookie(cfg: Config) -> int:
    ensure_utf8_stdout()
    print(COOKIE_HELP.format(uid=cfg.uid))
    print("-" * 72)
    print("请把整行 Cookie 粘贴到下面，然后回车（输入内容不会被上传到任何第三方）：")
    try:
        raw = sys.stdin.readline()
    except KeyboardInterrupt:  # pragma: no cover
        return 130
    cookie = (raw or "").strip().strip('"').strip("'")
    if cookie.lower().startswith("cookie:"):
        cookie = cookie[7:].strip()
    if not cookie or "=" not in cookie:
        print("没有读到有效的 Cookie，已取消。")
        return 1

    cfg.weibo_cookie = cookie
    print("\n正在验证…")
    results = check_weibo(cfg)
    for name, ok, detail in results:
        print("[{}] {:<12} {}".format("OK " if ok else "FAIL", name, detail))

    if not any(ok for _, ok, _ in results):
        print("\nCookie 验证失败，未写入 .env。请确认是在已登录状态下复制的完整 Cookie。")
        return 2

    env_path = os.path.join(BASE_DIR, ".env")
    update_dotenv(env_path, "WEIBO_COOKIE", cookie)
    print("\n已写入 {}（该文件已被 .gitignore 忽略）。".format(env_path))
    print("现在可以运行： python weibo_feishu_digest.py --dry-run")
    return 0


def cmd_test_feishu(cfg: Config) -> int:
    ensure_utf8_stdout()
    if not cfg.feishu_webhook:
        print("未配置 FEISHU_WEBHOOK_URL。")
        return 1
    body = (
        "**这是一条连通性测试消息**\n\n"
        "• 收到本条即表示飞书推送链路正常\n"
        "• 监控对象：[@{} 微博主页](https://weibo.com/u/{})\n"
        "• 计划：每天 09:00 汇总最近 {} 小时的股市相关内容"
    ).format(cfg.screen_name, cfg.uid, _fmt_hours(cfg.hours))
    payload = (
        build_card("🔧 微博股市摘要 · 连通性测试", body, "来自 social-media-analysis 部署自检")
        if cfg.feishu_use_card
        else build_text_message("🔧 微博股市摘要 · 连通性测试", body, "部署自检")
    )
    try:
        send_to_feishu(cfg.feishu_webhook, payload, secret=cfg.feishu_secret, timeout=cfg.timeout)
    except Exception as exc:  # noqa: BLE001
        print("发送失败：{}".format(exc))
        return 2
    print("已发送测试消息，请到飞书查看。")
    return 0


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="weibo_feishu_digest",
        description="Summarize a Weibo user's recent stock posts and push them to Feishu.",
    )
    parser.add_argument("--uid", help="Weibo numeric user id (default: {})".format(DEFAULT_UID))
    parser.add_argument("--screen-name", help="Display name used in the message title")
    parser.add_argument("--hours", type=float, help="Look-back window in hours (default: 24)")
    parser.add_argument("--max-pages", type=int, help="Max timeline pages to fetch")
    parser.add_argument(
        "--backend",
        choices=["auto", "mobile", "pc"],
        help="Which Weibo API to use: mobile=m.weibo.cn, pc=weibo.com (default: auto)",
    )
    parser.add_argument("--cookie", help="Raw Weibo Cookie header (overrides WEIBO_COOKIE)")
    parser.add_argument("--webhook", help="Feishu webhook URL (overrides FEISHU_WEBHOOK_URL)")
    parser.add_argument("--secret", help="Feishu webhook signing secret")
    parser.add_argument(
        "--summarizer",
        choices=["auto", "llm", "heuristic", "none"],
        help="Summarization engine (default: auto - LLM when LLM_API_KEY is set)",
    )
    parser.add_argument("--no-stock-filter", action="store_true", help="Keep every post, not just stock-related ones")
    parser.add_argument("--no-dedupe", action="store_true", help="Do not skip posts already sent in a previous run")
    parser.add_argument("--no-card", action="store_true", help="Send a plain-text message instead of a card")
    parser.add_argument("--quiet-when-empty", action="store_true", help="Send nothing when there is no fresh post")
    parser.add_argument("--state-file", help="Path of the de-duplication state file")
    parser.add_argument("--dry-run", action="store_true", help="Print the digest instead of sending it")
    parser.add_argument("--check", action="store_true", help="Verify configuration and Weibo access, then exit")
    parser.add_argument("--set-cookie", action="store_true", help="Paste a Weibo cookie, validate it and save it to .env")
    parser.add_argument("--login", action="store_true", help="Log in once in a browser window; the cookie then renews itself")
    parser.add_argument("--refresh-cookie", action="store_true", help="Renew the cookie headlessly from the saved browser profile")
    parser.add_argument("--no-auto-refresh", action="store_true", help="Do not renew the cookie automatically during a run")
    parser.add_argument("--test-feishu", action="store_true", help="Send a connectivity test message to Feishu and exit")
    parser.add_argument("--log-file", help="Also append logs to this file")
    parser.add_argument("-v", "--verbose", action="store_true", help="Verbose logging")
    parser.add_argument("--self-test", action="store_true", help="Run the offline unit tests and exit")
    parser.add_argument("--version", action="version", version="%(prog)s {}".format(__version__))
    return parser


def configure_logging(verbose: bool, log_file: Optional[str]) -> None:
    handlers: List[logging.Handler] = [logging.StreamHandler(sys.stderr)]
    if log_file:
        directory = os.path.dirname(os.path.abspath(log_file))
        if directory and not os.path.isdir(directory):
            try:
                os.makedirs(directory, exist_ok=True)
            except OSError:
                pass
        try:
            handlers.append(logging.FileHandler(log_file, encoding="utf-8"))
        except OSError as exc:  # pragma: no cover - defensive
            print("warning: cannot write log file {}: {}".format(log_file, exc), file=sys.stderr)
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        handlers=handlers,
        force=True,
    )


def apply_args(cfg: Config, args: argparse.Namespace) -> Config:
    if args.uid:
        cfg.uid = str(args.uid)
    if args.screen_name:
        cfg.screen_name = args.screen_name
    if args.hours is not None:
        cfg.hours = args.hours
    if args.max_pages is not None:
        cfg.max_pages = args.max_pages
    if args.backend:
        cfg.backend = args.backend
    if args.cookie:
        cfg.weibo_cookie = args.cookie
    if args.webhook:
        cfg.feishu_webhook = args.webhook
    if args.secret:
        cfg.feishu_secret = args.secret
    if args.summarizer:
        cfg.summarizer = args.summarizer
    if args.no_stock_filter:
        cfg.stock_filter = False
    if args.no_dedupe:
        cfg.dedupe = False
    if args.no_auto_refresh:
        cfg.auto_refresh_cookie = False
    if args.no_card:
        cfg.feishu_use_card = False
    if args.quiet_when_empty:
        cfg.notify_when_empty = False
    if args.state_file:
        cfg.state_file = args.state_file
    if args.dry_run:
        cfg.dry_run = True
    return cfg


def main(argv: Optional[Sequence[str]] = None) -> int:
    ensure_utf8_stdout()

    parser = build_parser()
    args = parser.parse_args(argv)
    configure_logging(args.verbose, args.log_file)

    if args.self_test:
        import unittest

        try:
            import test_weibo_feishu_digest as suite_module  # noqa: WPS433
        except ImportError:
            print("test_weibo_feishu_digest.py not found next to this script.", file=sys.stderr)
            return 1
        suite = unittest.defaultTestLoader.loadTestsFromModule(suite_module)
        result = unittest.TextTestRunner(verbosity=2).run(suite)
        return 0 if result.wasSuccessful() else 1

    load_dotenv()
    cfg = apply_args(Config.from_env(), args)

    if args.set_cookie:
        return cmd_set_cookie(cfg)
    if args.login:
        return cmd_login(cfg)
    if args.refresh_cookie:
        return cmd_refresh_cookie(cfg)
    if args.check:
        return cmd_check(cfg)
    if args.test_feishu:
        return cmd_test_feishu(cfg)

    if not cfg.feishu_webhook and not cfg.dry_run:
        LOG.error(
            "No Feishu webhook configured. Set FEISHU_WEBHOOK_URL in .env or pass --webhook."
        )
        return 1

    try:
        return run(cfg)
    except KeyboardInterrupt:  # pragma: no cover
        LOG.warning("interrupted")
        return 130
    except Exception as exc:  # noqa: BLE001
        LOG.exception("unhandled error: %s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
