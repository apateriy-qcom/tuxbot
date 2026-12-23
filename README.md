# tuxAI

`tuxAI` is a shared Slack dispatcher for a small, configured kernel-team allowlist.
It never runs an AI agent or holds an LLM/QGenie key on the shared devcompute.
Instead it sends each allowed developer's requests through SSH to a `remote_runner.py`
process on that developer's own devcompute. Each developer selects from locally configured
agent profiles—Claude, Codex, or a custom runner—using their own credentials, tools, Unix
permissions, and working files.

```
Slack thread / DM ──► shared tuxAI dispatcher ──SSH──► developer devcompute
       C1/1.2                 session binding                selected agent session
```

## Security model

- The allowlist is the set of Slack member IDs in the service-account-owned
  `TUXAI_TARGETS_FILE`; everyone else is rejected before files are downloaded or an
  agent is contacted.
- An allowlisted user must add tuxAI to a shared channel. That person becomes the channel owner:
  their devcompute, profile, and provider credentials back every tuxAI session in that channel.
  Any channel participant may then contribute to an established thread, including people outside
  the allowlist; they cannot reset the owner's session or change its profile.
- A channel root mention creates one owner-backed session with a selected profile. Replies in its
  Slack thread resume that same remote agent session. A DM is one continuing session per DM channel.
- `sessions.sqlite3` on the shared host persists the Slack-to-agent session ID and profile across
  dispatcher restarts. It contains no API keys.
- Slack files are downloaded only after authorization and are copied over SSH to the
  owner's devcompute under `TUXAI_WORKDIR/slack/`.
- Do **not** put an API key in Slack, `.env`, or `targets.json`. Configure QGenie or
  the LLM credential interactively in each developer's `~/.claude` on their own host.

When tuxAI is added to a channel by someone outside the allowlist, or Slack reports no
inviter, it posts a notice and leaves. Slack cannot stop anyone from removing the bot, and
the app cannot control who installs it, so restrict app installation in Slack
workspace/Enterprise app-management policy to the same kernel-team administrators. The
bot's runtime allowlist is the enforcement point for all use.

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
      "TUXAI_PROFILES_FILE=/home/alice/.config/tuxai/profiles.json",
      "/home/alice/tuxai/.venv/bin/python",
      "/home/alice/tuxai/remote_runner.py"
    ],
    "profiles": ["claude", "codex", "local-agent"],
    "default_profile": "claude"
  },
  "U0456BOB": {
    "host": "bob-devcompute.example",
    "user": "bob",
    "identity_file": "/etc/tuxai/ssh/bob",
    "known_hosts_file": "/etc/tuxai/ssh/known_hosts",
    "command": [
      "/usr/bin/env",
      "TUXAI_WORKDIR=/local/mnt/workspace/tuxai",
      "TUXAI_PROFILES_FILE=/home/bob/.config/tuxai/profiles.json",
      "/home/bob/tuxai/.venv/bin/python",
      "/home/bob/tuxai/remote_runner.py"
    ],
    "profiles": ["codex", "claude"],
    "default_profile": "codex"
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
installs `requirements.txt`, and makes the `command` from `targets.json` executable.
`scripts/install_runner.sh "<dispatcher public key>"` does this. It creates `.venv` and a
default profiles file, adds the restricted `authorized_keys` entry, and prints the
`targets.json` entry for the admin.
`remote_runner.py` reads one JSON request from standard input, invokes the selected local
profile, and writes one response. It is not a network listener and does not accept Slack
credentials.

Profiles live only on the developer's devcompute. Set `TUXAI_PROFILES_FILE` in the fixed
remote command or SSH forced command to a private JSON file, for example:

```json
{
  "claude": {
    "provider": "claude",
    "model": "opus",
    "max_turns": 200
  },
  "codex": {
    "provider": "codex",
    "model": "gpt-6.2-sol",
    "sandbox": "workspace-write",
    "trust_project": true
  },
  "local-agent": {
    "provider": "command",
    "command": ["/home/alice/bin/team-agent-runner"]
  }
}
```

`claude` uses the locally installed Claude Agent SDK and its local authentication.
`codex` uses the locally authenticated Codex CLI and persists/resumes its `codex exec`
thread. The `command` provider is an integration point for another locally installed agent:
it receives the tuxAI JSON request on standard input and must emit
`{"reply":"...","session_id":"..."}` on standard output. API keys remain in the provider's
own local authentication/configuration, never in Slack or the shared dispatcher.

Because SSH forced commands don't read shell startup files, `remote_runner.py` imports the
`ANTHROPIC_*`, `CLAUDE_*`, `QGENIE_*` and proxy variables that the developer's `~/.bashrc` sets
(other variables are ignored; tcsh `.cshrc` is not read). Claude Code still lets the `env` block in
`~/.claude/settings.json` override them, so keep a stale token out of that file.

If their QGenie/LLM token expires, they renew it locally on their devcompute. No Slack
message, shared dispatcher restart, or target-file edit is needed.

## Session behavior

- In a channel: an allowlisted person adds tuxAI and becomes its owner. Any participant can then
  mention `@tuxAI <request>` in a channel thread; it runs on the owner's devcompute and selected
  agent session. Only the owner may use `--new` or select/change a profile.
- A bare mention, `hi`, `hello`, `help`, or `start` opens an owned tuxAI session and returns
  a local welcome showing the Slack user, selected profile, and stable `channel/thread`
  session reference. It does not consume an agent turn; the first substantive request starts
  the selected backend agent session. Every agent response repeats that tuxAI identity header.
- In a DM: every subsequent message reuses that DM's session and profile.
- To reset a session or change agent profile, the owner sends
  `@tuxAI --new --profile claude <request>` in the same thread/DM. A reset begins a new
  backend session; no cross-user handoff is possible.

`TUXAI_MAX_CONCURRENCY` (default `2`) caps concurrent remote turns per user. `TUXAI_REMOTE_TIMEOUT`
(default `1800` seconds) limits a single remote turn.
