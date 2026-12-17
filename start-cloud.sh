#!/bin/sh
set -eu

cd "$(dirname "$0")"
project_root=$(pwd -P)
umask 077

public_mode=
public_ip=
background=0
service_unit=echo-eval-cloud.service
usage() {
    printf '%s\n' 'Use --https for HTTPS/WSS on the application port (default 8780). --public-https uses ACME on 80/443.'
    printf '%s\n' 'Usage: ./start-cloud.sh [--background] [--https PUBLIC_IPV4 | --local | --public-http PUBLIC_IPV4 | --public-https PUBLIC_IPV4]'
}
if [ "${1:-}" = --background ]; then
    background=1
    shift
fi
case "$#" in
    0) ;;
    1)
        case "$1" in
            --help|-h) usage; exit 0 ;;
            --local) public_mode=local ;;
            *) usage >&2; exit 2 ;;
        esac
        ;;
    2)
        [ -n "$2" ] || { usage >&2; exit 2; }
        case "$1" in
            --https) public_mode=tls ;;
            --public-http) public_mode=http ;;
            --public-https) public_mode=https ;;
            *) usage >&2; exit 2 ;;
        esac
        public_ip=$2
        ;;
    *) usage >&2; exit 2 ;;
esac

if [ "$background" = 0 ] && [ -z "${INVOCATION_ID:-}" ] && command -v systemctl >/dev/null 2>&1; then
    service_root=$(systemctl show --property=WorkingDirectory --value "$service_unit" 2>/dev/null || :)
    if [ "$service_root" = "$project_root" ]; then
        service_state=$(systemctl show --property=ActiveState --value "$service_unit" 2>/dev/null || :)
        case "$service_state" in
            active|activating|reloading|deactivating)
                printf '%s\n' 'Echo Eval is already managed by systemd. Run ./start-cloud.sh --background to redeploy it.' >&2
                exit 1
                ;;
        esac
    fi
fi

if ! python3 -c 'import sys; sys.exit(sys.version_info < (3, 9))' >/dev/null 2>&1; then
    printf '%s\n' 'Python 3.9 or newer is required. On Huawei Cloud EulerOS 2.0, install python3-pip.' >&2
    exit 1
fi

if ! node -e 'process.exit(Number(process.versions.node.split(".")[0]) < 22 ? 1 : 0)' >/dev/null 2>&1 ||
   ! command -v npm >/dev/null 2>&1; then
    node_version=v22.23.5
    case "$(uname -m)" in
        x86_64)
            node_arch=x64
            node_sha=c54118104acc524633b5abe106bbf44a53126ec8b4e5fa105cb92b5d7de8a1a1
            ;;
        aarch64)
            node_arch=arm64
            node_sha=8bd3dc69eee8f3f226315a80d7d1d4faccf217a4c8fae500168ac2e38f3bdba3
            ;;
        *)
            printf '%s\n' 'Install Node.js 22 or newer with npm for this architecture.' >&2
            exit 1
            ;;
    esac
    node_name="node-$node_version-linux-$node_arch"
    node_dir="$project_root/.runtime/$node_name"
    if [ ! -x "$node_dir/bin/node" ]; then
        mkdir -p "$project_root/.runtime"
        (
            download_dir=$(mktemp -d "$project_root/.runtime/.node-download.XXXXXX")
            trap 'rm -rf -- "$download_dir"' EXIT
            cd "$download_dir"
            archive="$node_name.tar.gz"
            curl -fsSL --retry 2 "https://nodejs.org/dist/$node_version/$archive" -o "$archive"
            printf '%s  %s\n' "$node_sha" "$archive" | sha256sum -c -
            tar -xzf "$archive"
            mv -T "$node_name" "$node_dir"
        )
    fi
    export PATH="$node_dir/bin:$PATH"
fi

if [ ! -f .env ]; then
    web_port=${ECHO_EVAL_WEB_PORT:-8780}
    origin=${ECHO_EVAL_PUBLIC_ORIGIN:-}
    if (
        set -C
        printf '%s\n' \
            'ECHO_EVAL_WEB_USER=admin' \
            'ECHO_EVAL_WEB_PASSWORD=123456' \
            "ECHO_EVAL_WEB_PORT=$web_port" \
            "ECHO_EVAL_PUBLIC_ORIGIN=$origin" > .env
    ); then
        printf '%s\n' 'Default administrator: admin / 123456'
        printf '%s\n' 'After signing in, open Device Management to register an Agent.'
    elif [ ! -f .env ]; then
        exit 1
    fi
