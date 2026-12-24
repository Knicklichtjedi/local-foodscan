#!/bin/sh
# Import the BLS on the first start, then run the API.
set -e
if [ ! -f data/foods.db ]; then
  zip=$(ls data/BLS_4_0*.zip 2>/dev/null | head -n 1)
  if [ -z "$zip" ]; then
    echo "No food data yet: put BLS_4_0_2025_DE.zip into the data folder." >&2
    sleep 15
    exit 1
  fi
  echo "First start: importing $zip (about 20 seconds)"
  python -m app.importer "$zip" data/foods.db
fi
exec uvicorn app.main:app --host 127.0.0.1 --port 8080
