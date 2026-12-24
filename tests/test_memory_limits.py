import hashlib
from email.message import Message
from io import BytesIO
from unittest.mock import Mock

import pytest

from hacker_news_summary_channel import content_fetcher, diagnostics, hn_client, service
from hacker_news_summary_channel.models import FrontPagePost, GeminiResponse, GeminiUsage


class LocalResponse(BytesIO):
    def __init__(self, data: bytes, content_type: str) -> None:
        super().__init__(data)
        self.headers = Message()
        self.headers["Content-Type"] = content_type
        self.read_sizes = []

    def read(self, size=-1):
        self.read_sizes.append(size)
        assert 0 <= size <= content_fetcher.DEFAULT_ARTICLE_BYTES + 1
        return super().read(size)


def fetch(monkeypatch, response):
    monkeypatch.setattr(content_fetcher, "urlopen", lambda request, timeout: response)
    return content_fetcher.fetch_article("https://example.org/story", 1, 10)


@pytest.mark.parametrize("length_header", [None, "5"])
def test_oversized_article_never_reaches_decoder(monkeypatch, length_header):
    limit = content_fetcher.DEFAULT_ARTICLE_BYTES
    response = LocalResponse(b"x" * (limit + 2), "text/html")
    if length_header:
        response.headers["Content-Length"] = length_header
    result = fetch(monkeypatch, response)
    assert result.content is result.raw_content is result.content_hash is None
    assert "exceeds" in result.error_message
    assert response.read_sizes == [limit + 1]
    assert response.closed


def test_exact_size_allowed(monkeypatch):
    response = LocalResponse(b"x" * content_fetcher.DEFAULT_ARTICLE_BYTES, "text/plain")
    result = fetch(monkeypatch, response)
    assert result.content == result.raw_content == result.gemini_input_text == "x" * 10


@pytest.mark.parametrize("mime", ["application/pdf", "video/mp4", "image/jpeg"])
def test_binary_goes_to_url_fallback_without_reading(monkeypatch, mime):
    response = LocalResponse(b"data", mime)
    result = fetch(monkeypatch, response)
    assert result.content is None
    assert mime in result.error_message
    assert not response.read_sizes
    assert response.closed


def test_html_filter_and_hash(monkeypatch):
    response = LocalResponse(b"<script>foo</script><p>Hello   world</p>", "text/html")
    result = fetch(monkeypatch, response)
    assert result.content == "Hello worl"
    assert result.content_hash == hashlib.sha256(b"Hello worl").hexdigest()


@pytest.mark.parametrize("limit", [0, 1, 5, 6, 7, 25, 24000])
def test_comment_prefix_matches_original_cache_key(monkeypatch, limit):
    items = {
        0: {"kids": [1, 2, 3, 4]},
        1: {"text": "First", "kids": [5]},
        2: {"deleted": True, "kids": [9]},
        3: {"text": "Third"},
        4: {"dead": True},
        5: {"text": "<p>Second &amp;amp; more</p>"},
    }
    monkeypatch.setattr(hn_client, "fetch_item", lambda i, timeout: items[i])
    expected = "First Second & more Third"[:limit]
    signature = "0:3:" + hashlib.sha256(expected.encode()).hexdigest()
    assert hn_client.fetch_comments_text(0, 1, limit) == (expected, signature)


def test_deep_thread_counts_comments_without_recursion(monkeypatch):
    def fetch_item(i, timeout):
        return {"kids": [i + 1] if i < 1500 else [], "text": str(i)}

    monkeypatch.setattr(hn_client, "fetch_item", fetch_item)
    text, signature = hn_client.fetch_comments_text(0, 1, 3)
    assert text == "1 2"
    assert signature.startswith("0:1500:")


def test_memory_can_be_logged_without_procfs(monkeypatch, caplog):
    def unavailable(path, **kwargs):
        raise FileNotFoundError

    monkeypatch.setattr(diagnostics.Path, "read_text", unavailable)
    with caplog.at_level("INFO"):
        with diagnostics.measure(True, "article_start", 17):
            pass
    assert "elapsed_ms" in caplog.text and "VmRSS" not in caplog.text


@pytest.mark.parametrize("mime", ["application/pdf", "text/html"])
@pytest.mark.parametrize("exhausted", [True, False])
def test_existing_url_context_respects_quota(tmp_path, monkeypatch, mime, exhausted):
    response = LocalResponse(b"123456789", mime)
    monkeypatch.setattr(content_fetcher, "urlopen", lambda request, timeout: response)
    post = FrontPagePost(
        1, 1, "Example", "https://example.org/story", "example.org", 200, 1, None, "story"
    )
    db = service.Storage(str(tmp_path / "app.db"))
    db.initialize()
    db.upsert_post(post)
    gemini = Mock()
    gemini.summarize_article_from_url.return_value = GeminiResponse("Summary", GeminiUsage())
    runner = service.PollingService(
        service.Config(article_max_download_bytes=8), db, gemini, Mock()
    )
    runner.gemini_daily_quota_exhausted = exhausted
    result = runner._generate_article_summary(post)
    gemini.summarize_article.assert_not_called()
    if exhausted:
        assert result.used_fallback
        gemini.summarize_article_from_url.assert_not_called()
        return
    assert result.summary == "Summary"
    gemini.summarize_article_from_url.assert_called_once()


