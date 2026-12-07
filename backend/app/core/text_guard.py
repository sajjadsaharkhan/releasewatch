"""Server-side guard for user-written comment bodies (TASK-1178, 2026-12-08).

A pasted shell script (`#!/bin/bash`) once froze every browser that opened the
issue: the frontend Markdown parser looped forever. The parser is fixed
(frontend/src/lib/markdown.js); this guard is the server half — it refuses
what no reader should receive, not text the parser once mishandled. Scripts,
`#hashtags` and every Markdown shape still save.

Refused:
- bodies over ``COMMENT_MAX_CHARS`` (none had a limit before);
- NUL and other C0 control characters, except tab, line feed and carriage return;
- the bidi *override* characters LRO/RLO (U+202D, U+202E), which make text
  display differently from what it says (Trojan Source, CVE-2021-42574).

Persian text relies on ZWNJ (U+200C) and the RLM/LRM marks (U+200F, U+200E);
those, and the embedding/isolate controls editors insert around RTL runs, stay
allowed.
"""

import re

from fastapi import HTTPException, status

COMMENT_MAX_CHARS = 50_000

_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f‭‮]")


def check_comment_body(body: str | None) -> None:
    """Raise 422 when ``body`` must not be stored as a comment."""
    if not body:
        return
    if len(body) > COMMENT_MAX_CHARS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=(
                f"The comment has {len(body):,} characters; the limit is "
                f"{COMMENT_MAX_CHARS:,}. Attach long output as a file."
            ),
        )
    bad = _CONTROL.search(body)
    if bad:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=(
                f"The comment contains a hidden control character "
                f"(U+{ord(bad.group()):04X}). Remove it and try again."
            ),
        )
