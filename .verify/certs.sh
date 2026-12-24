#!/usr/bin/env bash
set -euo pipefail

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
CERT_DIR="$ROOT/work/certs"
mkdir -p "$CERT_DIR"

openssl req -x509 -newkey rsa:2048 -nodes -days 2 \
  -keyout "$CERT_DIR/ca-key.pem" -out "$CERT_DIR/ca.pem" \
  -subj "/CN=ShibaClaw local verification CA" \
  -addext "basicConstraints=critical,CA:TRUE" \
  -addext "keyUsage=critical,keyCertSign,cRLSign"

openssl req -newkey rsa:2048 -nodes \
  -keyout "$CERT_DIR/shiba.test-key.pem" \
  -out "$CERT_DIR/shiba.test.csr" \
  -subj "/CN=shiba.test" \
  -addext "subjectAltName=DNS:shiba.test"

cat > "$CERT_DIR/server.ext" <<'EOF'
basicConstraints=critical,CA:FALSE
keyUsage=critical,digitalSignature,keyEncipherment
extendedKeyUsage=serverAuth
subjectAltName=DNS:shiba.test
EOF

openssl x509 -req -days 2 -sha256 \
  -in "$CERT_DIR/shiba.test.csr" \
  -CA "$CERT_DIR/ca.pem" -CAkey "$CERT_DIR/ca-key.pem" -CAcreateserial \
  -out "$CERT_DIR/shiba.test.pem" -extfile "$CERT_DIR/server.ext"

openssl verify -CAfile "$CERT_DIR/ca.pem" "$CERT_DIR/shiba.test.pem"
openssl x509 -in "$CERT_DIR/shiba.test.pem" -noout -text | grep -q "DNS:shiba.test"
