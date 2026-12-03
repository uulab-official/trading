#!/bin/sh
# Fixed loopback observation-readiness endpoint. No credentials or redirects.
set -eu
code="$(curl -q --noproxy '*' --silent --connect-timeout 2 --max-time 5 \
    --output /dev/null --write-out '%{http_code}' http://127.0.0.1:8080/health)"
test "$code" = 200
