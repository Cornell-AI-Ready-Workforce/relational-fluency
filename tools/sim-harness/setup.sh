#!/bin/sh
# One setup script for the readiness-check harness (macOS, Linux; on Windows use Git Bash or WSL).
#
#   ./setup.sh                 create .venv, install requirements, check this machine, install /test-scenario
#   ./setup.sh --no-command    the same, without installing the Claude Code slash command
#   ./setup.sh --drafts DIR    where the slash command may write proposed scenario fixes (default: ./drafts)
#
# It does not need the sim repo to exist yet; the final check tells you what to point RF_SIM_REPO at.
set -eu

cd "$(dirname "$0")"
INSTALL_COMMAND=1
DRAFTS="$(pwd)/drafts"
while [ $# -gt 0 ]; do
  case "$1" in
    --no-command) INSTALL_COMMAND=0 ;;
    --drafts) shift; DRAFTS="$1" ;;
    -h|--help) sed -n '2,8p' "$0"; exit 0 ;;
    *) echo "setup.sh: unknown option $1" >&2; exit 2 ;;
  esac
  shift
done

# 1. a Python of 3.10 or newer
PY=""
for cand in python3.12 python3.11 python3.10 python3 python; do
  if command -v "$cand" >/dev/null 2>&1 && "$cand" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null; then
    PY="$cand"; break
  fi
done
if [ -z "$PY" ]; then
  echo "setup.sh: no Python 3.10 or newer found. Install one (python.org, or: brew install python@3.12) and run this again." >&2
  exit 1
fi
echo "using $($PY --version) ($PY)"

# 2. the virtual environment and the three packages
if [ ! -d .venv ]; then
  "$PY" -m venv .venv
fi
if [ -x .venv/bin/python ]; then VPY=.venv/bin/python; else VPY=.venv/Scripts/python.exe; fi
"$VPY" -m pip install --quiet --upgrade pip
"$VPY" -m pip install --quiet -r requirements.txt
echo "installed requirements.txt into .venv"

# 3. the Claude Code slash command
if [ "$INSTALL_COMMAND" -eq 1 ]; then
  mkdir -p "$DRAFTS"
  "$VPY" -m harness.install_command --drafts "$DRAFTS"
fi

# 4. what is still missing on this machine
echo
echo "checking this machine:"
if "$VPY" -m harness.doctor; then
  echo
  echo "ready. Try:  bin/test-scenario CS3 --dry-run"
else
  echo
  echo "fix the FAIL lines above, then run ./setup.sh again (it is safe to repeat)." >&2
  exit 1
fi
