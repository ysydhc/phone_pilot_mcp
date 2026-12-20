#!/usr/bin/env bash
# Launch phone-pilot MCP server via ultra-lightweight Rust lazy-spawn proxy (~2.5MB RSS),
# with automatic fallback or explicit escape hatch (PP_USE_PYTHON_MCP=1) to pure Python.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
export PP_REPO_ROOT="${PP_REPO_ROOT:-$REPO_ROOT}"

# Preserve caller overrides before sourcing optional repo-root .env
_CALLER_USE_PY="${PP_USE_PYTHON_MCP:-}"
_CALLER_LOAD_ALL="${PHONE_PILOT_LOAD_ALL_TOOLS:-}"
_CALLER_SERIAL="${PHONE_PILOT_DEVICE_SERIAL:-}"
_CALLER_PLATFORM="${PHONE_PILOT_PLATFORM:-}"
_CALLER_PYTHON="${PP_PYTHON:-}"

if [ -f "$REPO_ROOT/.env" ]; then
  set -a
  # shellcheck disable=SC1091
  . "$REPO_ROOT/.env"
  set +a
fi

[ -n "$_CALLER_USE_PY" ] && export PP_USE_PYTHON_MCP="$_CALLER_USE_PY"
[ -n "$_CALLER_LOAD_ALL" ] && export PHONE_PILOT_LOAD_ALL_TOOLS="$_CALLER_LOAD_ALL"
[ -n "$_CALLER_SERIAL" ] && export PHONE_PILOT_DEVICE_SERIAL="$_CALLER_SERIAL"
[ -n "$_CALLER_PLATFORM" ] && export PHONE_PILOT_PLATFORM="$_CALLER_PLATFORM"
[ -n "$_CALLER_PYTHON" ] && export PP_PYTHON="$_CALLER_PYTHON"

_USE_PY_LOWER="$(printf '%s' "${PP_USE_PYTHON_MCP:-0}" | tr '[:upper:]' '[:lower:]')"
if [ "$_USE_PY_LOWER" != "1" ] && [ "$_USE_PY_LOWER" != "true" ] && [ "$_USE_PY_LOWER" != "yes" ]; then
  for _CAND in \
    "${PP_MCP_STDIO_BIN:-}" \
    "$REPO_ROOT/adapters/pp-mcp-stdio/target/release/pp-mcp-stdio" \
    "$HOME/.local/bin/pp-mcp-stdio"
  do
    if [ -n "$_CAND" ] && [ -x "$_CAND" ]; then
      exec "$_CAND" "$@"
    fi
  done
fi

export PYTHONPATH="${PYTHONPATH:+$PYTHONPATH:}$REPO_ROOT"

PYTHON_BIN=""
for _PY in \
  "${PP_PYTHON:-}" \
  "$REPO_ROOT/.venv/bin/python" \
  "$HOME/.openharness-venv/bin/python"
do
  if [ -n "$_PY" ] && [ -x "$_PY" ]; then
    PYTHON_BIN="$_PY"
    break
  fi
done

if [ -z "$PYTHON_BIN" ]; then
  if command -v python3 >/dev/null 2>&1; then
    PYTHON_BIN="$(command -v python3)"
  else
    echo "run_mcp_stdio.sh: no Python interpreter found (checked PP_PYTHON, .venv, ~/.openharness-venv, PATH python3)" >&2
    exit 1
  fi
fi

exec "$PYTHON_BIN" -m phone_pilot.mcp.server "$@"
