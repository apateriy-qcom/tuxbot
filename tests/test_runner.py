import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import remote_runner

BASHRC = """\
# Typical Ubuntu guard: stop here unless the shell is interactive.
case $- in *i*) ;; *) return;; esac
echo "Welcome banner that must not leak into the env"
export ANTHROPIC_AUTH_TOKEN=fresh-token
export ANTHROPIC_BASE_URL=https://qgenie.example/anthropic
export CLAUDE_CONFIG_DIR="$HOME/.claude-genai"
export https_proxy=http://proxy.example:9000
export UNRELATED_SECRET=do-not-import
export ANTHROPIC_CUSTOM_HEADERS="a: 1
b: 2"
"""


class BashrcEnvTest(unittest.TestCase):
    def run_with_bashrc(self, content, inherited=None):
        with tempfile.TemporaryDirectory() as home:
            if content is not None:
                Path(home, ".bashrc").write_text(content)
            with mock.patch.dict(os.environ, {"HOME": home, **(inherited or {})}):
                return remote_runner.bashrc_env(), home

    def test_imports_only_llm_and_proxy_variables_past_interactive_guard(self):
        env, home = self.run_with_bashrc(BASHRC)
        self.assertEqual(env["ANTHROPIC_AUTH_TOKEN"], "fresh-token")
        self.assertEqual(env["ANTHROPIC_BASE_URL"], "https://qgenie.example/anthropic")
        self.assertEqual(env["CLAUDE_CONFIG_DIR"], f"{home}/.claude-genai")
        self.assertEqual(env["https_proxy"], "http://proxy.example:9000")
        self.assertEqual(env["ANTHROPIC_CUSTOM_HEADERS"], "a: 1\nb: 2")
        self.assertNotIn("UNRELATED_SECRET", env)
        self.assertNotIn("PATH", env)

    def test_inherited_variables_are_not_reimported(self):
        env, _ = self.run_with_bashrc(BASHRC, inherited={"CLAUDE_CODE_SESSION_ID": "parent", "https_proxy": "http://old:1"})
        self.assertNotIn("CLAUDE_CODE_SESSION_ID", env)
        self.assertEqual(env["https_proxy"], "http://proxy.example:9000")  # changed by .bashrc, so imported

    def test_no_bashrc_imports_nothing(self):
        env, _ = self.run_with_bashrc(None)
        self.assertEqual(env, {})

    def test_bashrc_that_exits_imports_nothing(self):
        env, _ = self.run_with_bashrc("export ANTHROPIC_AUTH_TOKEN=x\nexit 0\n")
        self.assertEqual(env, {})


if __name__ == "__main__":
    unittest.main()
