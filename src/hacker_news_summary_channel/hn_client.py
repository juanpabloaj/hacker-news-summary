from __future__ import annotations

import hashlib
import json
import logging
import re
import ssl
import time
from html import unescape
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .http_limits import ResponseTooLarge, read_bounded
from .content_fetcher import get_domain, normalize_text
from .models import FrontPagePost

LOGGER = logging.getLogger(__name__)

HN_FRONT_PAGE_URL = "https://news.ycombinator.com/"
HN_ITEM_API_URL = "https://hacker-news.firebaseio.com/v0/item/{item_id}.json"
USER_AGENT = "Mozilla/5.0 (compatible; HackerNewsResumeChannel/0.1)"
FETCH_MAX_RETRIES = 3
RETRY_DELAY_SECONDS = 1.0


def fetch_front_page_posts(timeout_seconds: int) -> list[FrontPagePost]:
    try:
        html = _fetch_text(HN_FRONT_PAGE_URL, timeout_seconds)
    except (HTTPError, URLError, TimeoutError, ConnectionResetError, ResponseTooLarge):
        LOGGER.exception("Failed to fetch Hacker News front page after retries.")
        return []
    entries = _parse_front_page_entries(html)
    posts: list[FrontPagePost] = []
    for entry in entries:
        item = fetch_item(entry["hn_id"], timeout_seconds)
        if not item or item.get("deleted") or item.get("dead"):
            continue
        url = item.get("url")
        text = normalize_text(_html_to_plain(item.get("text", ""))) if item.get("text") else None
        posts.append(
            FrontPagePost(
                hn_id=entry["hn_id"],
                rank=entry["rank"],
                title=item.get("title", "Untitled"),
                url=url,
                domain=get_domain(url),
                score=int(item.get("score", 0)),
                comment_count=int(item.get("descendants", 0)),
                text=text,
                post_type=item.get("type", "story"),
            )
        )
    return posts


def fetch_item(item_id: int, timeout_seconds: int) -> dict[str, Any] | None:
    url = HN_ITEM_API_URL.format(item_id=item_id)
    try:
        raw_json = _fetch_text(url, timeout_seconds)
    except (HTTPError, URLError, TimeoutError, ConnectionResetError, ResponseTooLarge):
        LOGGER.warning("Failed to fetch Hacker News item %s after retries.", item_id)
        return None
    return json.loads(raw_json)


def fetch_comments_text(item_id: int, timeout_seconds: int, max_chars: int) -> tuple[str, str]:
    item = fetch_item(item_id, timeout_seconds)
    if not item:
        return "", "empty"
    # Keep depth-first order and count every nonempty comment for the cache key,
    # but retain only the normalized prefix that can reach Gemini.
    pending = list(reversed(item.get("kids", [])))
    parts: list[str] = []
    count = 0
    remaining = max_chars
    while pending:
        child = fetch_item(pending.pop(), timeout_seconds)
        if not child or child.get("deleted") or child.get("dead"):
            continue
        pending.extend(reversed(child.get("kids", [])))
        if not child.get("text"):
            continue
        plain = normalize_text(_html_to_plain(child["text"]))
        if not plain:
            continue
        count += 1
        if remaining <= 0:
            continue
        # The former final normalization unescaped entities once more.
        piece = normalize_text(plain)
        if not piece:
            continue
        if parts:
            remaining -= 1  # Space between normalized comments.
        part = piece[:remaining]
        parts.append(part)
        remaining -= len(part)
    normalized = " ".join(parts)
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
    return normalized, f"{item_id}:{count}:{digest}"


def _fetch_text(url: str, timeout_seconds: int) -> str:
    request = Request(url, headers={"User-Agent": USER_AGENT})
    for attempt in range(1, FETCH_MAX_RETRIES + 1):
        try:
            with urlopen(request, timeout=timeout_seconds) as response:
                charset = response.headers.get_content_charset() or "utf-8"
                return read_bounded(response).decode(charset, errors="replace")
        except HTTPError as error:
            error.close()
            if attempt >= FETCH_MAX_RETRIES or not _should_retry_http_error(error):
                raise
            LOGGER.warning(
                "Transient HTTP error fetching %s on attempt %s/%s: %s",
                url,
                attempt,
                FETCH_MAX_RETRIES,
                error.code,
            )
        except URLError as error:
            if attempt >= FETCH_MAX_RETRIES or not _should_retry_url_error(error):
                raise
            LOGGER.warning(
                "Transient URL error fetching %s on attempt %s/%s: %s",
                url,
                attempt,
                FETCH_MAX_RETRIES,
                error.reason,
            )
        except TimeoutError as error:
            if attempt >= FETCH_MAX_RETRIES:
                raise
            LOGGER.warning(
                "Transient timeout fetching %s on attempt %s/%s: %s",
                url,
                attempt,
                FETCH_MAX_RETRIES,
                error,
            )
        except ConnectionResetError as error:
            if attempt >= FETCH_MAX_RETRIES:
                raise
            LOGGER.warning(
                "Transient connection reset fetching %s on attempt %s/%s: %s",
                url,
                attempt,
                FETCH_MAX_RETRIES,
                error,
            )
        time.sleep(RETRY_DELAY_SECONDS * attempt)
    raise RuntimeError("Unreachable retry state in Hacker News fetch client.")


def _parse_front_page_entries(html: str) -> list[dict[str, int]]:
    pattern = re.compile(
        r'<tr class="athing(?: submission)?" id="(?P<id>\d+)">.*?<span class="rank">(?P<rank>\d+)\.</span>',
        re.S,
    )
    entries = []
    for match in pattern.finditer(html):
        entries.append({"hn_id": int(match.group("id")), "rank": int(match.group("rank"))})
    LOGGER.info("Fetched %s front page items.", len(entries))
    return entries


def _html_to_plain(html: str) -> str:
    return re.sub(r"<[^>]+>", " ", unescape(html))


def _should_retry_http_error(error: HTTPError) -> bool:
    return error.code in {429, 500, 502, 503, 504}


def _should_retry_url_error(error: URLError) -> bool:
    reason = error.reason
    if isinstance(reason, ssl.SSLEOFError):
        return True
    if isinstance(reason, TimeoutError):
        return True
    return True
