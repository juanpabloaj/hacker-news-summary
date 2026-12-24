# Hacker News Summary Channel

`hacker_news_summary_channel` is a scheduled Python service that watches the Hacker News front page, summarizes selected posts and their comment threads in English, and publishes the results to a Telegram channel.

The service is designed to run from `cron` or another external scheduler. Each run performs a single polling cycle and exits.

When started from the repository or one of its subdirectories, the service automatically loads variables from a local `.env` file. For local runs, values from `.env` override inherited shell variables.

## Quick Start

```bash
uv sync --extra dev
cp .env.example .env
uv run python -m hacker_news_summary_channel
```

Useful commands:

```bash
uv run ruff format .
uv run python -m pytest
```

## Configuration

All runtime settings come from environment variables.

Common non-sensitive settings:

```env
POLL_INTERVAL_MINUTES=60
HN_MIN_POINTS=100
COMMENT_RESUMMARY_THRESHOLD=50
MAX_COMMENT_UPDATES_PER_POST=3
GEMINI_MODEL=gemini-2.5-flash-lite
DB_PATH=data/app.db
LOG_LEVEL=INFO
TELEGRAM_PARSE_MODE=HTML
TELEGRAM_MAX_MESSAGE_CHARS=4096
TELEGRAM_EXPANDABLE_SUMMARIES=true
REQUEST_TIMEOUT_SECONDS=20
GEMINI_TIMEOUT_SECONDS=60
GEMINI_MAX_RETRIES=4
GEMINI_RETRY_DELAY_SECONDS=4
GEMINI_TRANSIENT_FAILURE_LIMIT_PER_CYCLE=3
ARTICLE_MAX_DOWNLOAD_BYTES=1048576
MEMORY_DIAGNOSTICS_ENABLED=false
ARTICLE_MAX_CHARS=20000
COMMENTS_MAX_CHARS=24000
ARTICLE_SUMMARY_MAX_CHARS=1400
COMMENTS_SUMMARY_MAX_CHARS=2200
```

Required sensitive settings:

```env
GEMINI_API_KEY=
TELEGRAM_BOT_TOKEN=
TELEGRAM_CHANNEL_ID=
```

## Runtime Behavior

On each cycle, the service:

1. Fetches the Hacker News front page.
2. Filters posts with `score >= HN_MIN_POINTS`.
3. Persists state in SQLite.
4. Publishes two Telegram messages for new qualifying posts:
   - one article summary message
   - one comments summary message
   - only after both summaries have been generated successfully
5. Edits only the comments message when the comment increase reaches `COMMENT_RESUMMARY_THRESHOLD`.
6. Marks posts as inactive when they leave the front page.

For article content, the service uses a hybrid strategy:

- local HTTP fetch plus local text extraction first
- Gemini URL context as a fallback if local extraction fails and a URL exists
- one Gemini URL-context attempt if a local-content request returns no text
- article-summary fallback text if both fail

If Gemini daily quota is exhausted, the service stops making new Gemini requests for the rest of the current cycle and falls back gracefully. The service also stops making further Gemini requests for the rest of the cycle after too many consecutive transient Gemini failures such as `503` responses or timeouts. Initial publications are deferred until both summaries are available; fallback placeholder summaries are not published for new posts.

Successful Gemini responses without text are classified using `promptFeedback.blockReason` and
candidate `finishReason` metadata. Policy, safety, recitation, blocklist, prohibited-content,
language, and sensitive-PII reasons are terminal after the URL-context fallback also fails. The
post is then skipped without repeating the same requests in later cycles. Diagnostic metadata is
stored without prompts or generated content.

### Memory limits

`ARTICLE_MAX_DOWNLOAD_BYTES` sets the maximum article body accepted for local extraction
(default 1 MiB, positive integer). `ARTICLE_MAX_CHARS` separately limits the normalized text
passed to Gemini. A declared oversized response is rejected before reading its body. For
unknown lengths, the reader checks at most one extra byte to detect overflow. Oversized
articles are never summarized from a partial download.

Local extraction accepts HTML, XHTML, Markdown and plain text. PDFs, missing or unsupported
media types, detected binary data, compressed responses and invalid encodings follow the
existing Gemini URL-context path. URL retrieval can fail or consume Gemini quota. If no
summary is available, publication is deferred as usual. HN, Gemini and Telegram success
responses have an independent 2 MiB limit. HTTP error details are limited to 64 KiB.

