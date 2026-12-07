#!/usr/bin/env bash
set -euo pipefail
umask 077
directory=${1:-./certs}
mkdir -p "$directory"
if [[ ! -f "$directory/ca.key" ]]; then
  openssl req -x509 -newkey rsa:2048 -nodes -days 365 -subj '/CN=AgentVault local CA' \
    -addext 'basicConstraints=critical,CA:TRUE' -addext 'keyUsage=critical,keyCertSign,cRLSign' \
    -keyout "$directory/ca.key" -out "$directory/ca.crt" 2>/dev/null
  chmod 444 "$directory/ca.crt"
fi
for service in agentvault agentvault-web authguard-authn authguard-authz authguard-web envoy; do
  if [[ ! -f "$directory/$service.key" ]]; then
    openssl req -new -newkey rsa:2048 -nodes -subj "/CN=$service" \
      -keyout "$directory/$service.key" -out "$directory/$service.csr" 2>/dev/null
    printf 'subjectAltName=DNS:%s,DNS:localhost,DNS:agentvault.local,IP:127.0.0.1\nextendedKeyUsage=serverAuth\nkeyUsage=digitalSignature,keyEncipherment\n' "$service" > "$directory/$service.extensions"
    openssl x509 -req -days 90 -in "$directory/$service.csr" -CA "$directory/ca.crt" \
      -CAkey "$directory/ca.key" -CAcreateserial -extfile "$directory/$service.extensions" \
      -out "$directory/$service.crt" 2>/dev/null
    # Each leaf is mounted individually; its enclosing host directory stays private.
    chmod 444 "$directory/$service.key" "$directory/$service.crt"
  fi
done
for role in authn authz; do
  file="$directory/$role.env"
  if [[ ! -f "$file" ]]; then
    printf 'AG_RUNTIME_TLS_CERTIFICATE_BASE64=%s\nAG_RUNTIME_TLS_PRIVATE_KEY_BASE64=%s\nAG_RUNTIME_TRUST_CA_CERT_BASE64=%s\n' \
      "$(openssl base64 -A -in "$directory/authguard-$role.crt")" \
      "$(openssl base64 -A -in "$directory/authguard-$role.key")" \
      "$(openssl base64 -A -in "$directory/ca.crt")" > "$file"
  fi
done
if [[ ! -f "$directory/agentvault.env" ]]; then
  for pair in 'CERTIFICATE agentvault.crt' 'PRIVATE_KEY agentvault.key'; do
    read -r name file <<< "$pair"
    printf 'AGENTVAULT__SERVER__TLS__%s="%s"\n' "$name" "$(awk '{printf "%s\\n", $0}' "$directory/$file")"
  done > "$directory/agentvault.env"
  printf 'AGENTVAULT__SERVER__AUTHGUARD__SCOPE_RESOLVER__CA_CERTIFICATE="%s"\n' \
    "$(awk '{printf "%s\\n", $0}' "$directory/ca.crt")" >> "$directory/agentvault.env"
fi
printf 'TLS identities ready in %s; copy and fill the separate AuthN/AuthZ env examples before starting Compose.\n' "$directory"
