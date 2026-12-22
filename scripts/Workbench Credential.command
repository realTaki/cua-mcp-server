#!/bin/sh
# A Finder alias may point to this launcher. It contains no host, key or policy.
set -eu
here=$(CDPATH= cd "$(dirname "$0")" && pwd)
exec /usr/bin/python3 -I "$here/workbench_owner_handoff.py"
