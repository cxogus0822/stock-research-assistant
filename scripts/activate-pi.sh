#!/usr/bin/env bash
# Source this file to select the project's Raspberry Pi development environment.
if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  printf '%s\n' 'Use: source scripts/activate-pi.sh'
  exit 1
fi
pi_project_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
if [[ ! -f "$pi_project_root/.venv/bin/activate" || ! -x "$pi_project_root/.tools/node/bin/node" ]]; then
  printf '%s\n' 'Raspberry Pi Python/Node environment is not installed.'
  return 1
fi
source "$pi_project_root/.venv/bin/activate"
export PATH="$pi_project_root/.tools/node/bin:$HOME/.local/bin:$PATH"
cd -- "$pi_project_root"
unset pi_project_root
