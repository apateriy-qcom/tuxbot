import asyncio
import os
import tempfile
import unittest
from collections import defaultdict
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
        self.left = []

    async def chat_postMessage(self, **kwargs):
        self.posts.append(kwargs)
        return {"ts": f"reply-{len(self.posts)}"}

    async def chat_update(self, **kwargs):
        self.updates.append(kwargs)

    async def reactions_add(self, **kwargs):
        self.reactions.append(("add", kwargs))

    async def reactions_remove(self, **kwargs):
        self.reactions.append(("remove", kwargs))

    async def conversations_leave(self, **kwargs):
        self.left.append(kwargs["channel"])


class FakeRunner:
    def __init__(self):
        self.session_ids = []
        self.profiles = []
        self.target_ids = []

    async def run(self, target, *, session_id, profile_name, **_kwargs):
        self.session_ids.append(session_id)
        self.profiles.append(profile_name)
        self.target_ids.append(target.slack_user_id)
        return "remote answer", "claude-session-1"


class BlockingRunner:
    """Holds every run open until released, to observe which runs start concurrently."""

    def __init__(self):
        self.started = []
        self.release = None

    async def run(self, target, **_kwargs):
        self.started.append(target.slack_user_id)
        await self.release.wait()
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
        tuxai_app.user_runs = defaultdict(lambda: asyncio.Semaphore(tuxai_app.MAX_CONCURRENCY))

    def tearDown(self):
        self.temp.cleanup()
        tuxai_app.targets = {}
        tuxai_app.session_store = None
        tuxai_app.runner = None

    @staticmethod
    def event(user, *, channel="C1", ts="1.0", thread_ts=None, text="<@BOT> analyse this panic"):
        result = {"channel": channel, "user": user, "ts": ts, "text": text}
        if thread_ts:
            result["thread_ts"] = thread_ts
        return result

    def test_unlisted_user_is_rejected_before_runner(self):
        asyncio.run(tuxai_app.handle(self.event("UZ"), self.client))
        self.assertEqual(self.runner.session_ids, [])
        self.assertEqual(
            self.client.posts[0]["text"],
            "tuxAI must be added to this channel by a permitted user before it can be used.",
        )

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

    def test_any_channel_participant_uses_the_owner_session_and_devcompute(self):
        asyncio.run(tuxai_app.handle(self.event("UX"), self.client))
        asyncio.run(tuxai_app.handle(self.event("UZ", ts="1.1", thread_ts="1.0"), self.client))
        self.assertEqual(self.runner.session_ids, [None, "claude-session-1"])
        self.assertEqual(self.runner.target_ids, ["UX", "UX"])
        self.assertTrue(self.client.updates[-1]["text"].startswith(
            "*tuxAI* · Requested by: <@UZ> · Owner: <@UX> · Session: `C1/1.0` · Profile: `claude`\n\n"
        ))

    def test_channel_participant_can_start_the_owner_session(self):
        tuxai_app.session_store.set_channel_owner("C1", "UX")
        asyncio.run(tuxai_app.handle(self.event("UZ"), self.client))
        self.assertEqual(self.runner.target_ids, ["UX"])
        self.assertEqual(tuxai_app.session_store.get("C1", "1.0").owner, "UX")

    def test_guest_cannot_reset_or_change_the_owner_profile(self):
        asyncio.run(tuxai_app.handle(self.event("UX"), self.client))
        asyncio.run(tuxai_app.handle(
            self.event("UZ", ts="1.1", thread_ts="1.0", text="<@BOT> --new --profile codex help"), self.client
        ))
        self.assertEqual(self.runner.session_ids, [None])
        self.assertIn("Only the tuxAI session owner", self.client.posts[-1]["text"])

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
            "*tuxAI* · Requested by: <@UX> · Owner: <@UX> · Session: `C1/1.0` · Profile: `claude`\n\n"
        ))

    def test_concurrency_limit_is_per_user(self):
        runner = BlockingRunner()
        tuxai_app.runner = runner
        tuxai_app.user_runs = defaultdict(lambda: asyncio.Semaphore(1))

        async def scenario():
            runner.release = asyncio.Event()
            runs = [
                asyncio.create_task(tuxai_app.handle(self.event(user, channel=channel, ts=ts), self.client))
                for user, channel, ts in (("UX", "C1", "1.0"), ("UX", "C1", "2.0"), ("UY", "C2", "3.0"))
            ]
            for _ in range(20):
                await asyncio.sleep(0)
            started = sorted(runner.started)
            runner.release.set()
            await asyncio.gather(*runs)
            return started

        # UX's second thread waits for UX's first; UY is not blocked by UX.
        self.assertEqual(asyncio.run(scenario()), ["UX", "UY"])
        self.assertEqual(sorted(runner.started), ["UX", "UX", "UY"])

    def test_bot_leaves_channel_when_added_by_unlisted_user(self):
        event = {"type": "member_joined_channel", "user": "UBOT", "channel": "C9", "inviter": "UZ"}
        asyncio.run(tuxai_app.check_inviter(event, self.client, "UBOT"))
        self.assertEqual(self.client.left, ["C9"])
        self.assertIn("not permitted", self.client.posts[0]["text"])

    def test_bot_leaves_channel_when_inviter_is_unknown(self):
        event = {"type": "member_joined_channel", "user": "UBOT", "channel": "C9"}
        asyncio.run(tuxai_app.check_inviter(event, self.client, "UBOT"))
        self.assertEqual(self.client.left, ["C9"])

    def test_bot_stays_when_added_by_permitted_user(self):
        event = {"type": "member_joined_channel", "user": "UBOT", "channel": "C9", "inviter": "UX"}
        asyncio.run(tuxai_app.check_inviter(event, self.client, "UBOT"))
        self.assertEqual(self.client.left, [])
        self.assertEqual(self.client.posts, [])
        self.assertEqual(tuxai_app.session_store.get_channel_owner("C9"), "UX")

    def test_other_members_joining_are_ignored(self):
        event = {"type": "member_joined_channel", "user": "UZ", "channel": "C9", "inviter": "UZ"}
        asyncio.run(tuxai_app.check_inviter(event, self.client, "UBOT"))
        self.assertEqual(self.client.left, [])


if __name__ == "__main__":
    unittest.main()
