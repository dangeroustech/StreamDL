# Watch active downloads, or use `just status --once` for a single snapshot.
[positional-arguments]
status *args:
    #!/bin/sh
    set -eu
    # Upgraded v3 deployments may still call the service "client".
    services=$(docker compose config --services)
    for service in streamdl client; do
        if printf '%s\n' "$services" | grep -Fxq "$service"; then
            exec docker compose exec "$service" status "$@"
        fi
    done
    echo 'Expected a Compose service named streamdl or client.' >&2
    exit 1
