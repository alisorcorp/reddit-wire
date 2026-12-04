#!/bin/bash

# Automatically switch to the directory where this script is located
cd "$(dirname "$0")"

# Ensure ffmpeg and other local tools are on PATH (launchd uses a minimal PATH)
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"

# --- Watchdog: hard-kill this script (and its children) after 40 minutes.
# Prevents a hung Kokoro/say/ffmpeg from blocking tomorrow's launchd run.
# Sized for stand-up mode, where the TTS step alone may take up to 25 minutes.
SCRIPT_PID=$$
( sleep 2400 && echo "[$(date '+%F %T')] WATCHDOG: run_daily.sh exceeded 40m, killing pgid $SCRIPT_PID" >&2 && kill -TERM -$SCRIPT_PID 2>/dev/null; sleep 5; kill -KILL -$SCRIPT_PID 2>/dev/null ) &
WATCHDOG_PID=$!

# --- Exit cleanup. We unload the model ONLY if THIS run loaded it (tracked via
# WE_LOADED_MODEL, set in step 0b below). If the model was already loaded when
# we started — e.g. the user loaded it in the LM Studio desktop app — we leave
# it untouched. The server itself is never torn down; it's shared.
on_exit() {
    [ -n "$WATCHDOG_PID" ] && kill "$WATCHDOG_PID" 2>/dev/null
    if [ -n "$WE_LOADED_MODEL" ] && [ -x "$LMS_BIN" ]; then
        echo "[$(date '+%F %T')] Unloading ${LLM_MODEL} (loaded by this run)..."
        "$LMS_BIN" unload "$LLM_MODEL" >> llama-server.log 2>&1 \
            && echo "[$(date '+%F %T')] ${LLM_MODEL} unloaded" \
            || echo "[$(date '+%F %T')] WARN: failed to unload ${LLM_MODEL}" >&2
    fi
}
trap on_exit EXIT

# Portable per-command timeout (macOS has no `timeout`). Usage: run_with_timeout <seconds> <cmd...>
run_with_timeout() {
    local secs=$1; shift
    perl -e 'alarm shift; exec @ARGV' "$secs" "$@"
}

echo "===== [$(date '+%F %T')] run_daily.sh start (pid $$) ====="
set -o pipefail

source .venv/bin/activate

# Robustly load .env variables
if [ -f .env ]; then
  set -a
  source .env
  set +a
fi

# --- 0. Ensure LM Studio is serving the target model (local backend only).
# LM Studio is a shared, user-managed server — typically the model is already
# loaded from the user's desktop session, in which case this whole block is
# just two cheap checks. If the server is down or the model isn't loaded, we
# bring it up via the `lms` CLI and block until ready. We never tear down the
# server or unload the model on exit; LM Studio's own TTL (set in its UI)
# governs that.
#
# LLM_SERVER=external (chip): the server is an always-on llama-server router that
# loads its own models, so we only check it is up and serving LLM_LOCAL_MODEL.
if [ "${LLM_BACKEND:-local}" = "local" ] && [ "${LLM_SERVER:-lmstudio}" = "external" ]; then
    LLM_URL="${LLM_BASE_URL:?LLM_BASE_URL must be set when LLM_SERVER=external}"
    LLM_MODEL="${LLM_LOCAL_MODEL:?LLM_LOCAL_MODEL must be set when LLM_SERVER=external}"
    AUTH_ARGS=()
    [ -n "${LLM_API_KEY:-}" ] && AUTH_ARGS=(-H "Authorization: Bearer ${LLM_API_KEY}")
    if ! curl -sS -m 10 "${AUTH_ARGS[@]}" "${LLM_URL}/v1/models" 2>/dev/null | python3 -c '
