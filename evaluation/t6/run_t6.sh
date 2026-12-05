#!/usr/bin/env bash
# T6 – Lasttest des Decision Service mit k6 (bzw. Referenz R direkt am RGW).
#
#   t6/run_t6.sh <variante> <phase> [lauf]
#   z. B.  t6/run_t6.sh R small 1
#          t6/run_t6.sh ds1 validate 1
#          t6/run_t6.sh ds2 failover 1
#
# variante: R | ds1 | ds2 | ds3
#           R = ohne DS direkt gegen den RGW von Zone A (t6_reference.py, nur small/large);
#           ds2/ds3: DS_URL zeigt auf HAProxy, dessen Statusseite wird mitgeschrieben
# phase:    validate | small | large | failover (siehe t6_load.js)
#
# Ablauf bei Upload-Phasen: t6_-Testobjekte aufräumen -> Last -> t6_check.py (Replikation,
# Anzahl, Hashes, Policy-Log) -> wieder aufräumen (Speicher: je Zone nur 32 GiB).
#
# Umgebung (optional): DS_URL (Standard http://localhost:8000), DOCKER (docker|podman, Standard:
#   was installiert ist), DS_CONTAINER (Instanz, die bei failover gestoppt wird; Standard
#   ceph-decision-service bei ds1, sonst ceph-decision-service-1), STOP_MODE (stop|kill),
#   STOP_AT (s nach Start, Standard 60), DOWN_FOR (s, Standard 60), STAGE_SECONDS, LARGE_UPLOADS,
#   HAPROXY_STATS (Standard http://localhost:8404/stats;csv), PYTHON, NO_CLEANUP=1, NO_CHECK=1
# Zugangsdaten kommen aus ../.env bzw. ../t1/.env (DS_USER, DS_PASSWORD, S3_ACCESS_KEY, S3_SECRET_KEY).
set -euo pipefail

variant=${1:?Variante fehlt (R|ds1|ds2|ds3)}
phase=${2:?Phase fehlt (validate|small|large|failover)}
run=${3:-1}
case "$variant" in R|ds1|ds2|ds3) ;; *) echo "Unbekannte Variante '$variant' (R|ds1|ds2|ds3)" >&2; exit 1 ;; esac
case "$phase" in validate|small|large|failover) ;; *) echo "Unbekannte Phase '$phase'" >&2; exit 1 ;; esac

here=$(cd "$(dirname "$0")" && pwd)
root=$(dirname "$here")
if [[ -n "${DOCKER:-}" ]]; then
    docker=$DOCKER
elif command -v docker >/dev/null; then
    docker=docker
else
    docker=podman
fi
if [[ "$variant" == ds1 ]]; then
    container=${DS_CONTAINER:-ceph-decision-service}
else
    container=${DS_CONTAINER:-ceph-decision-service-1}
