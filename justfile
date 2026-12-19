# Upgraded v3 deployments may still call the service "client".
service := ```
    set -eu
    services=$(docker compose config --services)
    for name in streamdl client; do
        if printf '%s\n' "$services" | grep -Fxq "$name"; then
            echo "$name"
            exit 0
        fi
    done
    echo 'Expected a Compose service named streamdl or client.' >&2
    exit 1
    ```

# Watch active downloads, or use `just status --once` for a single snapshot.
[positional-arguments]
status *args:
    @docker compose exec {{quote(service)}} status "$@"

# Retry missing VODs on the channel's next check.
[positional-arguments]
redownload channel:
    @docker compose exec -T {{quote(service)}} streamdl redownload -- "$1"
