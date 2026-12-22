"""Run one tuxAI turn on a developer's devcompute over SSH stdin/stdout.

This program is installed with tuxAI on every permitted developer's devcompute.
The shared Slack dispatcher invokes it through a dedicated SSH key.  It reads one
JSON request from stdin and writes one JSON response to stdout; credentials are
loaded only from this local account's Claude configuration.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import sys
from pathlib import Path

from agent import run_agent

MAX_FILE_BYTES = 20 * 1024 * 1024


def _safe_part(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", value)


def save_files(files: list[dict], workdir: Path, conversation: dict) -> list[Path]:
    channel = _safe_part(str(conversation["channel"]))
    thread = _safe_part(str(conversation["thread_ts"]))
    dest = workdir / "slack" / f"{channel}-{thread}"
    dest.mkdir(parents=True, exist_ok=True)
    saved: list[Path] = []
    for file in files:
        name = _safe_part(str(file.get("name") or "attachment"))
        payload = base64.b64decode(file["content"], validate=True)
        if len(payload) > MAX_FILE_BYTES:
            raise ValueError(f"Attachment {name} exceeds the {MAX_FILE_BYTES} byte limit")
        path = dest / name
        path.write_bytes(payload)
        saved.append(path)
    return saved


async def main() -> None:
    request = json.loads(sys.stdin.buffer.read())
    workdir = Path(os.environ.get("TUXAI_WORKDIR", Path(__file__).parent / "work")).resolve()
    workdir.mkdir(parents=True, exist_ok=True)
    files = save_files(request.get("files", []), workdir, request["conversation"])
    prompt = request["prompt"]
    if files:
        prompt += "\n\nAttached files on this devcompute:\n" + "".join(f"- {path}\n" for path in files)

    # The dispatcher only invokes this program for this account's allowlisted Slack ID.
    # The agent therefore has that account's normal devcompute permissions.
    reply, session_id = await run_agent(
        prompt,
        is_admin=True,
        workdir=workdir,
        session_id=request.get("session_id"),
    )
    sys.stdout.write(json.dumps({"reply": reply, "session_id": session_id}) + "\n")


if __name__ == "__main__":
    asyncio.run(main())