import json, sys
ids = {m.get("id") for m in json.load(sys.stdin).get("data", [])}
sys.exit(0 if sys.argv[1] in ids else 1)
' "$LLM_MODEL"; then
        echo "ERROR: LLM server at ${LLM_URL} is unreachable or does not list ${LLM_MODEL}" >&2
        exit 1
    fi
    echo "[$(date '+%F %T')] LLM server reachable at ${LLM_URL}, serving ${LLM_MODEL}"
elif [ "${LLM_BACKEND:-local}" = "local" ]; then
    LLM_URL="${LLM_BASE_URL:-http://127.0.0.1:1234}"
    LLM_MODEL="${LLM_LOCAL_MODEL:-google/gemma-4-26b-a4b-qat}"
    LMS_BIN="${LMS_BIN:-$HOME/.lmstudio/bin/lms}"

    if [ ! -x "$LMS_BIN" ]; then
        echo "ERROR: lms CLI not found or not executable at $LMS_BIN" >&2
        echo "  Install LM Studio and run 'lms bootstrap', or set LMS_BIN in .env." >&2
        exit 1
    fi

    # 0a. Ensure the LM Studio server is reachable. /v1/models is the
    # canonical liveness probe (LM Studio doesn't expose /health).
    if ! curl -sS -m 2 -o /dev/null "${LLM_URL}/v1/models" 2>/dev/null; then
        echo "[$(date '+%F %T')] LM Studio server unreachable at ${LLM_URL}, starting..."
        if ! "$LMS_BIN" server start >> llama-server.log 2>&1; then
            echo "ERROR: 'lms server start' failed. Last log lines:" >&2
            tail -20 llama-server.log >&2
            exit 1
        fi
        for _ in $(seq 1 30); do
            curl -sS -m 2 -o /dev/null "${LLM_URL}/v1/models" 2>/dev/null && break
            sleep 1
        done
        if ! curl -sS -m 2 -o /dev/null "${LLM_URL}/v1/models" 2>/dev/null; then
            echo "ERROR: LM Studio server did not become reachable within 30s" >&2
            exit 1
        fi
    fi

    # 0b. Ensure the target model is loaded. We match on `modelKey` rather
    # than `identifier` because `lms load` against an already-loaded model
    # creates a duplicate instance ("<name>:2") instead of being idempotent —
    # we have to gate the call ourselves.
    if ! "$LMS_BIN" ps --json 2>/dev/null | python3 -c '
import json, sys
target = sys.argv[1]
try:
    data = json.load(sys.stdin)
except Exception:
    sys.exit(1)
loaded = {m.get("modelKey") for m in data if m.get("type") == "llm"}
sys.exit(0 if target in loaded else 1)
' "$LLM_MODEL"; then
        echo "[$(date '+%F %T')] Model ${LLM_MODEL} not loaded, loading via lms..."
        # `lms load` blocks until ready and prints a progress bar; redirect
        # to the log so launchd output stays clean.
        if ! "$LMS_BIN" load "$LLM_MODEL" >> llama-server.log 2>&1; then
            echo "ERROR: 'lms load ${LLM_MODEL}' failed. Last log lines:" >&2
            tail -20 llama-server.log >&2
            exit 1
        fi
        # Mark that we own this model instance so on_exit unloads it. If it was
        # already loaded (else branch below), we leave WE_LOADED_MODEL unset and
        # never touch it.
        WE_LOADED_MODEL=1
        echo "[$(date '+%F %T')] Model ${LLM_MODEL} loaded"
    else
        echo "[$(date '+%F %T')] LM Studio reachable at ${LLM_URL}, ${LLM_MODEL} already loaded"
    fi
fi

# 1. Fetch Reddit Data. A failed fetch or script step must stop the run: carrying
# on would rebuild today's episode from yesterday's leftover files.
rm -f podcast_script.txt podcast_description.txt podcast_closing.txt
if ! run_with_timeout 180 python3 fetch_reddit.py; then
    echo "[$(date '+%F %T')] ERROR: fetch_reddit.py failed; no episode today" >&2
    exit 1
fi

