#!/usr/bin/env bash
# Manage the AutoWork host workspace agent around `make up` / `make down`.
#
# The agent must run before the backend container starts: when the socket
# source directory is missing, Docker creates it as root and the agent then
# refuses an owner it does not control. `start` is idempotent, `stop` only
# stops what this script started (transient unit or pidfile), and the installed
# `autowork-workspace-agent.service` unit is never touched.
#
# Configuration is read from ${AUTOWORK_ENV_FILE:-<repository>/.env}. Only
# `AUTOWORK_*` / `AGENT_SESSIONS_*` assignment lines are grepped; the file is
# never sourced and no value is ever printed.

set -euo pipefail

script_dir=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd -P)
repository_root=$(CDPATH='' cd -- "$script_dir/.." && pwd -P)
env_file=${AUTOWORK_ENV_FILE:-"$repository_root/.env"}

unit_name=autowork-host-agent                       # transient unit created by start
installed_unit=autowork-workspace-agent.service     # installed unit, never stopped here
health_url=http://localhost/health
health_timeout_seconds=20
secret_name_pattern='TOKEN|KEY|SECRET|PASSWORD|CREDENTIAL|AUTH'

dry_run=0
host_agent_enabled=1
workspace_root=
socket_dir=
python_bin=
log_level=
group_name=
group_available=0
launcher=
agent_environment=()
run_command=()
agent_pid=

usage() {
    cat <<'EOF'
Usage: scripts/host-agent.sh [--dry-run] <command>

Commands:
  ensure-env   Add the missing agent/session keys to the env file (names only)
  start        Start the host workspace agent (idempotent)
  stop         Stop only an agent started by this script
  status       Show the agent state
  logs         Show the last 50 log lines of this script's agent

Options:
  --dry-run    Print the command instead of executing it (no write, no call)
  -h, --help   Show this help

The env file is ${AUTOWORK_ENV_FILE:-<repository>/.env}; the process
environment takes precedence over it. Only AUTOWORK_* and AGENT_SESSIONS_*
assignment lines are read, and secret-named values are never displayed.
EOF
}

info() {
    printf '%s\n' "$*" >&2
}

fail() {
    printf 'ERREUR: %s\n' "$*" >&2
    exit 1
}