fi

launch_config=$(node --env-file=.env scripts/cloud_launch.mjs "$public_mode" "$public_ip")
public_mode=${launch_config%%:*}
launch_config=${launch_config#*:}
port=${launch_config%%:*}
launch_config=${launch_config#*:}
public_ip=${launch_config%%:*}
launch_config=${launch_config#*:}
upstream=${launch_config%%:*}
identity=${launch_config#*:}
export ECHO_EVAL_WEB_PORT="$port" ECHO_EVAL_UPSTREAM_PORT="$upstream"

bind_host=127.0.0.1
if [ "$public_mode" = http ]; then
    bind_host=0.0.0.0
    public_origin="http://$public_ip"
    if [ "$port" != 80 ]; then
        public_origin="$public_origin:$port"
    fi
    export ECHO_EVAL_PUBLIC_ORIGIN="$public_origin"
elif [ "$public_mode" = tls ]; then
    public_origin="https://$public_ip"
    if [ "$port" != 443 ]; then
        public_origin="$public_origin:$port"
    fi
    export ECHO_EVAL_PUBLIC_ORIGIN="$public_origin"
    export ECHO_EVAL_PUBLIC_IP="$public_ip" ECHO_EVAL_CADDY_ADMIN=off
    export ECHO_EVAL_TLS_SOURCE=internal ECHO_EVAL_TLS_AUTO=disable_redirects
    if [ "$identity" = pem ]; then
        export ECHO_EVAL_TLS_SOURCE="../.runtime/https/fullchain.pem ../.runtime/https/privkey.pem"
        export ECHO_EVAL_TLS_AUTO=off
    fi
    caddyfile="$project_root/configs/Caddyfile.https"
elif [ "$public_mode" = https ]; then
    caddyfile="$project_root/configs/Caddyfile.public-ip"
    if [ "$port" = 80 ] || [ "$port" = 443 ]; then
        printf '%s\n' 'Set ECHO_EVAL_WEB_PORT to a port other than 80 or 443 for public HTTPS.' >&2
        exit 2
    fi
    export ECHO_EVAL_PUBLIC_ORIGIN="https://$public_ip"
    export ECHO_EVAL_PUBLIC_IP="$public_ip" ECHO_EVAL_WEB_PORT="$port" ECHO_EVAL_CADDY_ADMIN=off
fi

# Check the proxy before replacing a working deployment. Relative paths in
# Caddyfile.https resolve from web/, the same directory used by caddy run.
if [ "$public_mode" = tls ] || [ "$public_mode" = https ]; then
    mkdir -p "$project_root/.runtime"
    export XDG_DATA_HOME="$project_root/.runtime/caddy-data"
    if command -v caddy >/dev/null 2>&1 && caddy adapt --config "$caddyfile" --adapter caddyfile >/dev/null 2>&1; then
        caddy_bin=$(command -v caddy)
    else
        caddy_version=2.11.9
        case "$(uname -m)" in
            x86_64)
                caddy_arch=amd64
                caddy_sha=5b8cb7faf8726a2028ad96a66e54e6e81e8f361bc6175e5d22bbd997cc5177fb
                ;;
            aarch64)
                caddy_arch=arm64
                caddy_sha=5e377cff994fc9362a6fcf695c53f226cfca3a3ef85bd3a3687cf252d6310165
                ;;
            *)
                printf '%s\n' 'Install a Caddy release with ACME profile support for this architecture.' >&2
                exit 1
                ;;
        esac
        caddy_dir="$project_root/.runtime/caddy-$caddy_version-$caddy_arch"
        caddy_bin="$caddy_dir/caddy"
        if [ ! -x "$caddy_bin" ]; then
            mkdir -p "$caddy_dir"
            (
                archive="caddy_${caddy_version}_linux_${caddy_arch}.tar.gz"
                download_dir=$(mktemp -d "$caddy_dir/.download.XXXXXX")
                trap 'rm -f -- "$download_dir/$archive" "$download_dir/caddy"; rmdir -- "$download_dir"' EXIT
                cd "$download_dir"
                curl -fsSL --retry 2 --connect-timeout 15 "https://github.com/caddyserver/caddy/releases/download/v$caddy_version/$archive" -o "$archive"
                printf '%s  %s\n' "$caddy_sha" "$archive" | sha256sum -c -
                tar -xzf "$archive" caddy
                chmod 0755 caddy
                mv -f -- caddy "$caddy_bin"
            )
        fi
    fi
    (cd web && "$caddy_bin" adapt --config "$caddyfile" --adapter caddyfile --validate >/dev/null)
fi

if [ "$background" = 1 ]; then
    if ! command -v systemctl >/dev/null 2>&1 || ! command -v systemd-run >/dev/null 2>&1; then
        printf '%s\n' 'Background mode requires a Linux systemd service manager.' >&2
        exit 1
    fi
    service_state=$(systemctl show --property=LoadState --value "$service_unit")
    if [ "$service_state" != not-found ]; then
        service_root=$(systemctl show --property=WorkingDirectory --value "$service_unit")
        service_transient=$(systemctl show --property=Transient --value "$service_unit")
        if [ "$service_root" != "$project_root" ] || [ "$service_transient" != yes ]; then
            printf 'Service %s already exists outside this checkout or is managed separately.\n' "$service_unit" >&2
            exit 1
        fi
        systemctl stop "$service_unit"
        for delay in 0 1 1 1 1; do
            sleep "$delay"
            service_state=$(systemctl show --property=LoadState --value "$service_unit")
            [ "$service_state" != not-found ] || break
        done
        if [ "$service_state" != not-found ]; then
            printf 'Stopped service %s is still loaded by systemd. Retry once it has been released.\n' "$service_unit" >&2
            exit 1
        fi
    fi
    # A new deployment builds once. Restarts of this unit reuse that build.
    deployment_id="$(date +%s%N)-$$"
    case "$public_mode" in
        local) set -- --local ;;
        tls) set -- --https "$public_ip" ;;
        http|https) set -- "--public-$public_mode" "$public_ip" ;;
    esac
    systemd-run --collect --unit="$service_unit" \
        --property="WorkingDirectory=$project_root" --property=Type=exec \
        --property=Restart=always --property=RestartSec=10s \
        --property=StartLimitIntervalSec=300 --property=StartLimitBurst=3 \
        --setenv="PATH=$PATH" --setenv="ECHO_EVAL_WEB_PORT=$port" \
        --setenv="ECHO_EVAL_UPSTREAM_PORT=$upstream" --setenv="ECHO_EVAL_CLOUD_DEPLOYMENT_ID=$deployment_id" \
        -- "$project_root/start-cloud.sh" "$@"
    if [ "$public_mode" = tls ]; then
        printf 'Starting %s (Agent wss://%s).\n' "$ECHO_EVAL_PUBLIC_ORIGIN" "${ECHO_EVAL_PUBLIC_ORIGIN#https://}"
        if [ "$identity" = internal ]; then
            printf 'After startup copy only %s/.runtime/echo-eval-ca.crt to the client. Verify its SHA-256 in the service log.\n' "$project_root"
        fi
    fi
    printf 'Watch startup and exit logs with: journalctl -fu %s\n' "$service_unit"
    exit 0
