# Watch active downloads, or use `just status --once` for a single snapshot.
[positional-arguments]
status *args:
    @docker compose exec streamdl status "$@"
