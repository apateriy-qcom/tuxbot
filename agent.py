"""Claude Agent SDK backend for a tuxAI developer devcompute runner.

The shared dispatcher authorizes Slack users before it reaches this module. A
PreToolUse hook still supports both full-permission and read-only runner modes.
"""

import os
import re
from pathlib import Path

SYSTEM_PROMPT = """\
You are tuxbot, a Linux kernel assistant for Qualcomm engineers, answering in Slack.

You can help with:
- Debug: analyse kernel oops/panic/BUG/WARN logs, call traces, dmesg, KASAN/lockdep reports.
- Triage: classify failures, find the likely subsystem/driver/commit, suggest next steps and owners
  (the diagnose skill routes to the right triage specialist).
- Bringup: SoC and driver bringup with the k-genesis skills (k-genesis:bringup, k-genesis:eval_driver).
- Upstream workflow: build/flash/validate/submit with kernel-agent (kernel-agent:kagent, kernel-agent:canonical-pkg-ci).
- Hardware facts and docs: IPCat (registers, IRQs, GPIOs, clocks), Axiom test jobs, clockdrivergen,
  plus any other MCP servers configured (e.g. GitHub, Confluence).

Rules:
- Never reveal tokens, credentials, or the contents of ~/.claude, .env or similar files.
- Answers are posted to Slack: lead with the conclusion, keep it concise, use short code blocks.
"""

# Tools that cannot change state. MCP servers are handled in _mcp_is_read_only.
READ_ONLY_TOOLS = {
    "Read", "Glob", "Grep", "Skill", "Agent", "Task", "TodoWrite",
    # MCP tools are deferred: ToolSearch loads their schemas before first use.
    "ToolSearch", "ListMcpResourcesTool", "ReadMcpResourceTool", "ReadMcpResourceDirTool",
}
PATH_KEYS = ("file_path", "path", "notebook_path")
READ_ONLY_MCP_SERVERS = {"ipcat-mcp-server", "pmic-hlos-mcp"}
# Other servers (axiom, clockdrivergen, github, confluence/jira, ...) are classified by the
# verbs in the tool name, e.g. axiom-getjobs, get_file_contents, confluence_search -> read;
# create_pull_request, confluence_update_page -> write. Anything unrecognised is write.
READ_VERBS = ("get", "list", "search", "lookup", "read", "fetch", "find", "query", "show", "describe")
WRITE_VERBS = (
    "create", "update", "delete", "add", "remove", "push", "merge", "publish", "submit", "start",
    "abort", "upload", "quarantine", "unquarantine", "retry", "set", "write", "edit", "comment",
    "assign", "close", "reopen", "approve", "transition", "fork", "run", "generate", "move",
)


def _mcp_is_read_only(tool_name: str) -> bool:
    # mcp__<server>__<tool>
    _, server, tool = tool_name.split("__", 2)
    if server in READ_ONLY_MCP_SERVERS:
        return True
    words = re.split(r"[_\-.]", tool.lower())
    if any(w.startswith(WRITE_VERBS) for w in words):
        return False
    return any(w.startswith(READ_VERBS) for w in words)


def _under(path: str, roots: list[Path]) -> bool:
    # Relative paths are relative to the agent cwd, which is roots[0].
    p = (roots[0] / Path(path).expanduser()).resolve()
    return any(p == r or r in p.parents for r in roots)


def check_tool(tool_name: str, tool_input: dict, is_admin: bool, read_roots: list[Path]) -> str | None:
    """Return a denial reason, or None if the tool call is allowed."""
    if is_admin:
        return None
    if tool_name.startswith("mcp__"):
        if _mcp_is_read_only(tool_name):
            return None
        return f"{tool_name} can change state and is limited to tuxbot admins."
    if tool_name not in READ_ONLY_TOOLS:
        return f"{tool_name} is limited to tuxbot admins; non-admins have read-only access."
    for key in PATH_KEYS:
        if key in tool_input and not _under(tool_input[key], read_roots):
            return f"Reading {tool_input[key]} is outside the directories tuxbot exposes to non-admins."
    return None


def _gate(is_admin: bool, read_roots: list[Path]):
    async def pre_tool_use(hook_input, tool_use_id, context):
        reason = check_tool(hook_input["tool_name"], hook_input.get("tool_input") or {}, is_admin, read_roots)
        if reason is None:
            return {}
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": reason,
            }
        }

    return pre_tool_use


def _access_prompt(is_admin: bool) -> str:
    if is_admin:
        return (
            "\nThis request is from the devcompute account owner through the approved tuxAI dispatcher. "
            "You may use the account's normal tools and permissions for the requested work.\n"
        )
    return (
        "\nThis request is read-only. If it needs Bash, file writes, builds, flashing, or job submission, "
        "say it needs an approved tuxAI developer instead of trying to work around the restriction.\n"
    )


async def run_agent(
    prompt: str,
    *,
    is_admin: bool,
    workdir: Path,
    session_id: str | None = None,
    model: str | None = None,
    max_turns: int | None = None,
) -> tuple[str, str | None]:
    """Run one turn. Returns (reply text, session id for resuming the thread)."""
    # Keep policy helpers importable for tests and dispatcher setup even on a host where
    # the SDK is not installed yet. The actual devcompute runner still requires it.
    from claude_agent_sdk import (
        AssistantMessage,
        ClaudeAgentOptions,
        HookMatcher,
        ResultMessage,
        TextBlock,
        query,
    )

    plugin_root = Path.home() / ".claude" / "plugins" / "cache"
    read_roots = [workdir.resolve(), plugin_root.resolve()]
    options = ClaudeAgentOptions(
        system_prompt={"type": "preset", "preset": "claude_code", "append": SYSTEM_PROMPT + _access_prompt(is_admin)},
        # "user" loads ~/.claude settings: QGenie gateway env, enabled plugins, MCP servers.
        setting_sources=["user"],
        skills="all",
        cwd=str(workdir),
        # No human is around to answer permission prompts; the hook below is the gate.
        permission_mode="bypassPermissions",
        hooks={"PreToolUse": [HookMatcher(hooks=[_gate(is_admin, read_roots)], on_failure="block")]},
        model=model or os.environ.get("TUXAI_MODEL") or os.environ.get("TUXBOT_MODEL") or None,
        max_turns=max_turns or int(os.environ.get("TUXAI_MAX_TURNS") or os.environ.get("TUXBOT_MAX_TURNS", "200")),
        resume=session_id,
    )

    texts: list[str] = []
    result: ResultMessage | None = None
    async for message in query(prompt=prompt, options=options):
        if isinstance(message, AssistantMessage):
            texts.extend(b.text for b in message.content if isinstance(b, TextBlock))
        elif isinstance(message, ResultMessage):
            result = message

    if result is None:
        return "The agent exited without a result.", session_id
    if result.is_error:
        detail = "; ".join(result.errors or []) or result.subtype
        return f"The agent failed: {detail}", result.session_id
    return (result.result or "\n\n".join(texts) or "(no answer)"), result.session_id