fi

export ECHO_EVAL_PYTHON="$project_root/.venv/bin/python"
mkdir -p .runtime
# The shell and the new Node process share this startup lock until it listens.
exec 9>>"$project_root/.runtime/cloud-start.lock"
python3 -c '
import fcntl
import sys

try:
    fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    print("Another Echo Eval startup is in progress for this checkout.", file=sys.stderr)
    sys.exit(1)
'
mkdir -p artifacts assets/tts_library
if [ ! -x "$ECHO_EVAL_PYTHON" ]; then
    python3 -m venv .venv 9>&-
fi
if ! "$ECHO_EVAL_PYTHON" -c 'import edge_tts, openpyxl, yaml, pypinyin' >/dev/null 2>&1; then
    "$ECHO_EVAL_PYTHON" -m pip install 'edge-tts>=7.0.0' 'openpyxl>=3.1' 'PyYAML>=6.0' 'pypinyin>=0.53,<1' 9>&-
fi

if [ -f .runtime/aisf/profiles.json ] && ! "$ECHO_EVAL_PYTHON" -c 'import websocket, PIL, cryptography' >/dev/null 2>&1; then
    "$ECHO_EVAL_PYTHON" -m pip install 'websocket-client>=1.8,<2' 'Pillow>=10,<14' 'cryptography>=42,<51' 9>&-
fi

