"""Run one tuxAI turn on a developer's devcompute over SSH stdin/stdout.

This program is installed with tuxAI on every permitted developer's devcompute.
The shared Slack dispatcher invokes it through a dedicated SSH key.  It reads one
JSON request from stdin and writes one JSON response to stdout; credentials are
loaded only from this local account's selected agent configuration.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import subprocess
import sys
from pathlib import Path

from agent import run_agent

MAX_FILE_BYTES = 20 * 1024 * 1024
PROFILE_NAME = re.compile(r"^[A-Za-z0-9_-]+$")
# Only these variables are imported from ~/.bashrc: LLM credentials/config and proxies.
BASHRC_PREFIXES = ("ANTHROPIC_", "CLAUDE_", "QGENIE_")
BASHRC_NAMES = {"http_proxy", "https_proxy", "no_proxy", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY"}
ENV_MARKER = b"\0__TUXAI_ENV__\0"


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


def bashrc_env() -> dict[str, str]:
    """Variables the user exports in ~/.bashrc, e.g. a QGenie token.

    SSH forced commands don't read ~/.bashrc, and most .bashrc files return early when not
    interactive, so run an interactive bash and read its environment after a marker that
    separates it from anything .bashrc prints.
    """
    if not (Path.home() / ".bashrc").is_file():
        return {}
    try:
        result = subprocess.run(
            ["bash", "-ic", "printf '\\0__TUXAI_ENV__\\0'; env -0"],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {}
    _, found, env_part = result.stdout.partition(ENV_MARKER)
    if not found:
        return {}
    env = {}
    for entry in env_part.split(b"\0"):
        name, eq, value = entry.decode(errors="replace").partition("=")
        # Only what .bashrc set or changed, not what bash inherited from this process.
        if eq and (name.startswith(BASHRC_PREFIXES) or name in BASHRC_NAMES) and os.environ.get(name) != value:
            env[name] = value
    return env


def load_profiles() -> dict[str, dict]:
    """Load provider settings locally; this file never crosses the shared dispatcher."""
    path_value = os.environ.get("TUXAI_PROFILES_FILE")
    if not path_value:
        return {"claude": {"provider": "claude"}}
    try:
        profiles = json.loads(Path(path_value).read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"Cannot load local tuxAI profiles: {exc}") from exc
    if not isinstance(profiles, dict):
        raise ValueError("Local tuxAI profiles must be a JSON object")
    return profiles


def profile_for(request: dict) -> dict:
    name = request.get("profile_name")
    if not isinstance(name, str) or not PROFILE_NAME.fullmatch(name):
        raise ValueError("Invalid tuxAI profile name")
    profile = load_profiles().get(name)
    if not isinstance(profile, dict) or not isinstance(profile.get("provider"), str):
        raise ValueError(f"Profile {name!r} is not configured on this devcompute")
    return profile


async def run_process(command: list[str], request: dict, workdir: Path) -> tuple[str, str | None]:
    process = await asyncio.create_subprocess_exec(
        *command,
        cwd=workdir,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
    )
    stdout, _ = await process.communicate(json.dumps(request).encode())
    if process.returncode:
        raise RuntimeError(f"Profile runner exited with status {process.returncode}")
    try:
        response = json.loads(stdout)
        reply = response["reply"]
        session_id = response.get("session_id")
    except (json.JSONDecodeError, KeyError, TypeError) as exc:
        raise RuntimeError("Profile runner returned an invalid response") from exc
    if not isinstance(reply, str) or (session_id is not None and not isinstance(session_id, str)):
        raise RuntimeError("Profile runner returned an invalid response")
    return reply, session_id


async def run_codex(profile: dict, request: dict, workdir: Path) -> tuple[str, str | None]:
    """Use Codex CLI JSONL mode so a Slack thread maps to a Codex exec session."""
    executable = profile.get("executable", "codex")
    sandbox = profile.get("sandbox", "workspace-write")
    if not isinstance(executable, str) or sandbox not in {"read-only", "workspace-write", "danger-full-access"}:
        raise ValueError("Codex profile has an invalid executable or sandbox")
    if profile.get("trust_project", False) not in (True, False):
        raise ValueError("Codex profile trust_project must be a boolean")
    session_id = request.get("session_id")
    args = [executable, "exec", "--json", "--cd", str(workdir)]
    if session_id:
        if not isinstance(session_id, str):
            raise ValueError("Invalid Codex session ID")
        args.extend(["--sandbox", sandbox, "resume", session_id, "-"])
    else:
        model = profile.get("model")
        if model is not None:
            if not isinstance(model, str):
                raise ValueError("Codex profile model must be a string")
            args.extend(["--model", model])
        args.extend(["--sandbox", sandbox])
        if profile.get("trust_project") is True:
            args.append("--trust")
        args.append("-")

    process = await asyncio.create_subprocess_exec(
        *args,
        cwd=workdir,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
    )
    stdout, _ = await process.communicate(request["prompt"].encode())
    if process.returncode:
        raise RuntimeError(f"Codex exited with status {process.returncode}")

    thread_id = session_id
    reply = None
    try:
        events = [json.loads(line) for line in stdout.splitlines() if line.strip()]
    except json.JSONDecodeError as exc:
        raise RuntimeError("Codex returned invalid JSONL") from exc
    for event in events:
        if event.get("type") == "thread.started" and isinstance(event.get("thread_id"), str):
            thread_id = event["thread_id"]
        item = event.get("item")
        if isinstance(item, dict) and item.get("type") == "agent_message" and isinstance(item.get("text"), str):
            reply = item["text"]
    if reply is None or thread_id is None:
        raise RuntimeError("Codex did not return a final response or session ID")
    return reply, thread_id


async def run_profile(profile: dict, request: dict, workdir: Path) -> tuple[str, str | None]:
    provider = profile["provider"]
    if provider == "claude":
        model = profile.get("model")
        max_turns = profile.get("max_turns")
        if model is not None and not isinstance(model, str):
            raise ValueError("Claude profile model must be a string")
        if max_turns is not None and (not isinstance(max_turns, int) or max_turns < 1):
            raise ValueError("Claude profile max_turns must be a positive integer")
        return await run_agent(
            request["prompt"], is_admin=True, workdir=workdir,
            session_id=request.get("session_id"), model=model, max_turns=max_turns,
        )
    if provider == "codex":
        return await run_codex(profile, request, workdir)
    if provider == "command":
        command = profile.get("command")
        if not isinstance(command, list) or not command or not all(isinstance(arg, str) and arg for arg in command):
            raise ValueError("Command profile needs a non-empty command array")
        return await run_process(command, request, workdir)
    raise ValueError(f"Unsupported tuxAI provider: {provider}")


async def main() -> None:
    request = json.loads(sys.stdin.buffer.read())
    workdir = Path(os.environ.get("TUXAI_WORKDIR", Path(__file__).parent / "work")).resolve()
    workdir.mkdir(parents=True, exist_ok=True)
    files = save_files(request.get("files", []), workdir, request["conversation"])
    prompt = request["prompt"]
    if files:
        prompt += "\n\nAttached files on this devcompute:\n" + "".join(f"- {path}\n" for path in files)

    request["prompt"] = prompt
    # Provider commands and credentials are configured locally on this devcompute.
    # Note: Claude Code still lets the env block in ~/.claude/settings.json override these.
    os.environ.update(bashrc_env())
    reply, session_id = await run_profile(profile_for(request), request, workdir)
    sys.stdout.write(json.dumps({"reply": reply, "session_id": session_id}) + "\n")


if __name__ == "__main__":
    asyncio.run(main())
