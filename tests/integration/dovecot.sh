#!/usr/bin/env bash
# Start or stop the Dovecot server that the integration tests run against (docs/decisions.md,
# D14). CI's integration job runs it; so can you, with Docker.
#
#   tests/integration/dovecot.sh start   make a test CA and certificate, start Dovecot, wait for it
#   tests/integration/dovecot.sh stop    remove the container and the certificates
#
# It needs Docker: Docker Desktop, or on macOS colima (brew install colima docker && colima
# start), and the project set up with uv sync --locked --extra dev.
#
# Dovecot listens on 127.0.0.1 only: IMAPS on port 10993, and IMAP with STARTTLS on 10143. Its
# config is tests/integration/dovecot/, mounted over the image's conf.d. Its certificate is
# signed by a CA made here, in tests/integration/.tls/, which the tests trust explicitly. None
# of it is a real credential, and none of it is committed.
set -euo pipefail

# Pinned by digest, so a moved tag can't change what runs. Re-check by hand when you touch
# it: Dependabot doesn't read this file.
IMAGE="dovecot/dovecot:2.4.5@sha256:43c14def08a57f25107593cbcf64a0a6fbae84a7b9de7aa038513c9b21e91914"
NAME="mail-archive-dovecot"
# tests/integration/harness.py uses the same ports and paths.
IMAPS_PORT=10993
IMAP_PORT=10143
HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$HERE/../.." && pwd)"
TLS="$HERE/.tls"

make_certificates() {
  rm -rf "$TLS"
  mkdir -p "$TLS/server"
  cat >"$TLS/openssl.cnf" <<'EOF'
[req]
distinguished_name = dn
prompt = no

[dn]
CN = mail-archive test CA

[ca]
basicConstraints = critical, CA:TRUE
keyUsage = critical, keyCertSign, cRLSign
subjectKeyIdentifier = hash

[server]
basicConstraints = critical, CA:FALSE
keyUsage = critical, digitalSignature, keyEncipherment
extendedKeyUsage = serverAuth
subjectAltName = DNS:localhost, IP:127.0.0.1
subjectKeyIdentifier = hash
authorityKeyIdentifier = keyid
EOF
  openssl req -x509 -new -newkey rsa:2048 -nodes -days 7 -config "$TLS/openssl.cnf" \
    -extensions ca -keyout "$TLS/ca.key" -out "$TLS/ca.crt" 2>/dev/null
  openssl req -new -newkey rsa:2048 -nodes -config "$TLS/openssl.cnf" -subj "/CN=localhost" \
    -keyout "$TLS/server/tls.key" -out "$TLS/server.csr" 2>/dev/null
  openssl x509 -req -in "$TLS/server.csr" -CA "$TLS/ca.crt" -CAkey "$TLS/ca.key" \
    -set_serial "0x$(openssl rand -hex 8)" -days 7 -extfile "$TLS/openssl.cnf" \
    -extensions server -out "$TLS/server/tls.crt" 2>/dev/null
  # Dovecot runs as an unprivileged user in the container, and has to read its key.
  chmod 0755 "$TLS/server"
  chmod 0644 "$TLS/server/tls.crt" "$TLS/server/tls.key"
}

start() {
  if ! command -v docker >/dev/null; then
    echo "dovecot.sh: Docker isn't installed. On macOS: brew install colima docker && colima start" >&2
    exit 1
  fi
  make_certificates
  docker rm -f -v "$NAME" >/dev/null 2>&1 || true
  docker run -d --name "$NAME" \
    -p "127.0.0.1:$IMAPS_PORT:31993" -p "127.0.0.1:$IMAP_PORT:31143" \
    -v "$HERE/dovecot:/etc/dovecot/conf.d:ro" \
    -v "$TLS/server:/etc/dovecot/ssl:ro" \
    "$IMAGE" >/dev/null
  if ! (cd "$ROOT" && uv run python -m tests.integration.harness); then
    docker logs "$NAME" >&2 || true
    exit 1
  fi
  echo "Dovecot is up: IMAPS on 127.0.0.1:$IMAPS_PORT, STARTTLS on 127.0.0.1:$IMAP_PORT."
  echo "Run the tests with: uv run pytest -m integration"
}

stop() {
  docker rm -f -v "$NAME" >/dev/null 2>&1 || true
  rm -rf "$TLS"
}

case "${1:-}" in
  start) start ;;
  stop) stop ;;
  *)
    echo "usage: tests/integration/dovecot.sh start|stop" >&2
    exit 2
    ;;
esac
