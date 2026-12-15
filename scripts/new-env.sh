#!/usr/bin/env bash
# Write .env from .env.example with random passwords and secrets.
#   scripts/new-env.sh            refuses to overwrite an existing .env
#   scripts/new-env.sh --force    replaces it
set -euo pipefail

cd "$(dirname "$0")/.."
if [ -f .env ] && [ "${1:-}" != "--force" ]; then
  echo ".env already exists; pass --force to replace it" >&2
  exit 1
fi

rand() { openssl rand -hex "$1"; }
pg="$(rand 16)"
rmq="$(rand 16)"

cp .env.example .env.tmp
sed -i.bak \
  -e "s|^POSTGRES_PASSWORD=.*|POSTGRES_PASSWORD=$pg|" \
  -e "s|^RABBITMQ_DEFAULT_PASS=.*|RABBITMQ_DEFAULT_PASS=$rmq|" \
  -e "s|^DATABASE_URL=postgresql://\([^:]*\):[^@]*@|DATABASE_URL=postgresql://\1:$pg@|" \
  -e "s|^RABBITMQ_URL=amqp://\([^:]*\):[^@]*@|RABBITMQ_URL=amqp://\1:$rmq@|" \
  -e "s|^JWT_SECRET=.*|JWT_SECRET=$(rand 32)|" \
  -e "s|^HTTP_TASK_SIGNING_SECRET=.*|HTTP_TASK_SIGNING_SECRET=$(rand 32)|" \
  -e "s|^GF_SECURITY_ADMIN_PASSWORD=.*|GF_SECURITY_ADMIN_PASSWORD=$(rand 12)|" \
  .env.tmp
rm -f .env.tmp.bak
if grep -q 'your_' .env.tmp; then
  echo "placeholders left in .env.example that this script does not fill:" >&2
  grep -n 'your_' .env.tmp >&2
  rm -f .env.tmp
  exit 1
fi
chmod 600 .env.tmp
mv .env.tmp .env
echo "wrote .env with new passwords and secrets"
