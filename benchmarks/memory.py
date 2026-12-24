"""Measure one workload per process. No network requests or real database writes."""

import argparse
import hashlib
import logging
import random
import resource
import subprocess
import sys
import tempfile
import time
from email.message import Message
from pathlib import Path

MIB = 1024**2
CASES = {
    "html-1": ("text/html", 1),
    "html-8": ("text/html", 8),
    "html-16": ("text/html", 16),
    "pdf-32": ("application/pdf", 32),
    "binary-64": ("application/octet-stream", 64),
    "spaces-8": ("text/plain", 8),
    "comments": ("", 0),
    "repeated": ("text/html", 1),
}


class Response:
    def __init__(self, file, mime: str):
        self.file = file
        self.headers = Message()
        self.headers["Content-Type"] = mime
        self.bytes_read = 0

    def __enter__(self):
        self.file.seek(0)
        return self

    def __exit__(self, *_args):
        pass

    def read(self, size=-1):
        data = self.file.read(size)
        self.bytes_read += len(data)
        return data


def worker(case: str, source: Path) -> None:
    sys.path.insert(0, str(source.resolve()))
    from hacker_news_summary_channel import content_fetcher, hn_client

    logging.disable(logging.CRITICAL)
    mime, size = CASES[case]
    block = (b"<p>Here is a sample sentence with several words and spaces.</p>\n" * 1200)[:65536]
    if mime.startswith("application/"):
        prefix = b"%PDF-1.7\n" if mime == "application/pdf" else b"\x00"
        block = prefix + random.Random(7).randbytes(65536 - len(prefix))
    elif mime == "text/plain":
        block = b"x   " * 16384

    with tempfile.TemporaryFile() as file:
        for _ in range(size * 16):
            file.write(block)
        response = Response(file, mime)
        content_fetcher.urlopen = lambda *args, **kwargs: response
        start = time.monotonic()
        if case == "comments":

            def item(i, timeout):
                if not i:
                    return {"kids": list(range(1, 1001))}
                return {"text": str(i) + " this is a test!" * 256}

            hn_client.fetch_item = item
            text, _ = hn_client.fetch_comments_text(0, 1, 24000)
        else:
            for _ in range(20 if case == "repeated" else 1):
                result = content_fetcher.fetch_article("https://example.org/", 1, 20000)
                text = result.content or ""
        elapsed = time.monotonic() - start
        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        mib = peak / (MIB if sys.platform == "darwin" else 1024)
        digest = hashlib.sha256(text.encode()).hexdigest()[:10] if text else "URL-fallback"
        print(
            f"{case:12} {mib:8.1f} {elapsed:8.3f} {response.bytes_read:10} {len(text):6} {digest}"
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=Path(__file__).resolve().parents[1] / "src")
    parser.add_argument("--case", choices=CASES)
    args = parser.parse_args()
    if args.case:
        worker(args.case, args.source)
    else:
        print("case          RSS_MiB  seconds      bytes  chars digest/result", flush=True)
        for case in CASES:
            subprocess.run(
                [sys.executable, __file__, "--source", str(args.source), "--case", case], check=True
            )
