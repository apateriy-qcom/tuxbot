"""Trusted SSH transport from the shared Slack dispatcher to devcompute runners."""

from __future__ import annotations

import asyncio
import base64
import json
import shlex
from dataclasses import dataclass
from pathlib import Path
from typing import Any

STDERR_TAIL = 2000  # characters of remote stderr kept for the dispatcher log
PROFILE_NAME_CHARS = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-")


class TargetConfigError(ValueError):
    pass


class RemoteRunError(RuntimeError):
    pass


@dataclass(frozen=True)
class Target:
    slack_user_id: str
    host: str
    user: str
    command: tuple[str, ...]
    identity_file: str | None = None
    port: int = 22
    known_hosts_file: str | None = None
    profiles: tuple[str, ...] = ("claude",)
    default_profile: str = "claude"


def load_targets(path: Path) -> dict[str, Target]:
    """Load a root-owned JSON mapping of Slack member IDs to remote runners."""
    try:
        raw: Any = json.loads(path.read_text())
    except OSError as exc:
        raise TargetConfigError(f"Target configuration does not exist: {path}") from exc
    except json.JSONDecodeError as exc:
        raise TargetConfigError(f"Target configuration is not valid JSON: {exc}") from exc
    if not isinstance(raw, dict) or not raw:
        raise TargetConfigError("Target configuration must be a non-empty JSON object")

    targets: dict[str, Target] = {}
    for slack_user_id, value in raw.items():
        if not isinstance(slack_user_id, str) or not isinstance(value, dict):
            raise TargetConfigError("Each target needs a Slack user ID and an object value")
        try:
            host = value["host"]
            user = value["user"]
            command = value["command"]
        except KeyError as exc:
            raise TargetConfigError(f"Target {slack_user_id} is missing {exc.args[0]}") from exc
        if not all(isinstance(item, str) and item for item in (host, user)):
            raise TargetConfigError(f"Target {slack_user_id} has an invalid host or user")
        if not isinstance(command, list) or not command or not all(isinstance(arg, str) and arg for arg in command):
            raise TargetConfigError(f"Target {slack_user_id} needs a non-empty command array")
        port = value.get("port", 22)
        if not isinstance(port, int) or not 1 <= port <= 65535:
            raise TargetConfigError(f"Target {slack_user_id} has an invalid port")
        for optional in ("identity_file", "known_hosts_file"):
            if optional in value and (not isinstance(value[optional], str) or not value[optional]):
                raise TargetConfigError(f"Target {slack_user_id} has an invalid {optional}")
        profiles = value.get("profiles", ["claude"])
        if (
            not isinstance(profiles, list)
            or not profiles
            or not all(isinstance(profile, str) and profile and set(profile) <= PROFILE_NAME_CHARS for profile in profiles)
            or len(set(profiles)) != len(profiles)
        ):
            raise TargetConfigError(f"Target {slack_user_id} has invalid profiles")
        default_profile = value.get("default_profile", profiles[0])
        if not isinstance(default_profile, str) or default_profile not in profiles:
            raise TargetConfigError(f"Target {slack_user_id} has an invalid default_profile")
        targets[slack_user_id] = Target(
            slack_user_id=slack_user_id,
            host=host,
            user=user,
            command=tuple(command),
            identity_file=value.get("identity_file"),
            port=port,
            known_hosts_file=value.get("known_hosts_file"),
            profiles=tuple(profiles),
            default_profile=default_profile,
        )
    return targets


class RemoteRunner:
    def __init__(self, timeout_seconds: int):
        self.timeout_seconds = timeout_seconds

    async def run(
        self,
        target: Target,
        *,
        profile_name: str,
        prompt: str,
        session_id: str | None,
        conversation: dict[str, str],
        files: list[tuple[str, bytes]],
    ) -> tuple[str, str | None]:
        request = {
            "prompt": prompt,
            "profile_name": profile_name,
            "session_id": session_id,
            "conversation": conversation,
            "files": [
                {"name": name, "content": base64.b64encode(content).decode("ascii")}
                for name, content in files
            ],
        }
        args = [
            "ssh", "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
            "-o", "StrictHostKeyChecking=yes", "-o", "ConnectTimeout=15",
            "-p", str(target.port),
        ]
        if target.identity_file:
            args.extend(["-i", target.identity_file])
        if target.known_hosts_file:
            args.extend(["-o", f"UserKnownHostsFile={target.known_hosts_file}"])
        args.extend([f"{target.user}@{target.host}", shlex.join(target.command)])
        process = await asyncio.create_subprocess_exec(
            *args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(
                process.communicate(json.dumps(request).encode()), timeout=self.timeout_seconds
            )
        except TimeoutError:
            process.kill()
            await process.wait()
            raise RemoteRunError("The devcompute agent timed out")
        if process.returncode:
            # Logged by the dispatcher only; Slack users get a generic message.
            detail = stderr.decode(errors="replace").strip()[-STDERR_TAIL:]
            raise RemoteRunError(f"The devcompute runner exited with status {process.returncode}: {detail}")
        try:
            response = json.loads(stdout)
            reply = response["reply"]
            remote_session_id = response.get("session_id")
        except (json.JSONDecodeError, KeyError, TypeError) as exc:
            raise RemoteRunError("The devcompute runner returned an invalid response") from exc
        if not isinstance(reply, str) or (
            remote_session_id is not None and not isinstance(remote_session_id, str)
        ):
            raise RemoteRunError("The devcompute runner returned an invalid response")
        return reply, remote_session_id
