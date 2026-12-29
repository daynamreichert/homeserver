#!/usr/bin/env bash

# Poll ntfy topic "homeserver-prompts" for new messages and submit each
# message to a headless OpenCode session. The session is instructed to upload
# a description of its work to the homelab log server and send a short summary
# back to "homeserver-notifications".
#
# Intended to run every minute from cron.
#
# Optional configuration (environment or loops/.env):
#   NTFY_URL          Base URL of the ntfy server (default: http://localhost:8080)
#   NTFY_TOPIC        Topic to watch (default: homeserver-prompts)
#   NOTIFY_TOPIC      Topic to notify (default: homeserver-notifications)
#   NTFY_TOKEN        Access token (Authorization: Bearer ...)
#   NTFY_USER         Username for basic auth
#   NTFY_PASS         Password for basic auth
#   LOG_API_URL       Homelab log API base URL (default: http://localhost:8085)
#   LOG_WRITE_TOKEN   Shared secret for log API write endpoints (X-Api-Key)
#   OPENCODE_BIN      Path to the opencode binary (default: from PATH)
#   OPENCODE_MODEL    Model ref for headless sessions
#                     (default: openrouter/~deepseek/deepseek-flash-latest)
#   OPENCODE_TIMEOUT  Maximum seconds per headless session (default: 1800)
#   FIRST_RUN_SINCE   "since" value used on first run (default: all)
#   PROMPT_ID_PREFIX  Prefix for sequential prompt IDs (default: P)

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"

# Load optional local config (gitignored)
if [[ -f "$SCRIPT_DIR/.env" ]]; then
    set -a
    # shellcheck disable=SC1091
    source "$SCRIPT_DIR/.env"
    set +a
fi

NTFY_URL="${NTFY_URL:-http://localhost:8080}"
NTFY_URL="${NTFY_URL%/}"
NTFY_TOPIC="${NTFY_TOPIC:-homeserver-prompts}"
NOTIFY_TOPIC="${NOTIFY_TOPIC:-homeserver-notifications}"
LOG_API_URL="${LOG_API_URL:-http://localhost:8085}"
LOG_API_URL="${LOG_API_URL%/}"
OPENCODE_BIN="${OPENCODE_BIN:-$(command -v opencode || true)}"
OPENCODE_BIN="${OPENCODE_BIN:-$HOME/.opencode/bin/opencode}"
OPENCODE_MODEL="${OPENCODE_MODEL:-openrouter/~deepseek/deepseek-flash-latest}"
OPENCODE_TIMEOUT="${OPENCODE_TIMEOUT:-1800}"
FIRST_RUN_SINCE="${FIRST_RUN_SINCE:-all}"
PROMPT_ID_PREFIX="${PROMPT_ID_PREFIX:-P}"

STATE_DIR="$ROOT_DIR/loops/.state"
STATE_FILE="$STATE_DIR/ntfy_prompts.state"
PROMPTS_FILE="$STATE_DIR/ntfy_prompts.prompts.json"
LOCK_FILE="$STATE_DIR/ntfy_prompts.lock"
MAX_SEEN_IDS=500

mkdir -p "$STATE_DIR"

exec 9>"$LOCK_FILE"
if ! flock -n 9; then
    exit 0
fi

log() {
    echo "[$(date -Is)] [ntfy_prompts] $*"
}

auth_args=()
if [[ -n "${NTFY_TOKEN:-}" ]]; then
    auth_args=(-H "Authorization: Bearer $NTFY_TOKEN")
elif [[ -n "${NTFY_USER:-}" ]]; then
    auth_args=(-u "$NTFY_USER:${NTFY_PASS:-}")
fi

# Load state
last_time=""
seen_ids=()
if [[ -f "$STATE_FILE" ]]; then
    first_line="$(head -n 1 "$STATE_FILE" || true)"
    last_time="${first_line%%|*}"
    if [[ "$first_line" == *"|"* ]]; then
        IFS='|' read -r -a seen_ids <<< "${first_line#*|}"
    fi
fi

