import asyncio
import json
import tempfile
import unittest
from pathlib import Path

import remote
from remote import RemoteRunError, RemoteRunner, Target, TargetConfigError, load_targets
from session_store import SessionStore


class SessionStoreTest(unittest.TestCase):
    def test_first_owner_and_agent_session_persist(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "sessions.sqlite3"
            store = SessionStore(path)
            first = store.get_or_create("C1", "1.000", "UX", "claude")
            second = store.get_or_create("C1", "1.000", "UY", "codex")
            self.assertEqual(first.owner, "UX")
            self.assertEqual(second.owner, "UX")
            self.assertEqual(second.profile, "claude")
            store.set_agent_session_id("C1", "1.000", "sdk-session")
            self.assertEqual(SessionStore(path).get("C1", "1.000").agent_session_id, "sdk-session")


class TargetConfigTest(unittest.TestCase):
    def test_loads_allowlisted_remote_runner(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "targets.json"
            path.write_text(json.dumps({
                "U123": {
                    "host": "devcompute-1", "user": "alice",
                    "command": ["/home/alice/tuxAI/.venv/bin/python", "/home/alice/tuxAI/remote_runner.py"],
                    "identity_file": "/etc/tuxai/alice.key",
                    "profiles": ["claude", "codex"],
                    "default_profile": "codex",
                }
            }))
            target = load_targets(path)["U123"]
            self.assertEqual(target.host, "devcompute-1")
            self.assertEqual(target.command[-1], "/home/alice/tuxAI/remote_runner.py")
            self.assertEqual(target.default_profile, "codex")

    def test_rejects_missing_remote_command(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "targets.json"
            path.write_text(json.dumps({"U123": {"host": "d", "user": "alice"}}))
            with self.assertRaises(TargetConfigError):
                load_targets(path)


class RemoteRunnerTest(unittest.TestCase):
    def test_failure_includes_remote_stderr(self):
        real_exec = remote.asyncio.create_subprocess_exec

        async def fake_ssh(*_args, **kwargs):
            return await real_exec("sh", "-c", "echo 'claude: QGenie token expired' >&2; exit 3", **kwargs)

        remote.asyncio.create_subprocess_exec = fake_ssh
        try:
            with self.assertRaisesRegex(RemoteRunError, "status 3: claude: QGenie token expired"):
                asyncio.run(RemoteRunner(30).run(
                    Target("UX", "devcompute", "alice", ("runner",)), profile_name="claude", prompt="hi",
                    session_id=None, conversation={"channel": "C1", "thread_ts": "1.0"}, files=[],
                ))
        finally:
            remote.asyncio.create_subprocess_exec = real_exec


if __name__ == "__main__":
    unittest.main()
