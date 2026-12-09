"""tuxbot: Slack front end (Bolt for Python, Socket Mode) for the kernel AI agent."""

import asyncio
import logging
import os
import re
from collections import defaultdict
from pathlib import Path

import aiohttp
from dotenv import load_dotenv
from slack_bolt.adapter.socket_mode.async_handler import AsyncSocketModeHandler
from slack_bolt.async_app import AsyncApp

from agent import run_agent

load_dotenv()
logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))
log = logging.getLogger("tuxbot")

ADMINS = {u.strip() for u in os.environ.get("TUXBOT_ADMINS", "").split(",") if u.strip()}
WORKDIR = Path(os.environ.get("TUXBOT_WORKDIR", Path(__file__).parent / "work")).resolve()
MAX_FILE_BYTES = 20 * 1024 * 1024
CHUNK = 11000  # markdown blocks allow 12k chars per message

app = AsyncApp(token=os.environ["SLACK_BOT_TOKEN"])
runs = asyncio.Semaphore(int(os.environ.get("TUXBOT_MAX_CONCURRENCY", "2")))
# (channel, thread_ts) -> Claude session id, so follow-ups in a thread keep context.
sessions: dict[tuple[str, str], str] = {}
thread_locks: defaultdict[tuple[str, str], asyncio.Lock] = defaultdict(asyncio.Lock)
tasks: set[asyncio.Task] = set()  # keep references so running tasks aren't garbage collected


def spawn(coro) -> None:
    task = asyncio.create_task(coro)
    tasks.add(task)
    task.add_done_callback(tasks.discard)


def chunks(text: str) -> list[str]:
    out = []
    while len(text) > CHUNK:
        cut = text.rfind("\n", 0, CHUNK)
        cut = cut if cut > 0 else CHUNK
        out.append(text[:cut])
        text = text[cut:].lstrip("\n")
    return out + [text]


async def download_files(files: list[dict], dest: Path, token: str) -> list[Path]:
    """Save Slack attachments (logs, dmesg, configs) where the agent can read them."""
    saved = []
    dest.mkdir(parents=True, exist_ok=True)
    async with aiohttp.ClientSession(headers={"Authorization": f"Bearer {token}"}) as http:
        for f in files:
            url = f.get("url_private_download")
            if not url or f.get("size", 0) > MAX_FILE_BYTES:
                continue
            path = dest / Path(f.get("name") or f["id"]).name
            async with http.get(url) as resp:
                resp.raise_for_status()
                path.write_bytes(await resp.read())
            saved.append(path)
    return saved


async def handle(event: dict, client) -> None:
    channel, user = event["channel"], event["user"]
    thread_ts = event.get("thread_ts") or event["ts"]
    key = (channel, thread_ts)
    text = re.sub(r"<@[A-Z0-9]+>", "", event.get("text", "")).strip()
    is_admin = user in ADMINS

    await client.reactions_add(channel=channel, timestamp=event["ts"], name="eyes")
    placeholder = await client.chat_postMessage(channel=channel, thread_ts=thread_ts, text="Working on it…")

    ok = True
    try:
        thread_dir = WORKDIR / "slack" / f"{channel}-{thread_ts}"
        files = await download_files(event.get("files", []), thread_dir, client.token)
        prompt = f"Requester: <@{user}> ({'admin' if is_admin else 'non-admin, read-only tools'})\n"
        if files:
            prompt += "Attached files:\n" + "".join(f"- {p}\n" for p in files)
        prompt += f"\n{text or 'Please analyse the attached files.'}"

        async with thread_locks[key], runs:
            reply, sessions[key] = await run_agent(
                prompt, is_admin=is_admin, workdir=WORKDIR, session_id=sessions.get(key)
            )
    except Exception as e:
        log.exception("agent run failed")
        reply, ok = f"Sorry, something went wrong: `{e}`", False

    parts = chunks(reply)
    await client.chat_update(
        channel=channel, ts=placeholder["ts"], text=parts[0][:3000],
        blocks=[{"type": "markdown", "text": parts[0]}],
    )
    for part in parts[1:]:
        await client.chat_postMessage(
            channel=channel, thread_ts=thread_ts, text=part[:3000],
            blocks=[{"type": "markdown", "text": part}],
        )
    await client.reactions_remove(channel=channel, timestamp=event["ts"], name="eyes")
    await client.reactions_add(channel=channel, timestamp=event["ts"], name="white_check_mark" if ok else "x")


@app.event("app_mention")
async def on_mention(event, client):
    # Run in the background so Bolt acks the event right away; agent runs can take minutes.
    spawn(handle(event, client))


@app.event("message")
async def on_dm(event, client):
    if event.get("channel_type") != "im" or event.get("bot_id"):
        return
    if event.get("subtype") not in (None, "file_share"):
        return
    spawn(handle(event, client))


async def main():
    WORKDIR.mkdir(parents=True, exist_ok=True)
    log.info("tuxbot starting; workdir=%s admins=%s", WORKDIR, sorted(ADMINS) or "none")
    await AsyncSocketModeHandler(app, os.environ["SLACK_APP_TOKEN"]).start_async()


if __name__ == "__main__":
    asyncio.run(main())
