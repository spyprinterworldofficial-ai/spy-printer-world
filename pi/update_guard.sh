#!/bin/bash
# Runs before every start of the print worker (systemd ExecStartPre, added by setup_remote_updates.sh).
# After a remote update: if the new version fails to start 3 times, put back the version that worked.
# Normal starts (no update in progress) do nothing.
M="${SPY_UPDATE_MARKER:-$HOME/.spy-update}"
[ -f "$M" ] || exit 0
grep -q '^rolledback=1' "$M" && exit 0
old=$(sed -n 's/^old=//p' "$M")
n=$(sed -n 's/^attempts=//p' "$M"); n=$(( ${n:-0} + 1 ))
if [ "$n" -gt 3 ] && [ -n "$old" ]; then
  if git -C "$(dirname "$0")" reset --hard "$old"; then
    echo "rolledback=1" >> "$M"
    echo "update_guard: the new version failed to start 3 times - went back to $old"
  fi
else
  sed -i '/^attempts=/d' "$M"
  echo "attempts=$n" >> "$M"
fi
exit 0
