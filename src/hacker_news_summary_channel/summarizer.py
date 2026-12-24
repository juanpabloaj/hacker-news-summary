from __future__ import annotations

import json
import logging
import socket
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .http_limits import ERROR_DETAIL_BYTES, ResponseTooLarge, read_bounded
from .models import GeminiResponse, GeminiUsage

LOGGER = logging.getLogger(__name__)


class GeminiError(RuntimeError):
    """Base Gemini client error."""


class GeminiDailyQuotaExceededError(GeminiError):
    """Raised when the model daily request quota is exhausted."""


class GeminiTransientError(GeminiError):
    """Raised when the request failed due to a transient Gemini outage or timeout."""


class GeminiNoTextResponseError(GeminiError):
    """Raised when Gemini returned a successful response without text output."""

    def __init__(
        self,
        reason: str,
        *,
        response_id: str | None,
        usage: GeminiUsage,
        diagnostic_metadata: str,
        terminal: bool,
    ) -> None:
        super().__init__(f"Gemini response did not include text output (reason={reason}).")
        self.reason = reason
        self.response_id = response_id
        self.usage = usage
        self.diagnostic_metadata = diagnostic_metadata
        self.terminal = terminal


_TERMINAL_NO_TEXT_REASONS = {
    "SAFETY",
    "RECITATION",
    "LANGUAGE",
    "BLOCKLIST",
    "PROHIBITED_CONTENT",
    "SPII",
}


class GeminiClient:
    def __init__(
        self,
        api_key: str,
        model: str,
        timeout_seconds: int,
        max_retries: int,
        retry_delay_seconds: int,
    ) -> None:
        self.api_key = api_key
        self.model = model
        self.timeout_seconds = timeout_seconds
        self.max_retries = max_retries
        self.retry_delay_seconds = retry_delay_seconds

    def summarize_article(
        self, title: str, source_url: str | None, content: str, max_chars: int
    ) -> GeminiResponse:
        prompt = (
            "Write a concise English summary of the linked content. "
            "Focus on the main claims, findings, and relevant context. "
            "Keep it factual and compact. "
            "Return plain text only. Do not use Markdown, bullet lists, or numbered lists. "
            "Prefer 2 or 3 short paragraphs. "
            f"Maximum length: {max_chars} characters.\n\n"
            f"Title: {title}\n"
            f"Source URL: {source_url or 'N/A'}\n"
            f"Content:\n{content}"
        )
        response = self._generate_text(prompt)
        response.text = _truncate_text(response.text, max_chars)
        return response

    def summarize_article_from_url(
        self, title: str, source_url: str, max_chars: int
    ) -> GeminiResponse:
        prompt = (
            "Write a concise English summary of the linked content. "
            "Focus on the main claims, findings, and relevant context. "
            "Keep it factual and compact. "
            "Return plain text only. Do not use Markdown, bullet lists, or numbered lists. "
            "Prefer 2 or 3 short paragraphs. "
            f"Maximum length: {max_chars} characters.\n\n"
            f"Title: {title}\n"
            f"URL: {source_url}\n"
            "Use the provided URL as context."
        )
        response = self._generate_text(prompt, use_url_context=True)
        response.text = _truncate_text(response.text, max_chars)
        return response

    def summarize_comments(self, title: str, comments_text: str, max_chars: int) -> GeminiResponse:
        prompt = (
            "Write a concise English summary of a Hacker News discussion. "
            "Highlight the main themes, disagreements, corrections, and expert insights. "
            "Keep it factual and compact. "
            "Return plain text only. Do not use Markdown, bullet lists, or numbered lists. "
            "Prefer 2 or 3 short paragraphs. "
            f"Maximum length: {max_chars} characters.\n\n"
            f"Post title: {title}\n"
            f"Comments:\n{comments_text}"
        )
        response = self._generate_text(prompt)
        response.text = _truncate_text(response.text, max_chars)
        return response

    def _generate_text(self, prompt: str, use_url_context: bool = False) -> GeminiResponse:
        url = (
            "https://generativelanguage.googleapis.com/v1beta/models/"
            f"{self.model}:generateContent?key={self.api_key}"
        )
        payload = {
            "contents": [
                {
                    "parts": [
                        {
                            "text": prompt,
                        }
                    ]
                }
            ]
        }
        if use_url_context:
            payload["tools"] = [{"url_context": {}}]
        request = Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        for attempt in range(1, self.max_retries + 2):
            try:
                with urlopen(request, timeout=self.timeout_seconds) as response:
                    body = json.loads(read_bounded(response).decode("utf-8"))
                usage = _extract_usage(body.get("usageMetadata") or {})
                response_id = body.get("responseId")
                return GeminiResponse(
                    text=_extract_response_text(
                        body,
                        response_id=response_id,
                        usage=usage,
                    ),
                    usage=usage,
                    response_id=response_id,
                )
            except ResponseTooLarge as error:
                raise GeminiError("Gemini response exceeds size limit") from error
            except HTTPError as error:
                with error:
                    detail = error.read(ERROR_DETAIL_BYTES).decode("utf-8", errors="replace")
                LOGGER.warning("Gemini request failed with HTTP %s", error.code)
                classified = _classify_http_error(error.code, detail)
                if attempt > self.max_retries or not _should_retry_http_error(
                    error.code, classified
                ):
                    raise classified from error
            except URLError as error:
                LOGGER.warning("Gemini request failed with URL error: %s", error.reason)
                if attempt > self.max_retries or not _should_retry_url_error(error):
                    raise GeminiTransientError(f"Gemini request failed: {error.reason}") from error
            except (TimeoutError, socket.timeout) as error:
                LOGGER.warning("Gemini request timed out: %s", error)
                if attempt > self.max_retries:
                    raise GeminiTransientError("Gemini request timed out") from error

            delay_seconds = self.retry_delay_seconds * attempt
            LOGGER.info(
                "Retrying Gemini request in %ss (attempt %s/%s).",
                delay_seconds,
                attempt + 1,
                self.max_retries + 1,
            )
            time.sleep(delay_seconds)
        raise RuntimeError("Unreachable retry state in Gemini client.")


