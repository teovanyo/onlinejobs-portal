#!/bin/sh
set -e

mkdir -p /data

if [ ! -f /data/onlinejobs.db ]; then
  if [ -n "${SEED_URL:-}" ]; then
    echo "downloading job database seed..."
    curl -fSL --retry 5 --retry-delay 5 -o /tmp/onlinejobs.seed "$SEED_URL"
    case "$SEED_URL" in
      *.xz) xz -dc /tmp/onlinejobs.seed > /data/onlinejobs.db ;;
      *.gz) gzip -dc /tmp/onlinejobs.seed > /data/onlinejobs.db ;;
      *) cp /tmp/onlinejobs.seed /data/onlinejobs.db ;;
    esac
    rm -f /tmp/onlinejobs.seed
    echo "seed ready: $(ls -lh /data/onlinejobs.db)"
  elif [ -f /app/onlinejobs.db ]; then
    cp /app/onlinejobs.db /data/onlinejobs.db
  fi
fi

exec gunicorn --bind 0.0.0.0:${PORT:-3000} --workers 2 --threads 4 --timeout 120 --access-logfile - app:app
