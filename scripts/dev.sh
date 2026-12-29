#!/usr/bin/env bash
set -euo pipefail

if [[ ! -f accession/app.py ]]; then
  printf '%s\n' 'Run accession-dev from the Accession checkout root.' >&2
  exit 1
fi

umask 077
mkdir -p .dev/tls
if [[ ! -s .dev/tls/localhost-key.pem ]] || ! openssl x509 -checkend 86400 -noout -in .dev/tls/localhost.pem >/dev/null 2>&1; then
  mkcert -cert-file .dev/tls/localhost.pem -key-file .dev/tls/localhost-key.pem localhost 127.0.0.1 ::1
fi

export ACCESSION_DATA="${ACCESSION_DATA:-$PWD/.dev/data}"
export ACCESSION_CONFIG="${ACCESSION_CONFIG:-$PWD/.dev/config}"
if [[ -n ${ACCESSION_OIDC_ISSUER:-} ]]; then
  export ACCESSION_PUBLIC_URL=https://localhost:8443
  if [[ -z ${ACCESSION_SESSION_SECRET:-} ]]; then
    if [[ ! -s .dev/session-secret ]]; then
      python3 -c 'import secrets; print(secrets.token_urlsafe(32))' > .dev/session-secret
    fi
    export ACCESSION_SESSION_SECRET
    ACCESSION_SESSION_SECRET=$(cat .dev/session-secret)
  fi
fi

exec uv run --frozen python -m uvicorn accession.app:create_app --factory --reload \
  --reload-dir accession --reload-dir beetsplug --host 127.0.0.1 --port 8443 \
  --ssl-certfile .dev/tls/localhost.pem --ssl-keyfile .dev/tls/localhost-key.pem --no-access-log
