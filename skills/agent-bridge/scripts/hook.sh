#!/usr/bin/env sh
DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
EVENT="${1:-}"
for p in python3 python "py -3" "uv run --python 3.12 python"; do
  if $p -c "import sys; assert sys.version_info >= (3, 8)" >/dev/null 2>&1; then
    if [ -n "$EVENT" ]; then
      exec $p -B "$DIR/bridge.py" hook --event "$EVENT"
    fi
    exec $p -B "$DIR/bridge.py" hook
  fi
done
exit 0
