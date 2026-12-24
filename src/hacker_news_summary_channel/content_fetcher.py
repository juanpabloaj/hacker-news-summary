from __future__ import annotations

import hashlib
import logging
import re
from html import unescape
from html.parser import HTMLParser
from http.client import IncompleteRead, RemoteDisconnected
from typing import Final
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from .config import DEFAULT_ARTICLE_BYTES
from .diagnostics import measure
from .http_limits import ResponseTooLarge, read_bounded
from .models import FetchResult

LOGGER = logging.getLogger(__name__)
DEFAULT_USER_AGENT: Final[str] = (
    "Mozilla/5.0 (compatible; HackerNewsResumeChannel/0.1; +https://news.ycombinator.com/)"
)
HTML_TYPES = {"text/html", "application/xhtml+xml"}
ARTICLE_TYPES = HTML_TYPES | {"text/plain", "text/markdown"}
BINARY_SIGNATURES = (
    b"%PDF-",
    b"PK\x03\x04",
    b"\x1f\x8b",
    b"\x89PNG",
    b"\xff\xd8\xff",
    b"GIF87a",
    b"GIF89a",
    b"RIFF",
    b"ID3",
    b"OggS",
    b"Rar!",
    b"7z\xbc\xaf\x27\x1c",
)


class _VisibleTextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._chunks: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"script", "style", "noscript"}:
            self._skip_depth += 1

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style", "noscript"} and self._skip_depth > 0:
            self._skip_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            self._chunks.append(data)

    def get_text(self) -> str:
        return " ".join(self._chunks)


def fetch_article_or_text(
    url: str | None,
    fallback_text: str | None,
    timeout_seconds: int,
    max_chars: int,
    *,
    max_bytes: int = DEFAULT_ARTICLE_BYTES,
    diagnostics: bool = False,
    hn_id: int | None = None,
) -> FetchResult:
    if url:
        return fetch_article(
            url,
            timeout_seconds,
            max_chars,
            max_bytes=max_bytes,
            diagnostics=diagnostics,
            hn_id=hn_id,
        )
    if fallback_text:
        normalized = html_to_text(fallback_text, max_chars)
        return FetchResult(
            fetch_method="hn_post_text",
            content=normalized,
            content_hash=_hash_text(normalized),
            source_url=None,
            raw_content=fallback_text[:max_chars],
            gemini_input_text=normalized,
        )
    return FetchResult(
        fetch_method="missing_source",
        content=None,
        content_hash=None,
        source_url=url,
        error_message="No article URL or fallback text was available.",
    )


class _UnsupportedArticle(ValueError):
    """The caller can still try the existing Gemini URL-context path."""


def _read_article(
    url: str, timeout_seconds: int, max_bytes: int, diagnostics: bool, hn_id: int | None
) -> tuple[bytes, str, str]:
    request = Request(
        url, headers={"User-Agent": DEFAULT_USER_AGENT, "Accept-Encoding": "identity"}
    )
    with urlopen(request, timeout=timeout_seconds) as response:
        headers = response.headers
        content_type = headers.get_content_type() if headers.get("Content-Type") else "missing"
        length = headers.get("Content-Length")
        declared = None
        if length is not None:
            if not length.isascii() or not length.isdecimal() or len(length) > 20:
                raise _UnsupportedArticle("Invalid Content-Length")
            declared = int(length)
        if diagnostics:
            LOGGER.info(
                "Article hn_id=%s type=%.80r declared_bytes=%s", hn_id, content_type, declared
            )
        if content_type not in ARTICLE_TYPES:
            raise _UnsupportedArticle(f"Unsupported Content-Type: {content_type[:80]}")
        if headers.get("Content-Encoding", "identity").lower().strip() != "identity":
            raise _UnsupportedArticle("Unsupported Content-Encoding")
        if declared is not None and declared > max_bytes:
            raise _UnsupportedArticle(f"Article exceeds {max_bytes} bytes")
        body = read_bounded(response, max_bytes)
        if diagnostics:
            LOGGER.info("Article hn_id=%s downloaded_bytes=%d", hn_id, len(body))
        if declared is not None and len(body) != declared:
            raise _UnsupportedArticle("Incomplete article or incorrect Content-Length")
        return body, content_type, headers.get_content_charset() or "utf-8"


def fetch_article(
    url: str,
    timeout_seconds: int,
    max_chars: int,
    *,
    max_bytes: int = DEFAULT_ARTICLE_BYTES,
    diagnostics: bool = False,
    hn_id: int | None = None,
) -> FetchResult:
    if max_bytes <= 0:
        raise ValueError("max_bytes must be positive")

    def unavailable(reason: str) -> FetchResult:
        LOGGER.warning("Local article unavailable hn_id=%s reason=%s", hn_id, reason)
        return FetchResult(
            fetch_method="local_http_fetch",
            content=None,
            content_hash=None,
            source_url=url,
            error_message=reason,
        )

    try:
        with measure(diagnostics, "download", hn_id):
            body, content_type, charset = _read_article(
                url, timeout_seconds, max_bytes, diagnostics, hn_id
            )
    except HTTPError as error:
        error.close()
        return unavailable(f"HTTP error {error.code}")
    except URLError as error:
        return unavailable(f"URL error: {error.reason}")
    except TimeoutError:
        return unavailable("Timeout")
    except RemoteDisconnected:
        return unavailable("Remote disconnected")
    except IncompleteRead:
        return unavailable("Incomplete HTTP response")
    except (ResponseTooLarge, _UnsupportedArticle) as error:
        return unavailable(str(error))

    with measure(diagnostics, "extract", hn_id):
        # MIME labels alone cannot be trusted. Reject mislabeled binary bodies.
        if body[:1024].lstrip().startswith(BINARY_SIGNATURES) or b"\x00" in body:
            return unavailable("Binary article")
        try:
            decoded = body.decode(charset)
        except (LookupError, UnicodeError, ValueError):
            return unavailable("Invalid article character encoding")
        if content_type in HTML_TYPES:
            text = html_to_text(decoded, max_chars)
        else:
            text = normalize_text(decoded, max_chars)
        if diagnostics:
            LOGGER.info("Article hn_id=%s extracted_chars=%d", hn_id, len(text))
        if not text:
            return unavailable("No readable content extracted.")
        return FetchResult(
            fetch_method="local_http_fetch",
            content=text,
            content_hash=_hash_text(text),
            source_url=url,
            raw_content=decoded[:max_chars],
            gemini_input_text=text,
        )


def html_to_text(html: str, max_chars: int | None = None) -> str:
    extractor = _VisibleTextExtractor()
    extractor.feed(html)
    # Retain the legacy extra entity decode for nested escapes in cached articles.
    return normalize_text(unescape(extractor.get_text()), max_chars)


def normalize_text(text: str, max_chars: int | None = None) -> str:
    text = unescape(text)
    if max_chars is None:
        return re.sub(r"\s+", " ", text).strip()
    # Match the prefix of " ".join(text.split()) without splitting the entire page.
    parts = []
    remaining = max_chars
    for word in re.finditer(r"\S+", text):
        if remaining <= 0:
            break
        if parts:
            remaining -= 1
        part = text[word.start() : min(word.end(), word.start() + remaining)]
        parts.append(part)
        remaining -= len(part)
    return " ".join(parts)


def get_domain(url: str | None) -> str | None:
    if not url:
        return None
    parsed = urlparse(url)
    return parsed.netloc or None


def _hash_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
