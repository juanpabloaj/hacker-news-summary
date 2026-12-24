"""Size limits for external responses, independent of prompt character budgets."""

from typing import BinaryIO

API_RESPONSE_BYTES = 2 * 1024 * 1024
ERROR_DETAIL_BYTES = 64 * 1024


class ResponseTooLarge(ValueError):
    pass


def read_bounded(response: BinaryIO, limit: int = API_RESPONSE_BYTES) -> bytes:
    """HTTPResponse.read(n) also bounds chunked transfers and unknown lengths."""
    data = response.read(limit + 1)
    if len(data) > limit:
        raise ResponseTooLarge(f"Response exceeds {limit} bytes")
    return data
