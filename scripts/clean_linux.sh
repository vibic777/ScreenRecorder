#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
DRY_RUN=0
FAILURES=0

usage() {
  cat <<EOF
Использование: $0 [--dry-run] [-h|--help]

  --dry-run       показать точные цели, ничего не удалять
  -h, --help      показать эту справку

Удаляются только PyInstaller work-файлы, тестовые и Python-кэши, egg-info.
Сохраняются build/release-*, dist, releases, .test-output с записями/отчётами,
виртуальные окружения, логи и настройки.
EOF
}

for arg in "$@"; do
  case "$arg" in
    --dry-run) DRY_RUN=1 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Неизвестный аргумент: $arg" >&2; usage >&2; exit 2 ;;
  esac
done

clean_path() {
  local path="$1"
  [[ -e "$path" || -L "$path" ]] || return 0
  local relative="${path#"$ROOT"/}"
  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "[предпросмотр] $relative"
  elif rm -rf -- "$path"; then
    echo "[удалено] $relative"
  else
    echo "[ошибка] Не удалось удалить $relative" >&2
    FAILURES=1
  fi
}

for relative in build/ScreenRec build/ScreenRec.spec build/screenrec.ico dist-build; do
  clean_path "$ROOT/$relative"
done

while IFS= read -r -d '' path; do
  clean_path "$path"
done < <(
  find "$ROOT" \
    \( -path "$ROOT/.git" -o -path "$ROOT/.venv" -o -path "$ROOT/.venv-legacy" \
       -o -path "$ROOT/build" -o -path "$ROOT/dist" -o -path "$ROOT/releases" \
       -o -path "$ROOT/.test-output" -o -path "$ROOT/technical-debt" \
       -o -path "$ROOT/node_modules" \) -prune -o \
    -type d \( -name __pycache__ -o -name .pytest_cache -o -name .mypy_cache \
       -o -name .ruff_cache -o -name '*.egg-info' \) -print0 -prune 2>/dev/null
)

if [[ "$FAILURES" -ne 0 ]]; then
  exit "$FAILURES"
fi
echo 'Сохранены: build/release-*, dist, releases, .test-output, окружения, логи и настройки.'
