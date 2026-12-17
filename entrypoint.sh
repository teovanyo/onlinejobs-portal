#!/bin/sh
set -e

mkdir -p /data

if [ ! -f /data/onlinejobs.db ]; then
  if [ -f /app/seed/onlinejobs.db.gz ]; then
    echo "seeding /data/onlinejobs.db from compressed seed"
    gzip -dc /app/seed/onlinejobs.db.gz > /data/onlinejobs.db
  elif [ -f /app/seed/onlinejobs.db ]; then
    echo "seeding /data/onlinejobs.db from seed"
    cp /app/seed/onlinejobs.db /data/onlinejobs.db
  fi
fi

if [ -f /app/seed/outreach.db ]; then
  if [ ! -f /data/outreach.db ]; then
    echo "seeding /data/outreach.db from seed"
    cp /app/seed/outreach.db /data/outreach.db
  fi
fi

exec gunicorn --bind 0.0.0.0:${PORT:-3000} --workers 2 --threads 4 --timeout 120 --access-logfile - app:app