write_state() {
    local new_time="$1"
    shift
    local ids=("$@")
    if (( ${#ids[@]} > MAX_SEEN_IDS )); then
        ids=("${ids[@]: -$MAX_SEEN_IDS}")
    fi
    local tmp_file
    tmp_file="$(mktemp "$STATE_DIR/ntfy_prompts.state.XXXXXX")"
    local IFS='|'
    printf '%s|%s\n' "$new_time" "${ids[*]}" > "$tmp_file"
    mv "$tmp_file" "$STATE_FILE"
}

initialize_prompts_file() {
    if [[ ! -s "$PROMPTS_FILE" ]]; then
        local tmp_file
        tmp_file="$(mktemp "$STATE_DIR/ntfy_prompts.prompts.json.XXXXXX")"
        jq -n '{next_id: 1, prompts: []}' > "$tmp_file"
        mv "$tmp_file" "$PROMPTS_FILE"
    fi
}

next_prompt_number() {
    jq -r 'if (.next_id | type) == "number" then .next_id else ((.prompts // []) | length) + 1 end' "$PROMPTS_FILE"
}

record_prompt() {
    local prompt_id="$1"
    local ntfy_id="$2"
    local time_value="$3"
    local message="$4"
    local next_id="$5"
    local tmp_file
    tmp_file="$(mktemp "$STATE_DIR/ntfy_prompts.prompts.json.XXXXXX")"
    jq --arg pid "$prompt_id" \
        --arg nid "$ntfy_id" \
        --argjson time "$time_value" \
        --arg msg "$message" \
        --argjson next "$next_id" '
        .next_id = $next
        | .prompts = ((.prompts // []) + [{
            prompt_id: $pid,
            ntfy_id: $nid,
            time: $time,
            message: $msg,
            result_ids: []
        }])
    ' "$PROMPTS_FILE" > "$tmp_file"
    mv "$tmp_file" "$PROMPTS_FILE"
}

record_prompt_results() {
    local prompt_id="$1"
    shift
    local ids=("$@")
    (( ${#ids[@]} > 0 )) || return 0
    local ids_json tmp_file
    ids_json="$(printf '%s\n' "${ids[@]}" | jq -R . | jq -s .)"
    tmp_file="$(mktemp "$STATE_DIR/ntfy_prompts.prompts.json.XXXXXX")"
    jq --arg pid "$prompt_id" --argjson ids "$ids_json" '
        .prompts = ((.prompts // []) | map(
            if .prompt_id == $pid then
                .result_ids = (((.result_ids // []) + $ids) | unique)
            else . end
        ))
    ' "$PROMPTS_FILE" > "$tmp_file"
    mv "$tmp_file" "$PROMPTS_FILE"
}

fetch_prompt_results() {
    local prompt_id="$1"
    local response ids=()
    response="$(curl -fsS -m 30 "$LOG_API_URL/api/logs?prompt_id=$prompt_id&page_size=100" 2>/dev/null || true)"
    [[ -n "$response" ]] || return 0
    mapfile -t ids < <(jq -r '.entries[]?.id // empty' <<< "$response" 2>/dev/null || true)
    if (( ${#ids[@]} > 0 )); then
        record_prompt_results "$prompt_id" "${ids[@]}"
    fi
}

send_notification() {
    curl -fsS -m 30 "${auth_args[@]}" -d "$1" \
        "$NTFY_URL/$NOTIFY_TOPIC" >/dev/null
}

build_prompt() {
    local message="$1"
    local id="$2"
    local prompt_id="$3"
    local ntfy_curl
    local log_api_auth=""
    if [[ -n "${LOG_WRITE_TOKEN:-}" ]]; then
        log_api_auth=" -H $(printf '%q' "X-Api-Key: $LOG_WRITE_TOKEN")"
    fi
    if [[ -n "${NTFY_TOKEN:-}" ]]; then
        ntfy_curl="curl -fsS -H 'Authorization: Bearer $NTFY_TOKEN' -d '<short summary>' $NTFY_URL/$NOTIFY_TOPIC"
    else
        local auth_q
        auth_q="$(printf '%q' "${NTFY_USER:-}:${NTFY_PASS:-}")"
        ntfy_curl="curl -fsS -u $auth_q -d '<short summary>' $NTFY_URL/$NOTIFY_TOPIC"
    fi

    cat <<EOF
You are an autonomous headless OpenCode session triggered by the homelab ntfy loop.
Prompt ID: $prompt_id
A message was posted to ntfy topic "$NTFY_TOPIC" (message id: $id):

$message

Complete the task described above in the repository at $ROOT_DIR. Work carefully and verify your changes.

If this prompt references a previous prompt ID (for example P3), look up that prompt's result log entries with:
  curl -fsS "$LOG_API_URL/api/logs?prompt_id=P3&page_size=100"
The prompt registry is at $PROMPTS_FILE (maps prompt IDs to ntfy message IDs and result IDs).

When you are finished you MUST perform these two actions:
1. Upload a detailed Markdown description of what you did to the homelab log server:
   curl -fsS -X POST $LOG_API_URL/api/logs$log_api_auth \\
     -H 'Content-Type: application/json' \\
     --data-binary @- <<'JSON'
   {"title":"<concise title>","badge":"<Note|Maintenance|Update|Incident|Setup|Test>","author":"opencode-loop","prompt_id":"$prompt_id","message":"<Markdown description of what was done, files changed, commands run, and results>"}
   JSON
2. Send a much smaller one- or two-sentence summary (under 300 characters) to ntfy topic "$NOTIFY_TOPIC" starting with "[$prompt_id] ":
   $ntfy_curl

Do not ask for confirmation. If the message requires no changes, still record a brief log entry and summary explaining that.
EOF
}

process_message() {
    local id="$1"
    local message="$2"
    local prompt_id="$3"
    local prompt

    log "Submitting message id=$id prompt_id=$prompt_id to headless OpenCode"
    prompt="$(build_prompt "$message" "$id" "$prompt_id")"

    if [[ ! -x "$OPENCODE_BIN" ]]; then
        log "OpenCode binary not found/executable: $OPENCODE_BIN"
        send_notification "[$prompt_id] failed ($id): OpenCode binary not found" || true
        return
    fi

    if ! (cd "$ROOT_DIR" && timeout "$OPENCODE_TIMEOUT" \
        "$OPENCODE_BIN" run --auto --model "$OPENCODE_MODEL" \
        --title "ntfy prompt $prompt_id ($id)" "$prompt"); then
        log "OpenCode run failed or timed out for message id=$id prompt_id=$prompt_id"
        send_notification "[$prompt_id] failed ($id): OpenCode run failed or timed out" || true
        fetch_prompt_results "$prompt_id" || true
        return
    fi

    fetch_prompt_results "$prompt_id" || true
    log "Finished message id=$id prompt_id=$prompt_id"
}

since="${last_time:-$FIRST_RUN_SINCE}"
initialize_prompts_file

response="$(curl -fsS -m 30 "${auth_args[@]}" \
    "$NTFY_URL/$NTFY_TOPIC/json?poll=1&since=$since")" || {
    log "Failed to poll $NTFY_URL/$NTFY_TOPIC (since=$since)"
    exit 1
}

while IFS= read -r line; do
    [[ -z "$line" ]] && continue
    [[ "$(jq -r '.event // empty' <<< "$line")" == "message" ]] || continue

    id="$(jq -r '.id // empty' <<< "$line")"
    time="$(jq -r '.time // empty' <<< "$line")"
    message="$(jq -r '.message // empty' <<< "$line")"
    [[ -n "$time" ]] || continue

    # Skip messages already processed
    already_seen=0
    for seen in "${seen_ids[@]}"; do
        if [[ "$seen" == "$id" ]]; then
            already_seen=1
            break
        fi
    done
    if [[ "$already_seen" -eq 1 ]]; then
        continue
    fi

    prompt_number="$(next_prompt_number)"
    prompt_id="${PROMPT_ID_PREFIX}${prompt_number}"

    log "New message id=$id prompt_id=$prompt_id time=$time on $NTFY_TOPIC"

    # Mark seen before running the long-lived session so a crash does not
    # re-submit the same prompt on the next cron tick. Record the prompt ID
    # mapping before running so the session can reference itself in results.
    seen_ids+=("$id")
    if [[ -z "$last_time" || "$time" -gt "$last_time" ]]; then
        last_time="$time"
    fi
    write_state "$last_time" "${seen_ids[@]}"
    record_prompt "$prompt_id" "$id" "$time" "$message" "$((prompt_number + 1))"

    process_message "$id" "$message" "$prompt_id"
done < <(printf '%s\n' "$response")
