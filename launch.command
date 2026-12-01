#!/bin/zsh
set -euo pipefail
cd -- "${0:A:h}"
export PYTHONDONTWRITEBYTECODE=1

case ${1:-} in
  --repair)
    shift
    exec /usr/bin/python3 app.py --apply --browser-session "$@"
    ;;
  --browse)
    shift
    ;;
esac

exec /usr/bin/python3 app.py --browser-session "$@"
