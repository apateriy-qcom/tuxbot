import unittest
from pathlib import Path

from agent import check_tool

ROOTS = [Path("/work/tuxbot"), Path("/home/u/.claude/plugins/cache")]


def allowed(tool, inp=None, admin=False):
    return check_tool(tool, inp or {}, admin, ROOTS) is None


class PolicyTest(unittest.TestCase):
    def test_admin_gets_everything(self):
        self.assertTrue(allowed("Bash", {"command": "rm -rf /"}, admin=True))
        self.assertTrue(allowed("mcp__axiom__axiom-submitjob", admin=True))

    def test_non_admin_write_tools_denied(self):
        for tool in ("Bash", "Write", "Edit", "NotebookEdit", "WebFetch", "mcp__adh__flash_partition"):
            self.assertFalse(allowed(tool), tool)

    def test_non_admin_reads_inside_roots(self):
        self.assertTrue(allowed("Read", {"file_path": "/work/tuxbot/slack/C1-1.2/dmesg.txt"}))
        self.assertTrue(allowed("Read", {"file_path": "slack/C1-1.2/dmesg.txt"}))
        self.assertTrue(allowed("Grep", {"pattern": "x"}))
        self.assertTrue(allowed("Glob", {"pattern": "*.md", "path": "/home/u/.claude/plugins/cache/k-genesis"}))

    def test_non_admin_reads_outside_roots_denied(self):
        self.assertFalse(allowed("Read", {"file_path": "/home/u/.claude/settings.json"}))
        self.assertFalse(allowed("Read", {"file_path": "/work/tuxbot/../../etc/passwd"}))
        self.assertFalse(allowed("Read", {"file_path": "/work/tuxbot-other/x"}))
        self.assertFalse(allowed("Grep", {"pattern": "TOKEN", "path": "/home/u"}))

    def test_non_admin_can_load_mcp_tools(self):
        self.assertTrue(allowed("ToolSearch", {"query": "select:mcp__ipcat-mcp-server__chipio_get_qups"}))

    def test_non_admin_mcp(self):
        self.assertTrue(allowed("mcp__ipcat-mcp-server__swi_search_swi"))
        self.assertTrue(allowed("mcp__axiom__axiom-getjobresults"))
        self.assertTrue(allowed("mcp__axiom__axiom_doc-search"))
        self.assertTrue(allowed("mcp__clockdrivergen__list_targets"))
        self.assertFalse(allowed("mcp__axiom__axiom-submitjob"))
        self.assertFalse(allowed("mcp__axiom__axiom-quarantineresource"))
        self.assertFalse(allowed("mcp__clockdrivergen__start_clockdrivergen"))
        self.assertFalse(allowed("mcp__clockdrivergen__generate_linux_config"))
        self.assertFalse(allowed("mcp__axiom__axiom-createevent"))

    def test_non_admin_github_confluence(self):
        for tool in ("mcp__github__get_file_contents", "mcp__github__search_code",
                     "mcp__github__list_pull_requests", "mcp__confluence__confluence_search",
                     "mcp__confluence__confluence_get_page", "mcp__atlassian__jira_get_issue"):
            self.assertTrue(allowed(tool), tool)
        for tool in ("mcp__github__create_pull_request", "mcp__github__merge_pull_request",
                     "mcp__github__push_files", "mcp__confluence__confluence_update_page",
                     "mcp__confluence__confluence_add_comment", "mcp__atlassian__jira_create_issue",
                     "mcp__github__get_and_delete_branch", "mcp__unknown__frobnicate"):
            self.assertFalse(allowed(tool), tool)


if __name__ == "__main__":
    unittest.main()
