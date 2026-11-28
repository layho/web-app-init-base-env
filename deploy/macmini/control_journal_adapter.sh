#!/bin/sh
# Journal adapter called by manage.sh.
# Isolation is the Python file-descriptor root, not a /tmp string prefix.
# This script does not call launchctl, git, or a service switch.
set -eu
here=$(CDPATH= cd -- "$(dirname "$0")" && pwd)
repo=$(CDPATH= cd -- "$here/../.." && pwd)
cd "$repo"
export PYTHONPATH="$repo${PYTHONPATH:+:$PYTHONPATH}"
for python in python3 python3.11 python3.12 python3.13 python3.14 python3.10; do
  if "$python" -c 'import sys; sys.exit(sys.version_info < (3, 10))' >/dev/null 2>&1; then
    exec "$python" -m app.control_joint.w07_adapter "$@"
  fi
done
echo 'BLOCKED: control journal adapter requires Python 3.10 or newer' >&2
exit 2
