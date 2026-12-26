#!/bin/sh
# Creates .env from .env.example and fills in the install's secrets.
# An existing .env is kept; only secrets it is missing are added.
set -eu
cd "$(dirname "$0")/.."

fernet_key() { openssl rand -base64 32 | tr '+/' '-_'; }

if [ ! -f .env ]; then
  sed -e "s/^POSTGRES_PASSWORD=.*/POSTGRES_PASSWORD=$(openssl rand -hex 16)/" .env.example > .env
  chmod 600 .env
  echo "Created .env."
fi

# set NAME VALUE: fill NAME in .env if it is absent or empty.
set_if_missing() {
  if grep -q "^$1=..*" .env; then return 1; fi
  if grep -q "^$1=" .env; then
    tmp=$(mktemp) && sed "s|^$1=.*|$1=$2|" .env > "$tmp" && cat "$tmp" > .env && rm "$tmp"
  else
    printf '%s=%s\n' "$1" "$2" >> .env
  fi
}

set_if_missing SECRETS_KEY "$(fernet_key)" || true
setup_key=$(openssl rand -hex 24)
if set_if_missing SETUP_KEY "$setup_key"; then
  echo
  echo "Setup key (needed once, to create the admin account in the browser):"
  echo
  echo "    $setup_key"
  echo
  echo "It is also saved as SETUP_KEY in .env."
else
  echo "A setup key already exists: see SETUP_KEY in .env."
fi
