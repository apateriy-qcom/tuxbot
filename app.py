"""tuxAI: Slack dispatcher for per-developer kernel AI sessions."""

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

from remote import RemoteRunError, RemoteRunner, Target, TargetConfigError, load_targets
from session_store import SessionStore

load_dotenv()
logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))
log = logging.getLogger("tuxai")

WORKDIR = Path(
    os.environ.get("TUXAI_WORKDIR") or os.environ.get("TUXBOT_WORKDIR") or Path(__file__).parent / "work"
).resolve()
MAX_FILE_BYTES = 20 * 1024 * 1024
CHUNK = 11000  # markdown blocks allow 12k chars per message
WELCOME_REQUESTS = {"", "hi", "hello", "help", "start"}

app = AsyncApp(token=os.environ["SLACK_BOT_TOKEN"])
MAX_CONCURRENCY = int(os.environ.get("TUXAI_MAX_CONCURRENCY") or os.environ.get("TUXBOT_MAX_CONCURRENCY", "2"))
# Per user: each owner runs on their own devcompute, so one user's long builds must not block others.
user_runs: defaultdict[str, asyncio.Semaphore] = defaultdict(lambda: asyncio.Semaphore(MAX_CONCURRENCY))
thread_locks: defaultdict[tuple[str, str], asyncio.Lock] = defaultdict(asyncio.Lock)
tasks: set[asyncio.Task] = set()  # keep references so running tasks aren't garbage collected
targets: dict[str, Target] = {}
session_store: SessionStore | None = None
runner: RemoteRunner | None = None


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


def session_options(text: str) -> tuple[str | None, bool, str]:
    """Extract optional leading --profile NAME and --new controls from a request."""
    profile = None
    new_session = False
    while text:
        if text == "--new" or text.startswith("--new "):
            new_session = True
            text = text[5:].lstrip()
            continue
        match = re.match(r"^--profile\s+([A-Za-z0-9_-]+)(?:\s+|$)", text)
        if not match:
            break
        profile = match.group(1)
        text = text[match.end():].lstrip()
    return profile, new_session, text


async def download_files(files: list[dict], token: str) -> list[tuple[str, bytes]]:
    """Download bounded attachments only after authorization has succeeded."""
    saved: list[tuple[str, bytes]] = []
    async with aiohttp.ClientSession(headers={"Authorization": f"Bearer {token}"}) as http:
        for f in files:
            url = f.get("url_private_download")
            if not url or f.get("size", 0) > MAX_FILE_BYTES:
                continue
            async with http.get(url) as resp:
                resp.raise_for_status()
                content = await resp.read()
            if len(content) > MAX_FILE_BYTES:
                continue
            saved.append((Path(f.get("name") or f["id"]).name, content))
    return saved


def reply_thread(event: dict) -> str | None:
    if event.get("channel_type") == "im":
        return event.get("thread_ts")
    return event.get("thread_ts") or event["ts"]


def session_reference(session) -> str:
    """A stable, user-visible Slack identifier for this tuxAI conversation."""
    return f"{session.channel}/{session.thread_ts}"


def response_prefix(session) -> str:
    """Identify tuxAI, the session owner, and binding on every agent response."""
    return (
        f"*tuxAI* · User: <@{session.owner}> · "
        f"Session: `{session_reference(session)}` · Profile: `{session.profile}`\n\n"
    )


def welcome_message(session) -> str:
    """Provide a local welcome without spending an agent turn or token."""
    return f"""Hi <@{session.owner}>! I'm *tuxAI* — happy to help with Linux kernel work on this devcompute.

*Your tuxAI session:* `{session_reference(session)}`
*Profile:* `{session.profile}`

A few things I can do:

- *Debug:* paste a panic/oops/WARN/KASAN log and I'll triage it
- *Triage:* classify a failure, point to the likely subsystem, commit, or owner
- *Bringup:* SoC or driver bringup with k-genesis
- *Upstream flow:* build, flash, validate, or submit a patch with kernel-agent
- *HW lookups:* registers, IRQs, GPIOs, and clocks via IPCat or clockdrivergen

What do you need?"""


async def reject(event: dict, client, message: str) -> None:
    kwargs = {"channel": event["channel"], "text": message}
    if thread := reply_thread(event):
        kwargs["thread_ts"] = thread
    await client.chat_postMessage(**kwargs)


