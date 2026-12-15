#!/bin/sh
# Install (or reinstall) the nightly gift store refresh on this Mac: every day at 04:30, collections
# loaded more than 12 hours ago are downloaded again (scripts/sync_gifts.py --older 0.5).
# A Mac asleep at 04:30 runs it when it wakes. Remove: launchctl bootout gui/$(id -u)/com.mena-agent.sync-gifts
set -eu
REPO=$(cd "$(dirname "$0")/../.." && pwd)
TARGET="$HOME/Library/LaunchAgents/com.mena-agent.sync-gifts.plist"
mkdir -p "$HOME/Library/LaunchAgents" "$REPO/.cache"
sed "s#REPO#$REPO#g" "$REPO/scripts/schedule/sync-gifts.plist.template" > "$TARGET"
launchctl bootout "gui/$(id -u)/com.mena-agent.sync-gifts" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$TARGET"
echo "installed: $TARGET (log: $REPO/.cache/sync_gifts.log)"