Comment traversal keeps only the text prefix needed for the prompt. It still visits the
whole thread to preserve the nonempty comment count in the cache key.

Set `MEMORY_DIAGNOSTICS_ENABLED=true` with `LOG_LEVEL=INFO` to log stage timings, HN IDs
and article sizes. Linux also reports process RSS, peak RSS and swap in KiB from
`/proc/self/status`. The peak is cumulative across a cycle. Disable diagnostics after
investigating to reduce log volume.

## Telegram Output

Each tracked post produces exactly two Telegram messages.

Article message:

```text
Example Post Title
example.com • 187 points • 64 comments
https://news.ycombinator.com/item?id=12345678

<summary>
```

Comments message:

```text
Comments Summary for: Example Post Title
https://news.ycombinator.com/item?id=12345678

<summary>
```

The service enforces Telegram's message-size limit and sanitizes summaries to remove Markdown-style formatting that hurts readability in Telegram.

When `TELEGRAM_EXPANDABLE_SUMMARIES=true` (default), the summary body of both messages is wrapped in an expandable blockquote (`<blockquote expandable>…</blockquote>`). Telegram clients collapse the quote to the first few lines and show an "Expand" control so readers can scan headers and open only the summaries they care about. Set `TELEGRAM_EXPANDABLE_SUMMARIES=false` to emit plain summaries instead. Accepted values: `true`/`false`, `1`/`0`, `yes`/`no`, `on`/`off` (case-insensitive). Requires Telegram clients from Bot API 7.0 (Feb 2024) or later for the collapse behavior; older clients render it as a normal blockquote.

## Model and Quota Notes

The service uses Gemini via `GEMINI_MODEL`. Do not assume the model name shown in Google AI Studio is the exact API model ID.

Before changing models, verify both:

- the exact model ID supported by your API key
- the effective quotas for that key and project

Reference:

- https://aistudio.google.com/rate-limit

Published quota tables are only general guidance. The effective quota for a specific project can differ from the public documentation.

## Logging and Failure Behavior

The service logs:

- effective startup configuration, with secrets masked
- per-cycle Gemini token usage totals and deltas
- per-cycle operational counts such as qualifying posts, publications, updates, failures, and Gemini call count
- no-text response reasons; sanitized Gemini diagnostic metadata is persisted for auditing

Expected failures are handled defensively:

- article fetch failures do not block comment summaries
- Gemini failures fall back internally and defer initial publication to a later cycle
- article no-text responses get one URL-context fallback before terminal failures are persisted
- comment summarization is skipped when the article summary is unavailable
- repeated transient Gemini failures trip a per-cycle circuit breaker to avoid wasting time on more requests
- duplicate Telegram publications are avoided through SQLite state
- partial initial Telegram publications are rolled back if the second send fails
- one post failure does not stop the rest of the cycle

## Execution

Example `cron` entry:

```cron
0 * * * * /path/to/venv/bin/python -m hacker_news_summary_channel
```

The process runs one cycle and exits.

## Development

- All source code, comments, prompts, logs, and documentation must be in English.
- Use `uv` for dependency management and execution.
- Format Python code with `uv run ruff format .`.
- Run tests with `uv run python -m pytest`.

### Offline memory benchmark

Run `uv run python benchmarks/memory.py` on Linux or macOS. Each workload runs in a fresh
process using synthetic data. The output reports peak RSS, elapsed seconds, response bytes
read and the normalized text digest or URL fallback decision. It does not call Gemini.
Use `--case pdf-32` for just the PDF case or `--source /path/to/other/checkout/src` to
compare a previous revision. Run older versions on a development machine with sufficient
RAM. The unbounded binary case can exceed 1 GiB.

## Appendix

### Data Stored in SQLite

The local database keeps enough state to support idempotency, auditing, and updates. Main record groups:

- `posts`: tracked post state, Telegram message IDs, and terminal article-summary failures
- `post_snapshots`: score and comment snapshots over time
- `article_summaries`: stored article summaries by content hash
- `article_fetches`: fetched raw content, prepared Gemini input, and fetch errors
- `comment_summaries`: stored comments summaries by comment-tree hash
- `gemini_calls`: per-call token usage, outcome, failure reason, and sanitized diagnostic metadata

### Operational Scope

The service treats the Hacker News front page as the first page of `news.ycombinator.com` and supports normal links, `Ask HN`, and `Show HN` posts. For posts without a meaningful external URL, it may summarize the Hacker News post text instead.