def test_declared_oversize_rejected_before_read(monkeypatch):
    response = LocalResponse(b"", "text/plain")
    response.headers["Content-Length"] = "15000000"
    assert fetch(monkeypatch, response).content is None
    assert not response.read_sizes
    assert response.closed


@pytest.mark.parametrize("value", ["4", "12", "-2", "unknown"])
def test_incorrect_length_is_not_summarized(monkeypatch, value):
    response = LocalResponse(b"hello", "text/plain")
    response.headers["Content-Length"] = value
    assert fetch(monkeypatch, response).content is None


@pytest.mark.parametrize("data", [b"%PDF-1.7", b"GIF89a", b"hello\x00", b"PK\x03\x04", b"\xff"])
def test_binary_disguised_as_html(monkeypatch, data):
    response = LocalResponse(data, "text/html")
    assert fetch(monkeypatch, response).content is None


def test_missing_mime(monkeypatch):
    response = LocalResponse(b"%PDF-", "text/plain")
    del response.headers["Content-Type"]
    assert fetch(monkeypatch, response).content is None
    assert not response.read_sizes


def test_unsupported_encoding(monkeypatch):
    response = LocalResponse(b"compressed", "text/plain")
    response.headers["Content-Encoding"] = "gzip"
    assert fetch(monkeypatch, response).content is None
    assert not response.read_sizes


def test_unknown_charset(monkeypatch):
    response = LocalResponse(b"hello", "text/plain; charset=not-real")
    assert fetch(monkeypatch, response).content is None


@pytest.mark.parametrize("limit,expected", [(9, None), (10, "helloworld")])
def test_chunked_http_response(monkeypatch, limit, expected):
    from http.client import HTTPResponse

    wire = BytesIO(
        b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nContent-Type: text/plain\r\n"
        b"\r\n5\r\nhello\r\n5\r\nworld\r\n0\r\n\r\n"
    )
    sock = Mock()
    sock.makefile.return_value = wire
    response = HTTPResponse(sock)
    response.begin()
    monkeypatch.setattr(content_fetcher, "urlopen", lambda *args, **kwargs: response)
    result = content_fetcher.fetch_article("https://example.org", 10, 30, max_bytes=limit)
    assert result.content == expected
    assert response.closed


def test_large_invisible_html_and_nested_entities(monkeypatch):
    body = (
        b"<script>" + b"x" * 400000 + b"</script><style>" + b" " * 400000 + b"</style>A &amp;amp; B"
    )
    result = fetch(monkeypatch, LocalResponse(body, "application/xhtml+xml"))
    assert result.content == "A & B"


def test_diagnostics_disabled_does_not_sample(monkeypatch):
    monkeypatch.setattr(diagnostics, "_memory_fields", lambda: pytest.fail("unexpected sample"))
    with diagnostics.measure(False, "comments"):
        pass


def test_diagnostics_report_sizes_and_omit_content(monkeypatch, caplog):
    response = LocalResponse(b"secret-data", "text/plain")
    response.headers["Content-Length"] = "11"
    monkeypatch.setattr(content_fetcher, "urlopen", lambda *args, **kwargs: response)
    monkeypatch.setattr(
        diagnostics.Path,
        "read_text",
        lambda *a, **kw: "VmHWM: 800 kB\nVmSwap: 12 kB\nVmRSS: 500 kB\n",
    )
    with caplog.at_level("INFO"):
        content_fetcher.fetch_article(
            "https://example.org/?token=hidden", 1, 4, diagnostics=True, hn_id=123
        )
    for field in [
        "hn_id=123",
        "VmHWM_KiB=800",
        "VmRSS_KiB=500",
        "VmSwap_KiB=12",
        "declared_bytes=11",
        "downloaded_bytes=11",
        "extracted_chars=4",
    ]:
        assert field in caplog.text
    assert "secret" not in caplog.text and "hidden" not in caplog.text


def test_api_response_bounds(monkeypatch):
    from hacker_news_summary_channel import http_limits, summarizer, telegram

    data = b"x" * (http_limits.API_RESPONSE_BYTES + 5)
    monkeypatch.setattr(summarizer, "urlopen", lambda *a, **kw: BytesIO(data))
    monkeypatch.setattr(telegram, "urlopen", lambda *a, **kw: BytesIO(data))
    with pytest.raises(summarizer.GeminiError, match="size limit"):
        summarizer.GeminiClient("fake", "fake", 1, 0, 0).summarize_article(
            "Title", None, "word", 20
        )
    with pytest.raises(RuntimeError, match="size limit"):
        telegram.TelegramClient("fake", "@test", "HTML", 1, 4096).send_message("test")
    with pytest.raises(http_limits.ResponseTooLarge):
        http_limits.read_bounded(BytesIO(data))


def test_large_thread_matches_legacy_text_and_count(monkeypatch):
    def item(i, timeout):
        if not i:
            return {"kids": list(range(1, 1001))}
        return {"text": "x" * 4096}

    monkeypatch.setattr(hn_client, "fetch_item", item)
    text, signature = hn_client.fetch_comments_text(0, 1, 24000)
    expected = ("x" * 4096 + " ") * 6
    assert text == expected[:24000]
    assert signature == "0:1000:" + hashlib.sha256(text.encode()).hexdigest()