# Trim one level of surrounding single or double quotes, as Compose does.
strip_surrounding_quotes() {
    local value=$1
    if (( ${#value} >= 2 )); then
        case $value in
            \"*\"|\'*\') value=${value:1:${#value}-2} ;;
        esac
    fi
    printf '%s' "$value"
}

# Print NAME's value and return 0 when set in the process environment or as an
# assignment line of the env file; return 1 otherwise.
env_lookup() {
    local name=$1 raw
    if [[ -v $name ]]; then
        printf '%s' "${!name}"
        return 0
    fi
    [[ -f $env_file ]] || return 1
    raw=$(grep -m1 -E "^${name}=" -- "$env_file" || true)
    [[ -n $raw ]] || return 1
    raw=${raw#*=}
    raw=${raw%$'\r'}
    strip_surrounding_quotes "$raw"
}

# Print NAME's value, falling back to DEFAULT when NAME is unset everywhere.
env_value() {
    local value
    if value=$(env_lookup "$1"); then
        printf '%s' "$value"
    else
        printf '%s' "${2-}"
    fi
}

# Expand a leading "~/" and resolve relative paths against the repository
# root, the same base Compose uses for the socket bind mount.
expand_path() {
    local value=$1
    case $value in
        "~/"*) value="$HOME/${value#\~/}" ;;
    esac
    case $value in
        /*) printf '%s' "$value" ;;
        *) printf '%s/%s' "$repository_root" "$value" ;;
    esac
}

# Every agent session binds three AF_UNIX sockets under
# <socket-dir>/sessions/<uuid>/ipc/ (the longest is broker.sock); the kernel
# limits a socket path to 107 bytes, so the socket dir must stay short. The
# per-user runtime directory keeps the path short wherever the checkout lives.
session_socket_suffix_length=62   # /sessions/<36-char uuid>/ipc/broker.sock
af_unix_path_max=107

default_socket_dir() {
    if [[ -n ${XDG_RUNTIME_DIR:-} && -d ${XDG_RUNTIME_DIR} ]]; then
        printf '%s/autowork-workspace' "$XDG_RUNTIME_DIR"
    else
        printf '%s/var/run/workspace-agent' "$repository_root"
    fi
}

check_socket_dir_length() {
    local total=$(( ${#socket_dir} + session_socket_suffix_length ))
    (( total > af_unix_path_max )) || return 0
    local message="le répertoire socket est trop long ($total octets pour un socket de session, maximum $af_unix_path_max) : les sessions d'agent échoueraient avec secret_unavailable. Définissez AUTOWORK_WORKSPACE_SOCKET_DIR sur un chemin court (ex. \$XDG_RUNTIME_DIR/autowork-workspace)."
    if (( dry_run )); then
        info "avertissement: $message"
    else
        fail "$message"
    fi
}

load_config() {
    local enabled root socket
    enabled=$(env_value AUTOWORK_HOST_AGENT_ENABLED true)
    enabled=${enabled:-true}
    case $enabled in
        true|1|yes) host_agent_enabled=1 ;;
        false|0|no) host_agent_enabled=0 ;;
        *) fail "AUTOWORK_HOST_AGENT_ENABLED attend true/false (reçu: $enabled)" ;;
    esac

    root=$(env_value AUTOWORK_HOST_AGENT_ROOT "$HOME/work/autowork")
    root=${root:-"$HOME/work/autowork"}
    workspace_root=$(expand_path "$root")

    socket=$(env_value AUTOWORK_WORKSPACE_SOCKET_DIR "$(default_socket_dir)")
    socket=${socket:-"$(default_socket_dir)"}
    socket_dir=$(expand_path "$socket")

    python_bin=$(env_value AUTOWORK_PYTHON /usr/bin/python3.12)
    python_bin=${python_bin:-/usr/bin/python3.12}

    log_level=$(env_value AUTOWORK_HOST_AGENT_LOG_LEVEL INFO)
    log_level=${log_level:-INFO}

    group_name=$(env_value AUTOWORK_WORKSPACE_GID "")

    launcher=$(env_value AUTOWORK_HOST_AGENT_LAUNCHER auto)
    launcher=${launcher:-auto}

    pid_file="$(dirname -- "$socket_dir")/host-agent.pid"
    log_file="$(dirname -- "$socket_dir")/host-agent.log"
}

# Whitelisted variables handed to the agent; everything else in the env file is
# ignored. Defaults are only inferred from local, read-only probes.
collect_agent_environment() {
    local name value
    agent_environment=()

    if value=$(env_lookup AUTOWORK_CODEX_BINARY); then
        agent_environment+=("AUTOWORK_CODEX_BINARY=$value")
    elif value=$(command -v codex 2>/dev/null); then
        agent_environment+=("AUTOWORK_CODEX_BINARY=$value")
    fi
    if value=$(env_lookup AUTOWORK_CODEX_AUTH_FILE); then
        agent_environment+=("AUTOWORK_CODEX_AUTH_FILE=$value")
    elif [[ -f "$HOME/.codex/auth.json" ]]; then
        agent_environment+=("AUTOWORK_CODEX_AUTH_FILE=$HOME/.codex/auth.json")
    fi
    if value=$(env_lookup AUTOWORK_CLAUDE_BINARY); then
        agent_environment+=("AUTOWORK_CLAUDE_BINARY=$value")
    elif value=$(command -v claude 2>/dev/null); then
        agent_environment+=("AUTOWORK_CLAUDE_BINARY=$value")
    fi
    if value=$(env_lookup AGENT_SESSIONS_EGRESS_PROFILE_FILE); then
        agent_environment+=("AGENT_SESSIONS_EGRESS_PROFILE_FILE=$value")
    elif [[ -f "$repository_root/infra/host-agent/egress-profile.json" ]]; then
        # The session supervisor refuses an egress profile that is not a regular
        # 0600 file, and git cannot record 0600: install a private copy.
        local installed_profile
        installed_profile="$(dirname -- "$socket_dir")/egress-profile.json"
        if (( ! dry_run )); then
            install -d -m 0750 -- "$(dirname -- "$installed_profile")"
            install -m 0600 -- "$repository_root/infra/host-agent/egress-profile.json" "$installed_profile"
        fi
        agent_environment+=("AGENT_SESSIONS_EGRESS_PROFILE_FILE=$installed_profile")
    fi

    for name in \
        AUTOWORK_CODEX_DEFAULT_MODEL \
        AUTOWORK_CODEX_REASONING_EFFORT \
        AUTOWORK_CLAUDE_CREDENTIALS_FILE \
        AGENT_SESSIONS_CLI_NETWORK_MODE \
        AGENT_SESSIONS_BROKER_BACKEND_URL \
        AUTOWORK_SESSIONS_SKILLS_ROOT
    do
        if value=$(env_lookup "$name"); then
            agent_environment+=("$name=$value")
        fi
    done
}

resolve_group() {
    group_available=0
    [[ -n $group_name ]] || return 0
    if ! command -v getent >/dev/null 2>&1; then
        info "avertissement: getent introuvable; --group $group_name omis"
        return 0
    fi
    if getent group "$group_name" >/dev/null 2>&1; then
        group_available=1
    else
        info "avertissement: groupe '$group_name' introuvable (getent); --group omis"
    fi
}

resolve_launcher() {
    case $launcher in
        auto)
            if (( dry_run )); then
                launcher=systemd
            elif systemd_user_available; then
                launcher=systemd
            else
                launcher=nohup
                info "systemd --user indisponible; lancement via nohup (pidfile $pid_file)"
            fi
            ;;
        systemd)
            if (( ! dry_run )) && ! systemd_user_available; then
                fail "AUTOWORK_HOST_AGENT_LAUNCHER=systemd mais systemd --user est indisponible"
            fi
            ;;
        nohup) ;;
        *) fail "AUTOWORK_HOST_AGENT_LAUNCHER attend auto|systemd|nohup (reçu: $launcher)" ;;
    esac
}

build_run_command() {
    local pair
    run_command=()
    if [[ $launcher == systemd ]]; then
        run_command=(
            systemd-run --user
            "--unit=$unit_name"
            --collect
            "--setenv=PATH=$PATH"
            "--setenv=PYTHONPATH=$repository_root"
            "--setenv=HOME=$HOME"
        )
        if (( ${#agent_environment[@]} > 0 )); then
            for pair in "${agent_environment[@]}"; do
                run_command+=("--setenv=$pair")
            done
        fi
        run_command+=(
            "--working-directory=$repository_root"
            "$python_bin" -m sidecars.workspace_agent
            --root "$workspace_root"
            --socket-dir "$socket_dir"
            --log-level "$log_level"
        )
    else
        run_command=(env "PYTHONPATH=$repository_root")
        if (( ${#agent_environment[@]} > 0 )); then
            for pair in "${agent_environment[@]}"; do
                run_command+=("$pair")
            done
        fi
        run_command+=(
            "$python_bin" -m sidecars.workspace_agent
            --root "$workspace_root"
            --socket-dir "$socket_dir"
            --log-level "$log_level"
        )
    fi
    if (( group_available )); then
        run_command+=(--group "$group_name")
    fi
}

# Never display the value of a variable whose name looks like a credential.
redact_argument() {
    local argument=$1 name
    case $argument in
        --setenv=*)
            name=${argument#--setenv=}
            name=${name%%=*}
            if [[ $name =~ $secret_name_pattern ]]; then
                printf -- '--setenv=%s=<redacted>' "$name"
                return 0
            fi
            ;;
        [A-Za-z_][A-Za-z0-9_]*=*)
            name=${argument%%=*}
            if [[ $name =~ $secret_name_pattern ]]; then
                printf -- '%s=<redacted>' "$name"
                return 0
            fi
            ;;
    esac
    printf '%s' "$argument"
}

print_command() {
    local argument first=1
    for argument in "$@"; do
        if (( first )); then
            first=0
        else
            printf ' '
        fi
        printf '%q' "$(redact_argument "$argument")"
    done
    printf '\n'
}

systemd_user_available() {
    command -v systemd-run >/dev/null 2>&1 || return 1
    command -v systemctl >/dev/null 2>&1 || return 1
    systemctl --user show-environment >/dev/null 2>&1
}

transient_unit_active() {
    command -v systemctl >/dev/null 2>&1 || return 1
    systemctl --user is-active --quiet "$unit_name.service"
}

installed_unit_active() {
    command -v systemctl >/dev/null 2>&1 || return 1
    systemctl --user is-active --quiet "$installed_unit"
}

agent_healthy() {
    command -v curl >/dev/null 2>&1 || return 1
    curl --silent --fail --max-time 2 \
        --unix-socket "$socket_dir/workspace-agent.sock" \
        "$health_url" >/dev/null 2>&1
}

read_live_pidfile() {
    [[ -f $pid_file ]] || return 1
    local pid
    pid=$(tr -d '[:space:]' < "$pid_file")
    [[ $pid =~ ^[0-9]+$ ]] || return 1
    kill -0 "$pid" 2>/dev/null || return 1
    printf '%s' "$pid"
}

wait_for_health() {
    local deadline=$((SECONDS + health_timeout_seconds))
    while (( SECONDS < deadline )); do
        if agent_healthy; then
            return 0
        fi
        if [[ $launcher == nohup ]] && [[ -n ${agent_pid:-} ]] \
            && ! kill -0 "$agent_pid" 2>/dev/null; then
            info "le processus de l'agent s'est arrêté pendant le démarrage"
            return 1
        fi
        sleep 0.5
    done
    return 1
}

diagnose_start_failure() {
    if [[ $launcher == systemd ]]; then
        info "état de l'unité:"
        systemctl --user status --no-pager --lines=5 "$unit_name.service" >&2 2>&1 || true
        info "derniers journaux:"
        journalctl --user -u "$unit_name.service" -n 20 --no-pager >&2 2>&1 || true
    else
        info "dernières lignes de $log_file:"
        tail -n 20 -- "$log_file" >&2 2>&1 || true
    fi
}

cmd_start() {
    load_config
    if (( ! host_agent_enabled )); then
        info "agent hôte désactivé (AUTOWORK_HOST_AGENT_ENABLED=false); rien à faire"
        return 0
    fi

    check_socket_dir_length
    collect_agent_environment
    resolve_group
    resolve_launcher
    build_run_command

    if (( dry_run )); then
        info "commande qui serait lancée:"
        if [[ $launcher == systemd ]]; then
            print_command "${run_command[@]}"
        else
            print_command nohup "${run_command[@]}"
            info "(sortie redirigée vers $log_file; pid écrit dans $pid_file)"
        fi
        return 0
    fi

    [[ -x $python_bin ]] || fail "interpréteur Python introuvable ou non exécutable: $python_bin"

    if agent_healthy; then
        info "agent hôte déjà en cours d'exécution (/health OK); rien à faire"
        return 0
    fi
    if installed_unit_active; then
        info "unité installée $installed_unit active; le script ne la remplace pas"
        return 0
    fi
    if [[ $launcher == systemd ]] && transient_unit_active; then
        fail "l'unité transitoire $unit_name est active mais /health ne répond pas; lancez '$0 stop' puis réessayez"
    fi

    install -d -m 0750 -- "$socket_dir"
    if [[ ! -d $workspace_root ]]; then
        install -d -m 0700 -- "$workspace_root"
    fi

    if [[ $launcher == systemd ]]; then
        info "démarrage de l'agent hôte (systemd --user, unité $unit_name)"
        if ! "${run_command[@]}"; then
            fail "systemd-run a échoué (voir le message ci-dessus)"
        fi
    else
        info "démarrage de l'agent hôte (nohup, pidfile $pid_file)"
        nohup "${run_command[@]}" >>"$log_file" 2>&1 &
        agent_pid=$!
        printf '%s\n' "$agent_pid" > "$pid_file"
        disown "$agent_pid" 2>/dev/null || true
    fi

    if wait_for_health; then
        info "agent hôte prêt: $socket_dir/workspace-agent.sock"
        return 0
    fi
    diagnose_start_failure
    fail "l'agent hôte n'a pas répondu sur /health en ${health_timeout_seconds} s"
}

cmd_stop() {
    load_config
    if (( ! host_agent_enabled )); then
        info "agent hôte désactivé (AUTOWORK_HOST_AGENT_ENABLED=false); rien à faire"
        return 0
    fi

    if transient_unit_active; then
        if (( dry_run )); then
            info "commande qui serait lancée:"
            print_command systemctl --user stop "$unit_name.service"
            return 0
        fi
        systemctl --user stop "$unit_name.service"
        info "agent hôte arrêté (unité transitoire $unit_name)"
        return 0
    fi

    local pid
    if pid=$(read_live_pidfile); then
        if [[ -r /proc/$pid/cmdline ]] \
            && tr '\0' ' ' < "/proc/$pid/cmdline" | grep -q 'sidecars\.workspace_agent'; then
            if (( dry_run )); then
                info "commande qui serait lancée:"
                print_command kill "$pid"
                return 0
            fi
            kill "$pid" 2>/dev/null || true
            local waited=0
            while kill -0 "$pid" 2>/dev/null && (( waited < 40 )); do
                sleep 0.25
                waited=$((waited + 1))
            done
            if kill -0 "$pid" 2>/dev/null; then
                info "le processus $pid ne s'est pas arrêté après 10 s; SIGKILL"
                kill -KILL "$pid" 2>/dev/null || true
            fi
            rm -f -- "$pid_file"
            info "agent hôte arrêté (pid $pid)"
            return 0
        fi
        info "pidfile obsolète ($pid_file); suppression"
        (( dry_run )) || rm -f -- "$pid_file"
    fi

    info "aucun agent démarré par ce script; rien à faire"
}

cmd_status() {
    load_config
    if (( ! host_agent_enabled )); then
        printf 'agent hôte   : désactivé (AUTOWORK_HOST_AGENT_ENABLED=false)\n'
        return 0
    fi

    local state
    if agent_healthy; then
        state="en marche (/health OK)"
    elif transient_unit_active; then
        state="unité $unit_name active mais /health indisponible"
    elif installed_unit_active; then
        state="unité installée $installed_unit active mais /health indisponible"
    elif read_live_pidfile >/dev/null; then
        state="processus actif (pidfile) mais /health indisponible"
    else
        state="arrêté"
    fi
    printf 'agent hôte   : %s\n' "$state"
    printf 'socket       : %s\n' "$socket_dir/workspace-agent.sock"
    printf 'workspace    : %s\n' "$workspace_root"
}

cmd_logs() {
    load_config
    local load_state=
    if command -v systemctl >/dev/null 2>&1 && command -v journalctl >/dev/null 2>&1; then
        load_state=$(systemctl --user show --property=LoadState --value "$unit_name.service" \
            2>/dev/null || true)
    fi
    if [[ $load_state == loaded ]]; then
        journalctl --user -u "$unit_name.service" -n 50 --no-pager
    elif [[ -f $log_file ]]; then
        tail -n 50 -- "$log_file"
    else
        info "aucun journal pour $unit_name (ni unité transitoire, ni $log_file)"
    fi
}

generate_session_key() {
    local key
    if command -v openssl >/dev/null 2>&1; then
        key=$(openssl rand -hex 16)
    else
        key=$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n')
    fi
    if [[ ! $key =~ ^[0-9a-f]{32}$ ]]; then
        fail "impossible de générer une clé de session de 32 caractères ASCII"
    fi
    printf '%s' "$key"
}

cmd_ensure_env() {
    load_config
    if (( dry_run )); then
        info "ensure-env: vérifierait les clés manquantes dans $env_file (aucune écriture)"
        return 0
    fi

    if [[ ! -e $env_file ]]; then
        install -m 0600 /dev/null -- "$env_file"
        info "créé : $env_file (0600)"
    fi

    local -a additions=()
    local key
    if ! grep -qE '^M24_AGENT_SESSION_KEY=.+' -- "$env_file"; then
        key=$(generate_session_key)
        additions+=("M24_AGENT_SESSION_KEY=$key")
        info "ajouté : M24_AGENT_SESSION_KEY"
    fi
    if ! grep -q '^AGENT_SESSIONS_ALLOW_LOCAL_IDENTITY=' -- "$env_file"; then
        additions+=("# local single-owner use" "AGENT_SESSIONS_ALLOW_LOCAL_IDENTITY=true")
        info "ajouté : AGENT_SESSIONS_ALLOW_LOCAL_IDENTITY"
    fi
    if ! grep -qE '^AUTOWORK_WORKSPACE_SOCKET_DIR=.+' -- "$env_file"; then
        additions+=(
            "# short path: agent session sockets (AF_UNIX, 107 bytes max) live under it"
            "AUTOWORK_WORKSPACE_SOCKET_DIR=$(default_socket_dir)"
        )
        info "ajouté : AUTOWORK_WORKSPACE_SOCKET_DIR"
    fi
    if ! grep -q '^AUTOWORK_CODEX_DEFAULT_MODEL=' -- "$env_file"; then
        additions+=("AUTOWORK_CODEX_DEFAULT_MODEL=gpt-6-luna")
        info "ajouté : AUTOWORK_CODEX_DEFAULT_MODEL"
    fi
    if ! grep -q '^AUTOWORK_CODEX_REASONING_EFFORT=' -- "$env_file"; then
        additions+=("AUTOWORK_CODEX_REASONING_EFFORT=xhigh")
        info "ajouté : AUTOWORK_CODEX_REASONING_EFFORT"
    fi

    if (( ${#additions[@]} > 0 )); then
        if [[ -s $env_file ]]; then
            printf '\n' >> "$env_file"
        fi
        printf '%s\n' "${additions[@]}" >> "$env_file"
    fi
}

command_name=
for argument in "$@"; do
    case $argument in
        --dry-run) dry_run=1 ;;
        -h|--help) usage; exit 0 ;;
        ensure-env|start|stop|status|logs)
            [[ -z $command_name ]] || fail "une seule sous-commande attendue"
            command_name=$argument
            ;;
        *) fail "argument inconnu: $argument (voir --help)" ;;
    esac
done
[[ -n $command_name ]] || {
    usage >&2
    exit 2
}

case $command_name in
    ensure-env) cmd_ensure_env ;;
    start) cmd_start ;;
    stop) cmd_stop ;;
    status) cmd_status ;;
    logs) cmd_logs ;;
esac