async def handle(event: dict, client) -> None:
    channel, user = event["channel"], event["user"]
    is_dm = event.get("channel_type") == "im"
    # A DM is one continuing chat; each channel mention is the root of one thread session.
    thread_ts = event.get("thread_ts") or ("dm" if is_dm else event["ts"])
    key = (channel, thread_ts)
    text = re.sub(r"<@[A-Z0-9]+>", "", event.get("text", "")).strip()
    requested_profile, new_session, text = session_options(text)
    if user not in targets:
        await reject(event, client, "You are not permitted to use tuxAI.")
        return
    assert session_store is not None and runner is not None
    target = targets[user]
    async with thread_locks[key]:
        # Serializing lifecycle changes with turns prevents --new from overwriting an active session.
        session = session_store.get(channel, thread_ts)
        if session and session.owner != user:
            await reject(event, client, "This tuxAI session belongs to a different user. Start a new thread or DM.")
            return
        if new_session and session:
            session_store.delete(channel, thread_ts)
            session = None
        if session and requested_profile and requested_profile != session.profile:
            await reject(event, client, "This session already has a profile. Use `--new --profile <name>` to start over.")
            return
        profile_name = requested_profile or (session.profile if session else target.default_profile)
        if profile_name not in target.profiles:
            await reject(event, client, f"Profile `{profile_name}` is not configured for your tuxAI session.")
            return
        is_new_session = session is None
        session = session or session_store.get_or_create(channel, thread_ts, user, profile_name)
        # A bare mention or greeting starts an owned session and shows the local help text.
        # It intentionally does not create a billable provider session until the first request.
        if is_new_session and not new_session and text.casefold().strip() in WELCOME_REQUESTS:
            await reject(event, client, welcome_message(session))
            return

        await client.reactions_add(channel=channel, timestamp=event["ts"], name="eyes")
        placeholder_args = {"channel": channel, "text": "Working on it…"}
        if thread := reply_thread(event):
            placeholder_args["thread_ts"] = thread
        placeholder = await client.chat_postMessage(**placeholder_args)

        ok = True
        try:
            files = await download_files(event.get("files", []), client.token)
            prompt = f"Requester: <@{user}> (permitted user; runs on this user's devcompute)\n"
            prompt += f"\n{text or 'Please analyse the attached files.'}"

            async with user_runs[user]:
                current_session = session_store.get(channel, thread_ts)
                assert current_session is not None
                reply, agent_session_id = await runner.run(
                    target, profile_name=current_session.profile, prompt=prompt, session_id=current_session.agent_session_id,
                    conversation={"channel": channel, "thread_ts": thread_ts}, files=files,
                )
                session_store.set_agent_session_id(channel, thread_ts, agent_session_id)
        except RemoteRunError as e:
            log.warning("devcompute run failed for user=%s channel=%s: %s", user, channel, e)
            reply, ok = "The devcompute agent is unavailable. Please try again or contact the tuxAI administrator.", False
        except Exception:
            log.exception("agent run failed")
            reply, ok = "Sorry, the tuxAI request failed. Please try again or contact the administrator.", False

        reply = response_prefix(session) + reply
        parts = chunks(reply)
        await client.chat_update(
            channel=channel, ts=placeholder["ts"], text=parts[0][:3000],
            blocks=[{"type": "markdown", "text": parts[0]}],
        )
        for part in parts[1:]:
            args = {"channel": channel, "text": part[:3000], "blocks": [{"type": "markdown", "text": part}]}
            if thread := reply_thread(event):
                args["thread_ts"] = thread
            await client.chat_postMessage(**args)
        await client.reactions_remove(channel=channel, timestamp=event["ts"], name="eyes")
        await client.reactions_add(channel=channel, timestamp=event["ts"], name="white_check_mark" if ok else "x")


@app.event("app_mention")
async def on_mention(event, client):
    # Run in the background so Bolt acks the event right away; agent runs can take minutes.
    if event.get("bot_id"):
        return
    spawn(handle(event, client))


@app.event("message")
async def on_dm(event, client):
    if event.get("channel_type") != "im" or event.get("bot_id"):
        return
    if event.get("subtype") not in (None, "file_share"):
        return
    spawn(handle(event, client))


@app.event("member_joined_channel")
async def on_member_joined(event, client, context):
    await check_inviter(event, client, context.bot_user_id)


async def check_inviter(event: dict, client, bot_user_id: str) -> None:
    """Leave any channel tuxAI was added to by someone outside the allowlist."""
    if event.get("user") != bot_user_id:
        return
    inviter = event.get("inviter")
    if inviter in targets:
        return
    # Fail closed: an add without a recorded inviter can't be attributed to a permitted user.
    log.warning("leaving channel=%s: added by non-permitted inviter=%s", event["channel"], inviter)
    who = f"<@{inviter}>" if inviter else "an unknown user"
    await client.chat_postMessage(
        channel=event["channel"], text=f"tuxAI was added by {who}, who is not permitted to add it. Leaving.",
    )
    await client.conversations_leave(channel=event["channel"])


async def main():
    global targets, session_store, runner
    WORKDIR.mkdir(parents=True, exist_ok=True)
    config_value = os.environ.get("TUXAI_TARGETS_FILE")
    if not config_value:
        raise RuntimeError("TUXAI_TARGETS_FILE must point to the allowlisted devcompute target map")
    config_path = Path(config_value)
    try:
        targets = load_targets(config_path)
    except TargetConfigError as e:
        raise RuntimeError(f"Cannot start tuxAI: {e}") from e
    session_store = SessionStore(WORKDIR / "sessions.sqlite3")
    runner = RemoteRunner(int(os.environ.get("TUXAI_REMOTE_TIMEOUT", "1800")))
    log.info("tuxAI starting; workdir=%s permitted_users=%s", WORKDIR, sorted(targets))
    await AsyncSocketModeHandler(app, os.environ["SLACK_APP_TOKEN"]).start_async()


if __name__ == "__main__":
    asyncio.run(main())
