#!/bin/sh
# Starts the stack with Compose Watch, and recreates the services that load
# backend/config/.env when that file changes.
#
# Compose injects env_file values when a container is created. Watch can sync
# files and restart a container, but it does not re-read env_file, so a restart
# keeps the old environment. Recreating the container is what applies the new
# values. Pydantic Settings then sees them, because process environment wins
# over the .env file.
#
# Recreation starts from the image, which drops files Compose Watch had copied
# into the old container. Restore the current host source before starting the
# replacements, because Watch does not replay earlier sync events.
set -eu
cd "$(dirname "$0")/.."

COMPOSE="docker compose -f docker-compose.yml"
ENV_FILE=backend/config/.env
# Every service that takes backend/config/.env through Compose.
ENV_SERVICES="app celery-worker celery-beat flower svix-server"

ENV_WATCH_PID=""
COMPOSE_WATCH_PID=""
CLEANED=0

env_checksum() {
    if [ -f "$ENV_FILE" ]; then
        cksum "$ENV_FILE"
    else
        echo missing
    fi
}

copy_contents() {
    service=$1
    src=$2
    dest=$3
    if [ -d "$src" ]; then
        $COMPOSE cp "$src/." "$service:$dest/"
    elif [ -f "$src" ]; then
        $COMPOSE cp "$src" "$service:$dest"
    fi
}

restore_synced_source() {
    # Match the develop.watch sync targets in docker-compose.yml.
    copy_contents app backend/app /root_project/app
    copy_contents app backend/migrations /root_project/migrations
    copy_contents app backend/scripts /root_project/scripts
    copy_contents app backend/tests /root_project/tests

    copy_contents celery-worker backend/app /root_project/app
    copy_contents celery-worker backend/scripts /root_project/scripts

    copy_contents celery-beat backend/app /root_project/app
    copy_contents celery-beat backend/scripts /root_project/scripts

    for path in backend/* backend/.[!.]*; do
        [ -e "$path" ] || continue
        name=${path#backend/}
        case "$name" in
            .venv|config) continue ;;
        esac
        if [ -d "$path" ]; then
            copy_contents flower "$path" "/root_project/$name"
        else
            copy_contents flower "$path" /root_project
        fi
    done
    if [ -d backend/config ]; then
        for path in backend/config/* backend/config/.[!.]*; do
            [ -e "$path" ] || continue
            name=${path#backend/config/}
            case "$name" in
                .env|.env.*) continue ;;
            esac
            if [ -d "$path" ]; then
                copy_contents flower "$path" "/root_project/config/$name"
            else
                copy_contents flower "$path" /root_project/config
            fi
        done
    fi
}

recreate_env_services() {
    echo "backend/config/.env changed; recreating services that load it..."
    # --no-deps keeps db and redis running; --no-build is enough for an env-only change.
    # --no-start lets the current host source be copied in before the process boots.
    # Word splitting of ENV_SERVICES is intentional.
    # shellcheck disable=SC2086
    $COMPOSE up --force-recreate --no-start --no-deps --no-build $ENV_SERVICES
    restore_synced_source
    # shellcheck disable=SC2086
    $COMPOSE start $ENV_SERVICES
}

watch_env_file() {
    last=$(env_checksum)
    while true; do
        sleep 1
        current=$(env_checksum)
        if [ "$current" = "$last" ]; then
            continue
        fi
        # Editors often write a temp file and rename it; wait for the save to settle.
        sleep 1
        current=$(env_checksum)
        if recreate_env_services; then
            last=$current
        fi
    done
}

stop_child() {
    pid=$1
    if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
        kill "$pid" 2>/dev/null || true
        wait "$pid" 2>/dev/null || true
    fi
}

cleanup() {
    if [ "$CLEANED" -eq 1 ]; then
        return
    fi
    CLEANED=1
    stop_child "$ENV_WATCH_PID"
    stop_child "$COMPOSE_WATCH_PID"
}

trap 'cleanup; exit 0' INT TERM
trap cleanup EXIT

watch_env_file &
ENV_WATCH_PID=$!

$COMPOSE watch &
COMPOSE_WATCH_PID=$!

set +e
wait "$COMPOSE_WATCH_PID"
status=$?
set -e
cleanup
exit "$status"