# 2. Generate Podcast Script
# Timeout is generous because local inference (Gemma 4 26B-A4B + reasoning)
# takes ~75s on M4 Max Metal — 600s leaves ~8x headroom for thermal throttling
# or cold-start edge cases. Gemini API path typically returns in ~10-15s and
# is unaffected. chip's iGPU is about half as fast, so SUMMARIZE_TIMEOUT and
# LLM_TIMEOUT are raised in its .env.
if ! run_with_timeout "${SUMMARIZE_TIMEOUT:-600}" python3 summarize_news.py || [ ! -s podcast_script.txt ]; then
    echo "[$(date '+%F %T')] ERROR: summarize_news.py failed or wrote no script; no episode today" >&2
    exit 1
fi

# 2b. Optional stand-up rewrite (PODCAST_STYLE=standup). The news script is
# rewritten as a stand-up set. If the rewrite fails, today ships as a normal
# news episode instead.
SCRIPT_FILE="podcast_script.txt"
STYLE="news"
if [ "${PODCAST_STYLE:-news}" = "standup" ]; then
    rm -f podcast_script_standup.txt
    if run_with_timeout 600 python3 rewrite_standup.py && [ -s podcast_script_standup.txt ]; then
        SCRIPT_FILE="podcast_script_standup.txt"
        STYLE="standup"
    else
        echo "[$(date '+%F %T')] Stand-up rewrite failed, falling back to the news episode" >&2
    fi
fi
echo "Episode style: ${STYLE}"

# Date format: "March 31, 2026"
DATE_STR=$(date "+%B %d, %Y")

