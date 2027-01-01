#!/bin/bash
# Run Gradle in the engine's folder: gradle.sh <what to do...>
# The sites it downloads its parts from sometimes answer "too many requests". Then wait and go
# on, instead of failing the build (and with it, a release). Any other failure counts at once.
set -o pipefail
log=$(mktemp)
for wait in ${GRADLE_WAITS:-60 180 300 0}; do
  status=0
  ./gradlew --no-daemon "$@" 2>&1 | tee "$log" || status=$?
  if [ $status = 0 ] || [ "$wait" = 0 ] || ! grep -qE "Could not (GET|HEAD|download)" "$log"; then
    exit $status
  fi
  echo "::warning::A download was refused. Trying again in $wait seconds."
  sleep "$wait"
done
