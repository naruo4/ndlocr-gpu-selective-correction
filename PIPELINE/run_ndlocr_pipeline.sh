#!/usr/bin/env bash
set -uo pipefail

PIPE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)" || exit 1
BASE="${NDLOCR_ROOT:-$(dirname -- "$PIPE")}"
CFG="$PIPE/pipeline_config.env"
APP="$PIPE/pipeline_console.py"

if [[ -f "$CFG" ]]; then
  # shellcheck disable=SC1090
  source "$CFG" || exit $?
fi
PY="${PIPELINE_PYTHON:-$BASE/.venv/bin/python}"

if [[ ! -x "$PY" ]]; then
  echo "ERROR: NDLOCR venv Python がありません: $PY"
  rc=1
elif [[ ! -f "$APP" ]]; then
  echo "ERROR: pipeline がありません: $APP"
  rc=1
else
  NDLOCR_ROOT="$BASE" "$PY" "$APP" "$@"
  rc=$?
fi

echo
if (( rc == 0 )); then
  echo "NDLOCR 一気通貫パイプライン: 正常終了"
else
  echo "NDLOCR 一気通貫パイプライン: エラー終了 (code=$rc)"
fi

pause=1
for arg in "$@"; do
  case "$arg" in
    --check|-h|--help) pause=0 ;;
  esac
done
if [[ "$pause" == 1 && "${PIPELINE_NO_PAUSE:-0}" != "1" && -t 0 ]]; then
  read -r -p "Enterで閉じます..."
fi
exit "$rc"
