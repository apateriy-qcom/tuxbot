import asyncio
import os
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("SLACK_BOT_TOKEN", "xoxb-test-token")

import app as tuxai_app
from remote import Target
from session_store import SessionStore


class FakeClient:
    token = "xoxb-test-token"

    def __init__(self):
        self.posts = []
        self.updates = []
        self.reactions = []

    async def chat_postMessage(self, **kwargs):
        self.posts.append(kwargs)
        return {"ts": f"reply-{len(self.posts)}"}

    async def chat_update(self, **kwargs):
        self.updates.append(kwargs)

    async def reactions_add(self, **kwargs):
        self.reactions.append(("add", kwargs))

    async def reactions_remove(self, **kwargs):
        self.reactions.append(("remove", kwargs))


class FakeRunner:
    def __init__(self):
        self.session_ids = []
        self.profiles = []

    async def run(self, _target, *, session_id, profile_name, **_kwargs):
        self.session_ids.append(session_id)
        self.profiles.append(profile_name)
        return "remote answer", "claude-session-1"


class RoutingTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.client = FakeClient()
        self.runner = FakeRunner()
        target = Target("UX", "devcompute", "alice", ("runner",), profiles=("claude", "codex"))
        tuxai_app.targets = {
            "UX": target,
            "UY": Target("UY", "devcompute", "bob", ("runner",), profiles=("claude", "codex")),
        }
        tuxai_app.session_store = SessionStore(Path(self.temp.name) / "sessions.sqlite3")
        tuxai_app.runner = self.runner

    def tearDown(self):
        self.temp.cleanup()
        tuxai_app.targets = {}
        tuxai_app.session_store = None
        tuxai_app.runner = None

    @staticmethod
    def event(user, *, ts="1.0", thread_ts=None, text="<@BOT> analyse this panic"):
        result = {"channel": "C1", "user": user, "ts": ts, "text": text}
        if thread_ts:
            result["thread_ts"] = thread_ts
        return result

    def test_unlisted_user_is_rejected_before_runner(self):
        asyncio.run(tuxai_app.handle(self.event("UZ"), self.client))
        self.assertEqual(self.runner.session_ids, [])
        self.assertEqual(self.client.posts[0]["text"], "You are not permitted to use tuxAI.")

    def test_initial_greeting_identifies_tuxai_owner_and_session(self):
        asyncio.run(tuxai_app.handle(self.event("UX", text="<@BOT> hello"), self.client))
        self.assertEqual(self.runner.session_ids, [])
        message = self.client.posts[0]["text"]
        self.assertIn("*tuxAI*", message)
        self.assertIn("<@UX>", message)
        self.assertIn("`C1/1.0`", message)
        self.assertIn("`claude`", message)
        session = tuxai_app.session_store.get("C1", "1.0")
        self.assertEqual(session.owner, "UX")

    def test_thread_owner_reuses_their_remote_session(self):
        asyncio.run(tuxai_app.handle(self.event("UX"), self.client))
        asyncio.run(tuxai_app.handle(self.event("UX", ts="1.1", thread_ts="1.0"), self.client))
        self.assertEqual(self.runner.session_ids, [None, "claude-session-1"])

    def test_other_permitted_user_cannot_take_over_thread(self):
        asyncio.run(tuxai_app.handle(self.event("UX"), self.client))
        asyncio.run(tuxai_app.handle(self.event("UY", ts="1.1", thread_ts="1.0"), self.client))
        self.assertEqual(self.runner.session_ids, [None])
        self.assertIn("belongs to a different user", self.client.posts[-1]["text"])

    def test_owner_can_select_an_allowlisted_profile_on_first_turn(self):
        asyncio.run(tuxai_app.handle(self.event("UX", text="<@BOT> --profile codex analyse this panic"), self.client))
        self.assertEqual(self.runner.profiles, ["codex"])
        self.assertEqual(tuxai_app.session_store.get("C1", "1.0").profile, "codex")

    def test_owner_can_reset_and_switch_profile(self):
        asyncio.run(tuxai_app.handle(self.event("UX"), self.client))
        asyncio.run(tuxai_app.handle(
            self.event("UX", ts="1.1", thread_ts="1.0", text="<@BOT> --new --profile codex help"), self.client
        ))
        self.assertEqual(self.runner.profiles, ["claude", "codex"])
        self.assertEqual(self.runner.session_ids, [None, None])

    def test_agent_reply_identifies_owner_session_and_profile(self):
        asyncio.run(tuxai_app.handle(self.event("UX"), self.client))
        self.assertTrue(self.client.updates[0]["text"].startswith(
            "*tuxAI* · User: <@UX> · Session: `C1/1.0` · Profile: `claude`\n\n"
        ))


if __name__ == "__main__":
    unittest.main()
