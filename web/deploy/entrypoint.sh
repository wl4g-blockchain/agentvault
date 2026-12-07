#!/bin/sh
set -eu

# Reuse the image's current Nginx configuration; only its selected transport changes.
if [ "${AGENTVAULT_WEB_TLS_ENABLED:-false}" = true ] && [ "${1:-}" = nginx ]; then
  runtime=/tmp/agentvault-nginx
  mkdir -p "$runtime"
  sed 's#listen 8080;#listen 8080 ssl;\n  ssl_certificate /run/agentvault/tls/tls.crt;\n  ssl_certificate_key /run/agentvault/tls/tls.key;\n  ssl_protocols TLSv1.2 TLSv1.3;#' \
    /etc/nginx/conf.d/default.conf > "$runtime/site.conf"
  sed "s#include /etc/nginx/conf.d/\*.conf;#include $runtime/site.conf;#" \
    /etc/nginx/nginx.conf > "$runtime/nginx.conf"
  set -- "$@" -c "$runtime/nginx.conf"
fi
exec /docker-entrypoint.sh "$@"
