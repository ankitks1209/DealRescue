#!/bin/zsh
# Thin wrapper kept for continuity. All logic, identity verification and
# isolation checks live in "manage.py db_maintenance" (recovery/maintenance.py).
#
#   scripts/db_roles.sh <env> <action> [target] [options]
#   e.g. scripts/db_roles.sh test identity dealrescue_test
#        scripts/db_roles.sh dev backup dealrescue_dev
#        scripts/db_roles.sh test create-disposable --template dealrescue_test
set -euo pipefail
cd "$(dirname "$0")/.."
env_name=${1:?env (dev|test|demo)}; shift
[[ "$env_name" =~ ^(dev|test|demo)$ ]] || { print -u2 "db_roles: refusing env $env_name"; exit 1; }
exec env -i PATH=/usr/bin:/bin:/opt/homebrew/bin HOME="$HOME" USER="$USER" DEALRESCUE_ENV="$env_name" \
  .venv/bin/python manage.py db_maintenance "$@"
