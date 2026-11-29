#!/bin/sh
set -eu

# A Windows bind mount cannot guarantee the POSIX mode Mosquitto requires.
# Install the provisioned hashes in private, writable container memory.
install -o mosquitto -g mosquitto -m 0600 /run/coldguard-provisioning/passwd /run/coldguard/passwd
exec /docker-entrypoint.sh "$@"