# Time-of-day suffix so manual runs (or additional cron entries) don't
# collide with the default 6 AM morning episode. Morning stays unadorned
# for backward compatibility with the existing episode archive.
HOUR_NUM=$((10#$(date "+%H")))
if [ $HOUR_NUM -ge 12 ] && [ $HOUR_NUM -lt 17 ]; then
    TOD_SUFFIX=" - Afternoon"
elif [ $HOUR_NUM -ge 17 ] && [ $HOUR_NUM -lt 21 ]; then
    TOD_SUFFIX=" - Evening"
elif [ $HOUR_NUM -ge 21 ] || [ $HOUR_NUM -lt 5 ]; then
    TOD_SUFFIX=" - Late Night"
else
    TOD_SUFFIX=""  # 5-11, morning default
fi
FILENAME="Reddit Wire${TOD_SUFFIX} - ${DATE_STR}"
# The archived .txt is what was actually spoken. Rewritten ("standup") episodes
# also keep the news script they were written from. Any episode whose spoken
# script swears gets an .explicit marker so the feed flags it; the rewrite
# prompt no longer invites profanity, but quoted Reddit comments can carry it.
cp "$SCRIPT_FILE" "output/${FILENAME}.txt"
if [ "$STYLE" = "standup" ]; then
    cp podcast_script.txt "output/${FILENAME}.news.txt"
fi
if grep -qiE '(^|[^a-z])(fuck[a-z]*|(bull|horse)?shit(s|ty|ting|ted)?|bitch[a-z]*|asshole[a-z]*|bastard[a-z]*|cunts?)([^a-z]|$)' "$SCRIPT_FILE"; then
    touch "output/${FILENAME}.explicit"
fi
if [ -f podcast_description.txt ]; then
    cp podcast_description.txt "output/${FILENAME}.description.txt"
fi
if [ -f podcast_closing.txt ]; then
    cp podcast_closing.txt "output/${FILENAME}.closing.txt"
fi

# 3. Generate Audio. The rewrite uses STANDUP_TTS_BACKEND ("openrouter" for
# Speechify Simba via OPENROUTER_TTS_MODEL / OPENROUTER_TTS_VOICE, "qwen3" for a
# VoiceDesign voice that changes daily, both falling back to Kokoro on their
# own; Kokoro if unset); news uses TTS_BACKEND, Kokoro by default.
if [ "$STYLE" = "standup" ]; then
    TTS_FOR_RUN="${STANDUP_TTS_BACKEND:-kokoro}"
else
    TTS_FOR_RUN="${TTS_BACKEND:-kokoro}"
fi
# Qwen3-TTS can take several full-episode attempts, so this cap is 25 min.
if run_with_timeout 1500 env TTS_BACKEND="$TTS_FOR_RUN" python3 generate_vo.py "${FILENAME}" "$SCRIPT_FILE"; then
    echo "VO generated successfully."

    # 4. Mix with stinger and music bed
    VO_MP3="output/${FILENAME}.mp3"
    STINGER="audio/Reddit_News-stinger.mp3"
    BED="audio/Reddit_News-bed.mp3"
    FINAL_MP3="output/${FILENAME} - Final.mp3"

    if [ -f "$STINGER" ] && [ -f "$BED" ]; then
        VO_DURATION=$(ffprobe -v error -show_entries format=duration -of csv=p=0 "$VO_MP3")
        # Voice/music balance. loudnorm below brings the whole episode back to -16 LUFS,
        # so these set the ratio, not the overall loudness. Was voice 1.4 / bed 1.0 until
        # 2026-12-03, when the user asked for slightly quieter voice and louder music.
        MIX_VO_GAIN="${MIX_VO_GAIN:-1.2}"
        MIX_BED_GAIN="${MIX_BED_GAIN:-1.25}"
        echo "Mixing audio (stinger + VO with music bed, voice x${MIX_VO_GAIN}, bed x${MIX_BED_GAIN})..."
        run_with_timeout 600 ffmpeg -y \
          -i "$STINGER" \
          -i "$VO_MP3" \
          -stream_loop -1 -i "$BED" \
          -filter_complex "
            [1:a]volume=${MIX_VO_GAIN},equalizer=f=120:t=q:w=1.2:g=3[vo_boosted];
            [2:a]volume=${MIX_BED_GAIN},atrim=0:${VO_DURATION},asetpts=PTS-STARTPTS[bed_trimmed];
            [vo_boosted][bed_trimmed]amix=inputs=2:duration=first:dropout_transition=3[vo_mix];
            [0:a][vo_mix]concat=n=2:v=0:a=1[premix];
            [premix]loudnorm=I=-16:TP=-1:LRA=11[out]
          " \
          -map "[out]" -b:a 192k "$FINAL_MP3"
        if [ $? -eq 0 ] && [ -f "$FINAL_MP3" ]; then
            echo "Final mix saved: $FINAL_MP3"
        else
            echo "Error: ffmpeg mix failed. Using unmixed VO instead." >&2
            FINAL_MP3="$VO_MP3"
        fi
    else
        echo "Warning: Stinger or bed not found, skipping mix."
        FINAL_MP3="$VO_MP3"
    fi

    echo "Audio briefing generated successfully: $(date)"

    # 5. Regenerate podcast RSS feed (served via Tailscale + serve.py for Apple Podcasts)
    if [ "${PODCAST_FEED_ENABLED:-false}" = "true" ]; then
        echo "Regenerating podcast feed..."
        if run_with_timeout 60 python3 generate_feed.py; then
            echo "Feed updated."
        else
            echo "Error: generate_feed.py failed or timed out." >&2
        fi
    fi
elif command -v say >/dev/null 2>&1; then
    echo "[$(date '+%F %T')] TTS failed, using macOS 'say' as fallback (capped at 5m)..."
    run_with_timeout 300 say -f "$SCRIPT_FILE" -o "output/${FILENAME}.aiff" \
        && echo "say fallback wrote output/${FILENAME}.aiff" \
        || echo "say fallback failed or timed out — no audio produced today"
else
    echo "[$(date '+%F %T')] ERROR: TTS failed and there is no 'say' fallback on this host — no audio today" >&2
    exit 1
fi

echo "===== [$(date '+%F %T')] run_daily.sh done (pid $$) ====="
