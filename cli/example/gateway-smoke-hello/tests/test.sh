#!/bin/sh
mkdir -p /logs/verifier
# Review (#1774): whitespace is ignored on purpose. This task shows that a route
# reaches its model and writes a file, so a stray space or newline is not a failure.
if [ "$(tr -d '[:space:]' < /app/hello.txt 2>/dev/null)" = "hello" ]; then
  echo 1 > /logs/verifier/reward.txt
else
  echo 0 > /logs/verifier/reward.txt
fi