fi
stop_mode=${STOP_MODE:-stop}
stop_at=${STOP_AT:-60}
down_for=${DOWN_FOR:-60}
haproxy_stats=${HAPROXY_STATS:-http://localhost:8404/stats;csv}
python=${PYTHON:-$root/t1/.venv/bin/python}

for env_file in "$root/.env" "$root/t1/.env"; do
    if [[ -f "$env_file" ]]; then
        set -a; source "$env_file"; set +a
        break
    fi
done

if [[ "$variant" == R ]]; then
    [[ "$phase" == small || "$phase" == large ]] || { echo "Variante R nur mit small oder large" >&2; exit 1; }
else
    command -v k6 >/dev/null || { echo "k6 nicht gefunden" >&2; exit 1; }
fi
uploads=0
[[ "$phase" != validate ]] && uploads=1

# failover: Ausfallart in die Laufkennung, sonst teilen stop/kill-Läufe Präfix und Policy-Log-Einträge
if [[ "$phase" == failover && "$run" != *"$stop_mode"* ]]; then
    run="${run}${stop_mode}"
fi

mkdir -p "$here/results"
stamp=$(date +%Y%m%d-%H%M%S)
prefix="$here/results/T6_${variant}_${phase}_r${run}_${stamp}"
events="${prefix}_events.csv"
echo "zeit_ms,ereignis,detail" > "$events"
event() { echo "$(date +%s%3N),$1,$2" >> "$events"; }

cleanup() {
    # nur Objekte mit Präfix t6_ (alle Varianten und Phasen), beide Zonen, inkl. GC
    [[ "${NO_CLEANUP:-0}" == 1 ]] && return 0
    event cleanup "$1"
    PREFIX=t6_ "$root/evalkit/scripts/cleanup_ceph.sh" --yes >> "${prefix}_cleanup.log" 2>&1 \
        || echo "WARNUNG: Aufräumen fehlgeschlagen, siehe ${prefix}_cleanup.log" >&2
}

# CPU/RAM aller Container im Sekundentakt. Fortlaufend messen: "stats --no-stream" liefert bei
# podman nur den Durchschnitt seit Containerstart. Der erste Wert je Container ist ebenso ein
# solcher Durchschnitt und wird verworfen.
stats_log() {
    echo "zeit_ms,container,cpu,mem"
    local options=(--format '{{.Name}},{{.CPUPerc}},{{.MemUsage}}')
    [[ "$docker" == podman ]] && options+=(--interval 1 --no-reset)
    "$docker" stats "${options[@]}" 2>/dev/null \
        | sed -u 's/\x1b\[[0-9;]*[A-Za-z]//g' \
        | while IFS= read -r line; do
            [[ -z "$line" ]] && continue
            name=${line%%,*}
            if [[ -z "${seen[$name]:-}" ]]; then seen[$name]=1; continue; fi
            echo "$(date +%s%3N),$line"
        done
}
declare -A seen

# HAProxy: Zustand der DS-Instanzen im Sekundentakt (Spalten: zeit_ms + CSV der Statusseite)
haproxy_log() {
    curl -s --max-time 2 "$haproxy_stats" | head -1 | sed 's|^# |zeit_ms,|'
    while true; do
        now=$(date +%s%3N)
        # "|| true": ohne Treffer (z. B. curl-Timeout) würde pipefail die Schleife beenden
        curl -s --max-time 2 "$haproxy_stats" | grep '^decision_services,' | sed "s|^|$now,|" || true
        sleep 1
    done
}

background=()
# Hintergrundprozesse samt Kindern (podman stats, curl) beenden
stop_background() {
    local pid
    for pid in "${background[@]}"; do
        pkill -P "$pid" 2>/dev/null || true
        kill "$pid" 2>/dev/null || true
    done
}
trap stop_background EXIT

if [[ $uploads == 1 ]]; then
    echo "Räume t6_-Testobjekte auf ..."
    cleanup vorher
fi

if [[ "$variant" != R ]]; then
    stats_log > "${prefix}_docker_stats.csv" &
    background+=($!)
fi
if [[ "$variant" == ds2 || "$variant" == ds3 ]]; then
    haproxy_log > "${prefix}_haproxy.csv" &
    background+=($!)
fi

event start "$variant $phase lauf $run"
if [[ "$variant" == R ]]; then
    "$python" "$here/t6_reference.py" --phase "$phase" --run "$run" --result-prefix "$prefix" \
        --stage-seconds "${STAGE_SECONDS:-120}" --large-uploads "${LARGE_UPLOADS:-16}" &
else
    k6 run \
        -e PHASE="$phase" -e VARIANT="$variant" -e RUN="$run" \
        -e DS_URL="${DS_URL:-http://localhost:8000}" \
        -e DS_USER="${DS_USER:-}" -e DS_PASSWORD="${DS_PASSWORD:-}" \
        -e STAGE_SECONDS="${STAGE_SECONDS:-120}" \
        -e LARGE_UPLOADS="${LARGE_UPLOADS:-16}" \
        -e RESULT_PREFIX="$prefix" \
        --out "csv=${prefix}_raw.csv.gz" \
        "$here/t6_load.js" &
fi
load_pid=$!

if [[ "$phase" == failover ]]; then
    sleep "$stop_at"
    event "$stop_mode" "$container"
    if [[ "$stop_mode" == kill ]]; then
        "$docker" kill --signal KILL "$container" >/dev/null
    else
        "$docker" stop "$container" >/dev/null
    fi
    sleep "$down_for"
    event start_container "$container"
    "$docker" start "$container" >/dev/null
fi

status=0
wait "$load_pid" || status=$?
event ende "last exit $status"

if [[ $uploads == 1 && ! -f "${prefix}_summary.json" ]]; then
    echo "WARNUNG: keine Zusammenfassung (Last abgebrochen?), Prüfung übersprungen" >&2
elif [[ $uploads == 1 && "${NO_CHECK:-0}" != 1 ]]; then
    policy_log=(--policy-log)
    [[ "$variant" == R ]] && policy_log=()
    event check start
    (cd "$root" && "$python" "$here/t6_check.py" --prefix "t6_${variant}_${phase}_r${run}_" \
        --summary "${prefix}_summary.json" --output "${prefix}_check.csv" \
        --variant "$variant" --phase "$phase" --run "$run" --container-tool "$docker" "${policy_log[@]}") \
        || echo "WARNUNG: Prüfung auffällig, siehe ${prefix}_check.csv" >&2
    event check ende
fi
if [[ $uploads == 1 ]]; then
    echo "Räume t6_-Testobjekte auf ..."
    cleanup nachher
fi

echo "Ergebnisse: ${prefix}*"
exit "$status"
