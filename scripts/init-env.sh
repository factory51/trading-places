#!/bin/sh
# Creates .env from .env.example and fills in random local secrets.
# Never overwrites an existing .env.
set -eu
cd "$(dirname "$0")/.."
if [ -f .env ]; then
  echo ".env already exists; leaving it alone."
  exit 0
fi
token=$(openssl rand -hex 24)
pgpass=$(openssl rand -hex 16)
sed -e "s/^DASHBOARD_TOKEN=.*/DASHBOARD_TOKEN=${token}/" \
    -e "s/^POSTGRES_PASSWORD=.*/POSTGRES_PASSWORD=${pgpass}/" \
    .env.example > .env
chmod 600 .env
echo "Created .env. Add your Alpaca paper keys to it; the dashboard token is in DASHBOARD_TOKEN."
