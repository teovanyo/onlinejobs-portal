#!/bin/sh
set -e

mkdir -p /data

need_seed=0
if [ ! -f /data/onlinejobs.db ]; then need_seed=1; fi
if [ -n "${SEED_VERSION:-}" ] && [ "$(cat /data/.seed_version 2>/dev/null || true)" != "$SEED_VERSION" ]; then need_seed=1; fi

if [ "$need_seed" = "1" ]; then
  if [ -n "${SEED_URL:-}" ]; then
    echo "downloading job database seed..."
    curl -fSL --retry 5 --retry-delay 5 -o /tmp/onlinejobs.seed "$SEED_URL"
    case "$SEED_URL" in
      *.xz) xz -dc /tmp/onlinejobs.seed > /data/onlinejobs.db ;;
      *.gz) gzip -dc /tmp/onlinejobs.seed > /data/onlinejobs.db ;;
      *) cp /tmp/onlinejobs.seed /data/onlinejobs.db ;;
    esac
    rm -f /tmp/onlinejobs.seed
    if [ -n "${SEED_VERSION:-}" ]; then echo "$SEED_VERSION" > /data/.seed_version; fi
    echo "seed ready: $(ls -lh /data/onlinejobs.db)"
  elif [ -f /app/onlinejobs.db ]; then
    cp /app/onlinejobs.db /data/onlinejobs.db
  fi
fi

exec gunicorn --bind 0.0.0.0:${PORT:-3000} --workers 2 --threads 4 --timeout 120 --access-logfile - ${APP_MODULE:-app:app}