def _extract_response_text(
    body: dict,
    *,
    response_id: str | None = None,
    usage: GeminiUsage | None = None,
) -> str:
    candidates = body.get("candidates") or []
    for candidate in candidates:
        content = candidate.get("content") or {}
        parts = content.get("parts") or []
        texts = [part.get("text", "") for part in parts if part.get("text")]
        if texts:
            return "\n".join(texts).strip()
    reason = _extract_no_text_reason(body)
    raise GeminiNoTextResponseError(
        reason,
        response_id=response_id or body.get("responseId"),
        usage=usage or _extract_usage(body.get("usageMetadata") or {}),
        diagnostic_metadata=_extract_diagnostic_metadata(body),
        terminal=reason in _TERMINAL_NO_TEXT_REASONS,
    )


def _extract_no_text_reason(body: dict) -> str:
    prompt_feedback = body.get("promptFeedback") or {}
    if prompt_feedback.get("blockReason"):
        return str(prompt_feedback["blockReason"])
    for candidate in body.get("candidates") or []:
        if candidate.get("finishReason"):
            return str(candidate["finishReason"])
    if not body.get("candidates"):
        return "NO_CANDIDATES"
    return "NO_TEXT"


def _extract_diagnostic_metadata(body: dict) -> str:
    prompt_feedback = body.get("promptFeedback") or {}
    metadata = {
        "prompt_feedback": _filter_feedback(prompt_feedback),
        "candidates": [
            {
                "index": candidate.get("index"),
                "finish_reason": candidate.get("finishReason"),
                "finish_message": _sanitize_diagnostic_text(candidate.get("finishMessage")),
                "safety_ratings": _filter_safety_ratings(candidate.get("safetyRatings") or []),
            }
            for candidate in body.get("candidates") or []
        ],
    }
    return json.dumps(metadata, separators=(",", ":"), sort_keys=True)


def _filter_feedback(feedback: dict) -> dict:
    return {
        "block_reason": feedback.get("blockReason"),
        "block_reason_message": _sanitize_diagnostic_text(feedback.get("blockReasonMessage")),
        "safety_ratings": _filter_safety_ratings(feedback.get("safetyRatings") or []),
    }


def _filter_safety_ratings(ratings: list) -> list[dict]:
    return [
        {
            "category": rating.get("category"),
            "probability": rating.get("probability"),
            "blocked": rating.get("blocked"),
        }
        for rating in ratings
        if isinstance(rating, dict)
    ]


def _sanitize_diagnostic_text(value: object, max_chars: int = 500) -> str | None:
    if not isinstance(value, str):
        return None
    return " ".join(value.split())[:max_chars]


def _truncate_text(text: str, max_chars: int) -> str:
    trimmed = text.strip()
    if len(trimmed) <= max_chars:
        return trimmed
    if max_chars <= 1:
        return "…"
    return f"{trimmed[: max_chars - 1].rstrip()}…"


def _extract_usage(usage_metadata: dict) -> GeminiUsage:
    return GeminiUsage(
        prompt_token_count=int(usage_metadata.get("promptTokenCount", 0) or 0),
        candidates_token_count=int(usage_metadata.get("candidatesTokenCount", 0) or 0),
        cached_content_token_count=int(usage_metadata.get("cachedContentTokenCount", 0) or 0),
        thoughts_token_count=int(usage_metadata.get("thoughtsTokenCount", 0) or 0),
        total_token_count=int(usage_metadata.get("totalTokenCount", 0) or 0),
    )


def _classify_http_error(status_code: int, detail: str) -> GeminiError:
    parsed_detail = _safe_json_loads(detail)
    if status_code == 429 and _is_daily_quota_exceeded(parsed_detail):
        return GeminiDailyQuotaExceededError(
            f"Gemini daily quota exhausted for the configured model: HTTP {status_code}"
        )
    if status_code in {408, 429, 500, 502, 503, 504}:
        return GeminiTransientError(f"Gemini request failed with HTTP {status_code}")
    return GeminiError(f"Gemini request failed with HTTP {status_code}")


def _should_retry_http_error(status_code: int, error: GeminiError) -> bool:
    if isinstance(error, GeminiDailyQuotaExceededError):
        return False
    return status_code in {408, 429, 500, 502, 503, 504}


def _is_daily_quota_exceeded(parsed_detail: dict | None) -> bool:
    if not parsed_detail:
        return False
    error = parsed_detail.get("error") or {}
    details = error.get("details") or []
    for item in details:
        violations = item.get("violations") or []
        for violation in violations:
            quota_id = violation.get("quotaId", "")
            if "PerDay" in quota_id:
                return True
    return False


def _safe_json_loads(detail: str) -> dict | None:
    try:
        loaded = json.loads(detail)
    except json.JSONDecodeError:
        return None
    return loaded if isinstance(loaded, dict) else None


def _should_retry_url_error(error: URLError) -> bool:
    reason = error.reason
    return isinstance(reason, (TimeoutError, socket.timeout))