python3 "$project_root/scripts/cloud_process.py" "$project_root" stop 9>&-
check_port() {
    node -e '
    const [host, port] = process.argv.slice(1);
    const probe = require("node:net").createServer();
    probe.once("error", (error) => {
        console.error(error.code === "EADDRINUSE"
            ? `Port ${port} is still occupied. Check the service listening on ${host}:${port} or change ${process.argv[3]} in .env.`
            : `Cannot listen on ${host}:${port}: ${error.message}`);
        process.exitCode = 1;
    });
    probe.listen(Number(port), host, () => probe.close());
' -- "$1" "$2" "$3" 9>&-
}
if [ "$public_mode" = tls ]; then
    check_port "$bind_host" "$upstream" ECHO_EVAL_UPSTREAM_PORT
    check_port 0.0.0.0 "$port" ECHO_EVAL_WEB_PORT
else
    check_port "$bind_host" "$port" ECHO_EVAL_WEB_PORT
fi

cd web
deployment_id=${ECHO_EVAL_CLOUD_DEPLOYMENT_ID:-}
build_stamp="$project_root/.runtime/cloud-build-id"
if [ -n "$deployment_id" ] && [ -s .next/BUILD_ID ] &&
   [ -f "$build_stamp" ] && [ "$(cat "$build_stamp")" = "$deployment_id" ]; then
    printf '%s\n' 'Reusing the existing Echo Eval production build.'
else
    rm -f -- "$build_stamp"
    if [ ! -x node_modules/.bin/next ] || ! cmp -s package-lock.json node_modules/.echo-eval-lock.json; then
        npm ci --include=dev --no-fund --no-audit 9>&-
        cp package-lock.json node_modules/.echo-eval-lock.json
    fi
    npm run build 9>&-
    if [ -n "$deployment_id" ]; then
        printf '%s\n' "$deployment_id" > "$build_stamp"
    fi
fi

if [ "$public_mode" = http ]; then
    printf 'Public HTTP URL: %s\n' "$ECHO_EVAL_PUBLIC_ORIGIN"
    printf 'Public Agent WebSocket URL: ws://%s\n' "${ECHO_EVAL_PUBLIC_ORIGIN#http://}"
    printf '%s\n' 'Limit access to trusted source addresses because HTTP and WS are unencrypted.' >&2
fi
export ECHO_EVAL_MODE=cloud ECHO_EVAL_ROOT="$project_root" ECHO_EVAL_WEB_HOST="$bind_host" PORT="$upstream" PYTHONDONTWRITEBYTECODE=1
if [ "$public_mode" != https ] && [ "$public_mode" != tls ]; then
    export ECHO_EVAL_STARTUP_LOCK_FD=9
    exec node --env-file="$project_root/.env" cloud-server.mjs
fi

proxy_pid=
web_pid=
stop_services() {
    [ -z "$web_pid" ] || kill "$web_pid" 2>/dev/null || :
    [ -z "$proxy_pid" ] || kill "$proxy_pid" 2>/dev/null || :
    [ -z "$web_pid" ] || wait "$web_pid" 2>/dev/null || :
    [ -z "$proxy_pid" ] || wait "$proxy_pid" 2>/dev/null || :
}
trap stop_services EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP
if [ "$public_mode" = tls ]; then
    printf 'HTTPS: %s  Agent: wss://%s  Loopback: 127.0.0.1:%s\n' "$ECHO_EVAL_PUBLIC_ORIGIN" "${ECHO_EVAL_PUBLIC_ORIGIN#https://}" "$upstream"
else
    printf 'Starting public HTTPS at %s. Allow TCP 80 for certificate validation and TCP 443 for clients.\n' "$ECHO_EVAL_PUBLIC_ORIGIN"
fi
"$caddy_bin" run --config "$caddyfile" --adapter caddyfile 9>&- &
proxy_pid=$!
ECHO_EVAL_STARTUP_LOCK_FD=9 node --env-file="$project_root/.env" cloud-server.mjs &
web_pid=$!
exec 9>&-

if [ "$public_mode" = tls ] && [ "$identity" = internal ]; then
    node "$project_root/scripts/cloud_ca.mjs" "$project_root"
fi

while kill -0 "$web_pid" 2>/dev/null && kill -0 "$proxy_pid" 2>/dev/null; do
    sleep 1
done
if ! kill -0 "$proxy_pid" 2>/dev/null; then
    printf 'Caddy exited. Check the proxy and certificate logs for %s.\n' "$ECHO_EVAL_PUBLIC_ORIGIN" >&2
    exit 1
fi
wait "$web_pid"
