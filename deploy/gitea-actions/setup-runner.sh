#!/bin/sh
# Install and register the repository-level Gitea Actions runner (host mode).
# Verified on macOS 15 / Gitea 28.4.0 / gitea-runner 6.2.0.
set -eu
GITEA=${GITEA:-http://127.0.0.1:3000}
REPO=${REPO:-layho/v080-gitea-contract-test}
NAME=${NAME:-v080-ci-host}
TOKEN_FILE=${TOKEN_FILE:-$HOME/.config/v080-gitea/token}
CONFIG_DIR=${CONFIG_DIR:-/opt/homebrew/etc/gitea-runner}

command -v gitea-runner >/dev/null 2>&1 || brew install act_runner
mkdir -p "$CONFIG_DIR"
TOKEN=$(cat "$TOKEN_FILE")
REG=$(curl -sf -X POST -H "Authorization: token $TOKEN" \
  "$GITEA/api/v1/repos/$REPO/actions/runners/registration-token" | sed -n 's/.*"token":"\([^"]*\)".*/\1/p')
test -n "$REG"
cd "$CONFIG_DIR"
gitea-runner register --no-interactive --instance "$GITEA" --token "$REG" \
  --name "$NAME" --labels host

AGENT="$HOME/Library/LaunchAgents/com.layho.gitea-runner.plist"
cat > "$AGENT" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
	<key>Label</key><string>com.layho.gitea-runner</string>
	<key>ProgramArguments</key>
	<array>
		<string>/opt/homebrew/opt/gitea-runner/bin/gitea-runner</string>
		<string>daemon</string>
		<string>--config</string>
		<string>$CONFIG_DIR/config.yaml</string>
	</array>
	<key>EnvironmentVariables</key>
	<dict>
		<key>PATH</key>
		<string>/opt/homebrew/bin:/opt/homebrew/sbin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
		<key>HOME</key>
		<string>$HOME</string>
	</dict>
	<key>WorkingDirectory</key><string>$CONFIG_DIR</string>
	<key>RunAtLoad</key><true/>
	<key>KeepAlive</key><true/>
	<key>ThrottleInterval</key><integer>10</integer>
	<key>StandardOutPath</key><string>/private/tmp/com.layho.gitea-runner.log</string>
	<key>StandardErrorPath</key><string>/private/tmp/com.layho.gitea-runner.err</string>
</dict>
</plist>
PLIST
launchctl bootout "gui/$(id -u)/com.layho.gitea-runner" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$AGENT"
launchctl print "gui/$(id -u)/com.layho.gitea-runner" | grep -E 'state =|pid ='
curl -s -H "Authorization: token $TOKEN" \
  "$GITEA/api/v1/repos/$REPO/actions/runners"
