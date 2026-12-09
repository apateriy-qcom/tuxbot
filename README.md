# tuxbot

Slack agent (Bolt for Python, Socket Mode) for the Qualcomm Grid sandbox. Tag `@tuxbot` in a
channel or DM it; each Slack thread is one Claude Agent SDK session, sent through the QGenie
gateway, with your installed Claude Code plugins and MCP servers:

| Ask about | Backed by |
|---|---|
| Kernel debug (oops/panic/KASAN logs, call traces) | Claude + attached log files |
| Triage | `diagnose` skill |
| SoC/driver bringup | `k-genesis:bringup`, `k-genesis:eval_driver` |
| Build / flash / validate / submit | `kernel-agent:kagent`, `kernel-agent:canonical-pkg-ci` |
| HW facts, test jobs, docs | IPCat, Axiom, clockdrivergen, pmic-hlos, plus any MCP you add |

## Access control

A PreToolUse hook (`agent.py: check_tool`) checks every tool call, including calls made by subagents:

- **Everyone:** Read/Glob/Grep inside `TUXBOT_WORKDIR` and the plugin cache, skills, subagents,
  IPCat/pmic MCP, and MCP tools whose names read as queries (`get_*`, `list_*`, `search_*`, ...).
- **`TUXBOT_ADMINS` only:** Bash, Write/Edit, WebFetch, device/adh tools, and any MCP tool that
  creates, updates, submits, or has an unrecognised name.

## Prerequisites (every host)

- Claude Code is installed and working with QGenie for the account that runs the bot
  (`~/.claude/settings.json` has `ANTHROPIC_BASE_URL` and `ANTHROPIC_AUTH_TOKEN`).
- The plugins you want tuxbot to use (k-genesis, kernel-agent, ...) are installed and enabled
  for that account, and the MCP servers are added at user scope (`claude mcp list`).
- Python 3.10+.

The bot runs everything as the account that starts it, using that account's QGenie token,
plugins, MCP credentials, and Unix permissions (for admin actions).

## Setup

**One Slack app = one running bot.** Slack sends each event to only one Socket Mode
connection, so never run the same app tokens on two machines: mentions would land on a
random host. Pick one of the two setups below.

### Option A: personal bot (each developer runs their own)

Use this for personal workflows like bringup in your own kernel tree or builds on your own
devices.

1. **Create your own Slack app.** In https://api.slack.com/apps (signed in to the sandbox), go to **Create New App**,
   choose **From a manifest**, pick the sandbox workspace, and paste `manifest.json`. Change
   `display_information.name` and `bot_user.display_name` to something unique such as `tuxbot-<name>`.
   On a single-workspace install, drop `"org_deploy_enabled": true`.
2. **Get the tokens:**
   - App-level token: **Basic Information** → **App-Level Tokens** → **Generate**, with scope
     `connections:write` (`xapp-…`).
   - Bot token: **Install App** → install to the sandbox → **Bot User OAuth Token** (`xoxb-…`).
3. **Install the bot on your host:**
   ```bash
   git clone git@github.com:apateriy-qcom/tuxbot.git && cd tuxbot
   unset PYTHONPATH                     # Qualcomm hosts: /pkg/qct/lint/pymod shadows venv packages
   python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
   cp .env.example .env                 # fill in both tokens; TUXBOT_ADMINS = your member ID
   .venv/bin/python -m unittest tests/test_policy.py
   .venv/bin/python app.py
   ```
   To find your member ID: Slack → your profile → **⋮** → **Copy member ID**.
4. **Use it:** in a channel run `/invite @tuxbot-<name>` and tag it, or DM it.

### Option B: shared team bot (one tuxbot for everyone)

Use this for team-wide Q&A, debug and triage, and IPCat/Axiom lookups.

1. **Choose one host** that is always on. Ideally use a service/functional account, not a
   personal login, because every request uses that account's QGenie token and MCP credentials.
2. **Set up that account:** install Claude Code, log it in to QGenie, install and enable the plugins,
   and add the MCP servers at user scope (see below).
3. **Configure the existing `tuxbot` app:** in its App Settings → **App Manifest**, merge in
   the scopes, events and Socket Mode settings from `manifest.json`, then **Reinstall**. Take
   the `xoxb-` and `xapp-` tokens as in Option A, step 2. Only this host gets these tokens.
4. **Install** as in Option A, step 3, but list every admin in `.env`:
   ```
   TUXBOT_ADMINS=U0AAAAAAA,U0BBBBBBB,U0CCCCCCC
   TUXBOT_WORKDIR=/local/mnt/workspace/tuxbot
   ```
   Admins get Bash and write access **as the host account**, so keep the list short.
5. **Keep it running across logouts and reboots**, for example with a user systemd service:
   ```ini
   # ~/.config/systemd/user/tuxbot.service
   [Unit]
   Description=tuxbot Slack agent
   After=network-online.target

   [Service]
   WorkingDirectory=%h/tuxbot
   Environment=PYTHONPATH=
   ExecStart=%h/tuxbot/.venv/bin/python app.py
   Restart=on-failure

   [Install]
   WantedBy=default.target
   ```
   ```bash
   systemctl --user daemon-reload && systemctl --user enable --now tuxbot
   loginctl enable-linger $USER        # keep user services running after logout
   journalctl --user -u tuxbot -f      # logs
   ```
   If systemd user services aren't available, use `tmux`/`screen` and run `app.py` manually.

### Either option

- Start it from a normal shell, not from inside a Claude Code session.
- Restart `app.py` after changing code, `.env`, plugins, or MCP servers. It doesn't hot-reload.

## Adding MCP servers (GitHub, Confluence, ...)

tuxbot picks up any **user-scope** MCP server; restart `app.py` after adding one. Keep tokens
out of shell history, for example by `read -s` into a variable first:

```bash
# GitHub Enterprise (github.qualcomm.com), with the official server in Docker
read -s GH_PAT
claude mcp add --scope user github \
  -e GITHUB_PERSONAL_ACCESS_TOKEN=$GH_PAT -e GITHUB_HOST=https://github.qualcomm.com \
  -- docker run -i --rm -e GITHUB_PERSONAL_ACCESS_TOKEN -e GITHUB_HOST ghcr.io/github/github-mcp-server

# Confluence (and Jira) Server/Data Center, with mcp-atlassian through uvx
read -s CONF_PAT
claude mcp add --scope user confluence \
  -e CONFLUENCE_URL=https://<your-confluence-host> -e CONFLUENCE_PERSONAL_TOKEN=$CONF_PAT \
  -- uvx mcp-atlassian
```

Check with `claude mcp list`. If a server needs OAuth, authenticate it once in an interactive
`claude` session (`/mcp`). If a read-only server's tool names don't follow get/list/search naming,
add it to `READ_ONLY_MCP_SERVERS` in `agent.py`.

## Notes

- Sessions are kept in memory: restarting the bot drops thread context.
- Attachments are saved to `TUXBOT_WORKDIR/slack/<channel>-<thread>/` (20 MB cap per file).
- `TUXBOT_MAX_CONCURRENCY` (default 2) limits parallel agent runs. Bringup runs can take a long time.
