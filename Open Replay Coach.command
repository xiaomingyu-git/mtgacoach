#!/bin/zsh

cd -- "$(dirname -- "$0")" || exit 1

# Finder launches Terminal without the same PATH as an interactive shell.
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"
export PYTHONPATH="$PWD/src${PYTHONPATH:+:$PYTHONPATH}"

is_supported_python() {
  "$1" -c 'import sys; sys.exit(sys.version_info < (3, 11))' >/dev/null 2>&1
}

python_bin=${REPLAY_COACH_PYTHON:-}
if [[ -n $python_bin ]]; then
  if ! is_supported_python "$python_bin"; then
    print -u2 -- "REPLAY_COACH_PYTHON must point to a working Python 3.11+ interpreter."
    exit 1
  fi
else
  for candidate in python3 python3.14 python3.13 python3.12 python3.11; do
    if is_supported_python "$candidate"; then
      python_bin=$candidate
      break
    fi
  done
  if [[ -z $python_bin ]]; then
    print -u2 -- "Replay Coach needs Python 3.11+. Install it or set REPLAY_COACH_PYTHON."
    exit 1
  fi
fi

app_args=(app --host 127.0.0.1 --port "${APP_PORT:-8765}")
if [[ -z ${REPLAY_COACH_NO_BROWSER:-} ]]; then
  app_args+=(--open-browser)
fi

exec "$python_bin" -u -m mtga_replay_coach "${app_args[@]}"
