"""TASK-1178: the server refuses comment bodies no reader should receive.

A pasted `#!/bin/bash` froze the frontend's Markdown parser; that was a client
bug and scripts must still save. The server half refuses oversized bodies, C0
control characters and bidi overrides — on post and on edit.
"""

import pytest

from app.core.text_guard import COMMENT_MAX_CHARS

SCRIPT = (
    "run-conf.sh\n#!/bin/bash\nset -euo pipefail\n\n"
    'INVENTORY="inv-production.ini"\n#tag\n####\r\n\tindented'
)


@pytest.fixture
async def bug(factories):
    project = await factories.project()
    release = await factories.release(project_id=project.id)
    return await factories.issue(project_id=project.id, release_id=release.id)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        SCRIPT,
        # Persian with ZWNJ, RLM/LRM and an RTL isolate stays allowed
        "می‌خواهم ‏تست‎ ⁧متن⁩",
        "x" * COMMENT_MAX_CHARS,
    ],
    ids=["shell-script", "persian-marks", "at-limit"],
)
async def test_ordinary_text_saves(factories, bug, body):
    resp = await factories.admin_client.post(f"/issues/{bug.id}/timeline", json={"body": body})
    assert resp.status_code in (200, 201), resp.text
    assert resp.json()["body"] == body


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        "x" * (COMMENT_MAX_CHARS + 1),
        "nul\x00byte",
        "bell\x07",
        "escape \x1b[31mred",
        "access = ‮user‬",  # RLO — Trojan Source
        "‭forced ltr",  # LRO
    ],
    ids=["too-long", "nul", "bell", "ansi-escape", "rlo", "lro"],
)
async def test_bad_text_is_refused_on_post_and_edit(factories, bug, body):
    c = factories.admin_client
    resp = await c.post(f"/issues/{bug.id}/timeline", json={"body": body})
    assert resp.status_code == 422, resp.text

    ok = await c.post(f"/issues/{bug.id}/timeline", json={"body": "fine"})
    event_id = ok.json()["id"]
    resp = await c.patch(f"/issues/{bug.id}/timeline/{event_id}", json={"body": body})
    assert resp.status_code == 422, resp.text

    items = (await c.get(f"/issues/{bug.id}/timeline")).json()["items"]
    assert next(i for i in items if i["id"] == event_id)["body"] == "fine"
