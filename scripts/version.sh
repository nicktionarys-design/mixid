#!/bin/bash
# Prints MixID's version (APP_VERSION in app/server.py).
grep -m1 'APP_VERSION = ' "$(dirname "$0")/../app/server.py" | sed -E 's/.*"([^"]+)".*/\1/'
