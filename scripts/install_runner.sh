#!/usr/bin/env bash
# Install the tuxAI runner for this account. Run it on your own devcompute, from your own
# clone of this repo, with the dispatcher public key the tuxAI admin generated for you:
#
#   scripts/install_runner.sh "ssh-ed25519 AAAA... tuxai-<you>"
#
# It sets up .venv, a default profiles file, and a restricted authorized_keys entry that only
# lets that key run remote_runner.py. It then prints the targets.json entry for the admin.
set -euo pipefail

pubkey=${1:?usage: $0 \"ssh-ed25519 AAAA... tuxai-<you>\"}
case $pubkey in
  ssh-ed25519\ *|ssh-rsa\ *|ecdsa-sha2-*) ;;
  *) echo "error: argument is not an SSH public key" >&2; exit 1 ;;
esac

repo=$(cd "$(dirname "$0")/.." && pwd -P)
workdir=${TUXAI_WORKDIR:-$repo/work}
profiles=${TUXAI_PROFILES_FILE:-$HOME/.config/tuxai/profiles.json}

step() { echo "==> [$1/5] $2" >&2; }

unset PYTHONPATH  # Qualcomm hosts: /pkg/qct/lint/pymod shadows venv packages
step 1 "Python virtualenv: $repo/.venv ($(python3 --version 2>&1))"
[ -x "$repo/.venv/bin/python" ] || python3 -m venv "$repo/.venv"
step 2 "Installing requirements (claude-agent-sdk is ~190 MB; this can take a few minutes on NFS)"
"$repo/.venv/bin/pip" install --progress-bar on -r "$repo/requirements.txt" 2>&1 |
  { grep -vE "^(Requirement already satisfied|DEPRECATION)" >&2 || true; }

step 3 "Workdir $workdir and profiles $profiles"
mkdir -p "$workdir" "$(dirname "$profiles")"
[ -f "$profiles" ] || echo '{"claude": {"provider": "claude"}}' > "$profiles"
chmod 600 "$profiles"
[ -f "$HOME/.claude/settings.json" ] ||
  echo "warning: ~/.claude/settings.json not found; log Claude Code in to QGenie before using tuxAI" >&2

step 4 "Adding restricted dispatcher key to ~/.ssh/authorized_keys"
command="/usr/bin/env PYTHONPATH= TUXAI_WORKDIR=$workdir TUXAI_PROFILES_FILE=$profiles $repo/.venv/bin/python $repo/remote_runner.py"
mkdir -p "$HOME/.ssh"
chmod 700 "$HOME/.ssh"  # sshd ignores authorized_keys if ~/.ssh is group/world-writable
touch "$HOME/.ssh/authorized_keys"
chmod 600 "$HOME/.ssh/authorized_keys"
if grep -qF "$(awk '{print $2}' <<<"$pubkey")" "$HOME/.ssh/authorized_keys"; then
  echo "dispatcher key is already in ~/.ssh/authorized_keys; left unchanged" >&2
else
  echo "restrict,command=\"$command\" $pubkey" >> "$HOME/.ssh/authorized_keys"
fi

step 5 "Done"
echo
echo "Installed. Send this targets.json entry to the tuxAI admin:"
"$repo/.venv/bin/python" - "$command" "$profiles" <<'EOF'
import json, os, shlex, socket, sys
command, profiles = sys.argv[1], json.load(open(sys.argv[2]))
print(json.dumps({
    "host": socket.getfqdn(), "user": os.environ.get("USER") or os.getlogin(),
    "command": shlex.split(command), "profiles": list(profiles),
}, indent=2))
EOF
