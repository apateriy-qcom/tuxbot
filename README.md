# tuxAI

`tuxAI` is a shared Slack dispatcher for a small, configured kernel-team allowlist.
It never runs an AI agent or holds an LLM/QGenie key on the shared devcompute.
Instead it sends each allowed developer's requests through SSH to a `remote_runner.py`
process on that developer's own devcompute, where Claude Code, plugins, MCP servers,
tokens, Unix permissions, and working files already belong to that developer.

```
Slack thread / DM ──► shared tuxAI dispatcher ──SSH──► developer devcompute
       C1/1.2                 session binding                Claude session
```

## Security model

- The allowlist is the set of Slack member IDs in the service-account-owned
  `TUXAI_TARGETS_FILE`; everyone else is rejected before files are downloaded or an
  agent is contacted.
- The first permitted requester owns a Slack thread. A different permitted user
  cannot join or take over that session; they start their own thread or DM.
- A channel root mention creates one session. Replies in its Slack thread resume the
  same remote Claude session. A DM is one continuing session per DM channel.
- `sessions.sqlite3` on the shared host persists the Slack-to-Claude session ID across
  dispatcher restarts. It contains no API keys.
- Slack files are downloaded only after authorization and are copied over SSH to the
  owner's devcompute under `TUXAI_WORKDIR/slack/`.
- Do **not** put an API key in Slack, `.env`, or `targets.json`. Configure QGenie or
  the LLM credential interactively in each developer's `~/.claude` on their own host.

The app can reject users and protect sessions, but it cannot prove which person clicked
Slack's **Invite to channel** or installed the app. Restrict app installation and channel
invites in Slack workspace/Enterprise app-management policy to the same kernel-team
administrators. The bot's runtime allowlist is the enforcement point for all use.

## Shared dispatcher setup

Create the Slack app from `manifest.json`, install it into the approved workspace, and
place its `xoxb-` and `xapp-` tokens in a private `.env`. On the shared devcompute:

```bash
unset PYTHONPATH
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env
```

Set `TUXAI_TARGETS_FILE` in `.env` to a non-world-readable JSON file, such as
`/etc/tuxai/targets.json`:

```json
{
  "U0123ALICE": {
    "host": "alice-devcompute.example",
    "user": "alice",
    "identity_file": "/etc/tuxai/ssh/alice",
    "known_hosts_file": "/etc/tuxai/ssh/known_hosts",
    "command": [
      "/usr/bin/env",
      "TUXAI_WORKDIR=/local/mnt/workspace/tuxai",
      "/home/alice/tuxai/.venv/bin/python",
      "/home/alice/tuxai/remote_runner.py"
    ]
  },
  "U0456BOB": {
    "host": "bob-devcompute.example",
    "user": "bob",
    "identity_file": "/etc/tuxai/ssh/bob",
    "known_hosts_file": "/etc/tuxai/ssh/known_hosts",
    "command": [
      "/usr/bin/env",
      "TUXAI_WORKDIR=/local/mnt/workspace/tuxai",
      "/home/bob/tuxai/.venv/bin/python",
      "/home/bob/tuxai/remote_runner.py"
    ]
  }
}
```

Member IDs are exact Slack IDs, not display names. The only sensitive values in this
file are SSH identity-file paths; it has no token or API-key field. Keep the target file,
private keys, and known-hosts file readable only by the dispatcher service account.

Set up a distinct SSH key for each target. On each developer devcompute, restrict the
matching key in `authorized_keys` with `restrict` and a forced command that invokes the
fixed `remote_runner.py`. This makes the dispatcher key unable to open a shell, forward
ports, or run arbitrary commands if the shared host is compromised. Pin each target's
host key in `/etc/tuxai/ssh/known_hosts`; tuxAI refuses unknown or changed host keys.

Start the dispatcher with:

```bash
.venv/bin/python -m unittest discover -s tests
.venv/bin/python app.py
```

Use a service manager on the shared host to restart `app.py` after failure or reboot.
Never run two Socket Mode connections for the same Slack app: Slack delivers an event to
one connection only.

## Developer devcompute setup

Each allowed developer clones the same revision of this repository on their devcompute,
installs `requirements.txt`, configures Claude Code/QGenie normally for their own Unix
account, and makes the `command` from `targets.json` executable. `remote_runner.py` reads
one JSON request from standard input, calls `agent.py`, and writes one response. It is not
a network listener and does not accept Slack credentials.

If their QGenie/LLM token expires, they renew it locally on their devcompute. No Slack
message, shared dispatcher restart, or target-file edit is needed.

## Session behavior

- In a channel: mention `@tuxAI` in a new root message. Continue the work in that Slack
  thread; this stays on the creator's devcompute session.
- In a DM: every subsequent message reuses that DM's session.
- To start fresh: use a new channel root mention or a new DM conversation. There is no
  cross-user handoff of a session.

`TUXAI_MAX_CONCURRENCY` (default `2`) caps concurrent remote turns. `TUXAI_REMOTE_TIMEOUT`
(default `1800` seconds) limits a single remote turn.
