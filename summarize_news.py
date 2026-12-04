import os
import json
import re
import sys
import urllib.request
from datetime import datetime
from pathlib import Path
from dotenv import load_dotenv

# `google.genai` is imported lazily inside summarize() only when
# LLM_BACKEND != "local", so users running 100% local inference don't need
# the google-genai package installed at all.

MAX_POSTS = 30
MAX_COMMENT_CHARS = 500
MAX_CONTENT_CHARS = 1000
MAX_COMMENTS_PER_POST = 6
# Length targets. Kokoro narrates at ~152 words/minute (measured across the
# episode archive), so words are a direct proxy for runtime. The floor is set
# well below the 1700-word prompt target to flag genuine failures, not normal
# run-to-run variance. Three runs under the current prompt produced 1471, 1485,
# and 1382 words (9.5-10.2 min) — a floor of 1450 fired on ordinary spread. The
# regression this exists to catch looked like August 2026's 840-1160 words, so
# 1350 (~8.9 min) is the line that separates "too short" from "a bit short".
MIN_SCRIPT_WORDS = 1350
WORDS_PER_MINUTE = 152

# How many recent closings to load as "don't repeat these" context.
# Too few = weak variety pressure; too many = wasted tokens.
RECENT_CLOSINGS_WINDOW = 7

def trim_reddit_data(raw_json):
    """Trim reddit data to stay within reasonable token limits."""
    posts = json.loads(raw_json)
    trimmed = []
    for post in posts[:MAX_POSTS]:
        trimmed.append({
            "subreddit": post["subreddit"],
            "title": post["title"],
            "author": post["author"],
            "score": post["score"],
            "content": post.get("content", "")[:MAX_CONTENT_CHARS],
            "comments": [
                {"body": c["body"][:MAX_COMMENT_CHARS], "score": c["score"]}
                for c in post.get("comments", [])[:MAX_COMMENTS_PER_POST]
            ],
        })
    return json.dumps(trimmed, indent=2)

def check_data_freshness(filepath):
    """Warn if the data file wasn't modified today."""
    mtime = datetime.fromtimestamp(os.path.getmtime(filepath))
    if mtime.date() != datetime.now().date():
        print(f"Warning: {filepath} is from {mtime.strftime('%Y-%m-%d')}, not today. Data may be stale.")


def strip_reasoning_blocks(text: str) -> str:
    """Remove inlined chain-of-thought from a model response.

    Some backends (LM Studio, llama-server with --reasoning on, various
    open-weights models) embed the thinking trace directly in the content
    field instead of separating it into reasoning_content. If it survives
    to the script, Kokoro reads it aloud. Handles three shapes:
    - complete <think>...</think> / <thinking>...</thinking> blocks
    - a dangling close tag with no opener (server stripped the opening tag):
      everything up to and including the close tag is reasoning
    - an unclosed opening tag (truncated response): everything after it is
      reasoning
    """
    # Complete blocks, possibly several.
    text = re.sub(
        r"<think(?:ing)?>.*?</think(?:ing)?>",
        "",
        text,
        flags=re.DOTALL | re.IGNORECASE,
    )
    # Dangling close tag without an opener — drop the leading reasoning.
    text = re.sub(
        r"\A.*?</think(?:ing)?>",
        "",
        text,
        flags=re.DOTALL | re.IGNORECASE,
    )
    # Unclosed opening tag — everything after it is reasoning.
    text = re.sub(
        r"<think(?:ing)?>.*\Z",
        "",
        text,
        flags=re.DOTALL | re.IGNORECASE,
    )
    return text.strip()


# Phrases that show up in leaked reasoning traces but never in a spoken
# script. Checked against the start of the parsed script as a last line of
# defense — June 03 2026 shipped an episode that opened with the model's
# self-correction notes because nothing watched for this.
REASONING_ARTIFACTS = ("Self-Correction", "*(", "The prompt says", "<think")


# ---------------------------------------------------------------------------
# Deterministic TTS rule enforcement
#
# The prompt asks the model for these substitutions, but compliance is
# unreliable — the 4-bit QAT MLX build of Gemma 4 26B skipped "Qwen" -> "kewn"
# on every roll tested (2026-08-19), and applied localLLaMA correctly on only
# some. These are mechanical string rewrites with exactly one right answer, so
# they're enforced in code rather than left to the model. The prompt still asks
# for them (a compliant model produces better-flowing prose than a regex patch),
# but this pass guarantees the outcome.
#
# Applied to the SPOKEN SCRIPT ONLY. The episode description is normal written
# English for the podcast app UI and must not be phonetically mangled.
# ---------------------------------------------------------------------------

_ONES = [
    "zero", "one", "two", "three", "four", "five", "six", "seven", "eight",
    "nine", "ten", "eleven", "twelve", "thirteen", "fourteen", "fifteen",
    "sixteen", "seventeen", "eighteen", "nineteen",
]
_TENS = ["", "", "twenty", "thirty", "forty", "fifty", "sixty", "seventy",
         "eighty", "ninety"]


def _int_to_words(n: int):
    """Spell 0-9999 as English words. Returns None if out of range.

    Returning None (rather than raising or guessing) lets callers leave the
    original text untouched — a number read as digits is a smaller failure
    than a mangled substitution.
    """
    if n < 0 or n > 9999:
        return None
    if n < 20:
        return _ONES[n]
    if n < 100:
        return _TENS[n // 10] + ("-" + _ONES[n % 10] if n % 10 else "")
    if n < 1000:
        rest = _int_to_words(n % 100) if n % 100 else ""
        return _ONES[n // 100] + " hundred" + (" " + rest if rest else "")
    rest = _int_to_words(n % 1000) if n % 1000 else ""
    return _int_to_words(n // 1000) + " thousand" + (" " + rest if rest else "")


def _spell_decimal(whole: str, frac: str):
    """Render "4.8" as "four point eight". Returns None if unspellable."""
    w = _int_to_words(int(whole))
    if w is None:
        return None
    if frac == "0":
        f = "oh"
    elif frac.startswith("0") and len(frac) > 1:
        # "3.05" -> "three point oh five" — a leading zero is significant, so
        # spell digit by digit instead of reading it as "five".
        digits = ["oh" if c == "0" else _ONES[int(c)] for c in frac]
        f = " ".join(digits)
    else:
        f = _int_to_words(int(frac))
    if f is None:
        return None
    return f"{w} point {f}"


def _decimal_repl(m):
    out = _spell_decimal(m.group("whole"), m.group("frac"))
    return out if out is not None else m.group(0)


def _v_decimal_repl(m):
    out = _spell_decimal(m.group("whole"), m.group("frac"))
    return f"v {out}" if out is not None else m.group(0)


def _paired_number_repl(m):
    """Read a bare four-digit number in pairs, the way GPU models and years are
    said: "5090" -> "fifty ninety", "2005" -> "twenty oh five", "1900" ->
    "nineteen hundred". Round thousands stay "five thousand"."""
    n = int(m.group(0))
    hi, lo = divmod(n, 100)
    if lo == 0:
        return _int_to_words(n) if hi % 10 == 0 else f"{_int_to_words(hi)} hundred"
    if lo < 10:
        return f"{_int_to_words(hi)} oh {_int_to_words(lo)}"
    return f"{_int_to_words(hi)} {_int_to_words(lo)}"


def _comma_number_repl(m):
    """A comma marks a quantity, so "5,090" is read in full: "five thousand
    ninety". Past 9,999 the original is kept for the TTS to read."""
    out = _int_to_words(int(m.group(0).replace(",", "")))
    return out if out is not None else m.group(0)


def _prefixed_decimal_repl(m):
    """Render "M3.1" as "M-three-point-one". Kokoro reads the raw form as
    "M-three, one", dropping the point."""
    out = _spell_decimal(m.group("whole"), m.group("frac"))
    if out is None:
        return m.group(0)
    return f"{m.group('prefix')}-{out.replace(' ', '-')}"


# (pattern, replacement, label). Order matters: letter-prefixed versions run
# first so "Qwen3.5" becomes "Qwen-three-point-five" and the Qwen rule can then
# see a word boundary; VRAM must resolve before the bare-RAM rule, and the
# v-prefixed decimal before the general decimal.
TTS_SUBSTITUTIONS = [
    # Model versions glued to a letter prefix: "M3.1" -> "M-three-point-one".
    # "v3.0" is excluded here because the v-prefixed rule below owns it.
    (r"\b(?![vV]\d)(?P<prefix>[A-Za-z]+)(?P<whole>\d+)\.(?P<frac>\d+)(?!\d|\.\d)",
     _prefixed_decimal_repl, "letter-prefixed decimal spelled out"),
    # Phonetic spellings. Both the raw form and the older prompt-mandated
    # form are normalized, so a script written to the previous rule still
    # lands on the current pronunciation.
    (r"\b[Ll]ocal[\s-]?LLaMA\b", "local lahma", "localLLaMA -> local lahma"),
    (r"\bLocal-Lama\b", "local lahma", "Local-Lama -> local lahma"),
    # Matches Qwen/qwen/Kwen/kewn but not an already-correct "kwen", so the
    # log doesn't report a no-op substitution.
    (r"\b(?:[Qq]wen|Kwen|[Kk]ewn)\b", "kwen", "Qwen -> kwen"),
    (r"\bllama\.cpp\b", "lahma dot CPP", "llama.cpp -> lahma dot CPP"),
    (r"\bVRAM\b", "V-ram", "VRAM -> V-ram"),
    (r"\bRAM\b", "ram", "RAM -> ram"),
    (r"\bCUDA\b", "cooda", "CUDA -> cooda"),
    (r"\bClaude Cowork\b", "Claude Co-work", "Claude Cowork -> Claude Co-work"),
    # Letter-by-letter spellings the TTS reads as "A dash I". Only the
    # unambiguous punctuated forms are rewritten — a spaced "A. I" is left
    # alone because it collides with ordinary sentence punctuation
    # ("...option A. I think..."), and a false rewrite is worse than a miss.
    (r"\bA-I\b", "AI", "A-I -> AI"),
    (r"\bA\.I\.", "AI", "A.I. -> AI"),
    (r"\bC-L-I\b", "CLI", "C-L-I -> CLI"),
    # Version/model decimals: "v3.0" -> "v three point oh", "4.8" -> "four
    # point eight". The lookbehind keeps the general rule off anything already
    # glued to a word character, so the v-prefixed rule owns those.
    (r"\bv(?P<whole>\d+)\.(?P<frac>\d+)(?!\d|\.\d)", _v_decimal_repl, "v-prefixed decimal spelled out"),
    (r"(?<![\w.])(?P<whole>\d+)\.(?P<frac>\d+)(?!\d|\.\d)", _decimal_repl, "decimal spelled out"),
    # Bare four-digit numbers are read in pairs ("RTX 5090" -> "fifty
    # ninety"); comma-grouped ones as a quantity ("5,090" -> "five thousand
    # ninety"). These run after the decimal rules, which own "5090.5". Money,
    # clock times, and numbers glued to letters are left alone.
    (r"(?<![\w.:$])(?<!\d,)[1-9]\d{3}(?!\w|[.,]\d)", _paired_number_repl, "four-digit number read in pairs"),
    (r"(?<![\w.:$])(?<!\d,)\d{1,3}(?:,\d{3})+(?!\w|[.,]\d)", _comma_number_repl, "comma-grouped number spelled out"),
    # Stray markdown emphasis — the TTS reads asterisks aloud.
    (r"\*{1,3}(?=\S)", "", "stripped markdown asterisks"),
    (r"(?<=\S)\*{1,3}", "", "stripped markdown asterisks"),
]

# Rules a regex cannot safely repair — replacing them needs a judgement call
# about meaning, so they are surfaced as warnings for a human instead.
BANNED_WORDS = ("massive",)
# A bare case-insensitive "am" would flag every "I am", so lowercase forms only
# count after a clock time; uppercase and dotted forms count anywhere.
CLOCK_PATTERN = (
    r"\b\d{1,2}(?::\d{2})?\s*[AaPp]\.?[Mm]\.?(?!\w)"
    r"|\b(?:AM|PM|[AaPp]\.[Mm]\.)(?!\w)"
)


def enforce_tts_rules(text: str):
    """Apply the mechanical TTS substitutions. Returns (text, applied_labels)."""
    applied = []
    for pattern, repl, label in TTS_SUBSTITUTIONS:
        text, n = re.subn(pattern, repl, text)
        if n:
            applied.append(f"{label} ({n}x)")
    return text, applied


def find_unfixable_violations(text: str):
    """Report rule breaks that need a human or a re-roll, not a substitution."""
    problems = []
    for word in BANNED_WORDS:
        n = len(re.findall(rf"\b{word}\b", text, flags=re.IGNORECASE))
        if n:
            problems.append(f'banned word "{word}" appears {n}x')
    n = len(re.findall(CLOCK_PATTERN, text))
    if n:
        problems.append(f"AM/PM notation appears {n}x (TTS reads it letter-by-letter)")
    return problems


def generate_via_local_llm(prompt: str) -> str:
    """POST the prompt to a local llama-server OpenAI-compatible endpoint.

    This is the default backend (LLM_BACKEND=local). Talks to a llama.cpp
    `llama-server` — expected model is Gemma 4 26B-A4B-it (MoE, 4B active)
    with reasoning enabled. Gemini remains available via LLM_BACKEND=gemini.
    """
    base_url = os.getenv("LLM_BASE_URL", "http://127.0.0.1:8081").rstrip("/")
    model = os.getenv("LLM_LOCAL_MODEL", "local-model")
    # max_tokens budget = reasoning/thinking trace + script + description +
    # closing + markers. At the 1700-2000 word target the script alone is
    # ~2.3-2.7k tokens, and Gemma 4's reasoning trace is unpredictable
    # (seen 1k-2.5k), so 12288 keeps comfortable headroom. This is a cap,
    # not an allocation — unused budget costs nothing. Truncating mid-script
    # is a silent failure mode that breaks the downstream marker parser.
    request = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.7,
        "top_p": 0.9,
        "max_tokens": 12288,
        "stream": False,
    }
    # LM Studio caps Gemma's thinking with a reasoning budget; chip's llama-server
    # doesn't, and Gemma thought through all 12288 tokens there without writing a
    # script (2026-12-03). LLM_ENABLE_THINKING=false turns thinking off.
    if os.getenv("LLM_ENABLE_THINKING", "").strip().lower() in ("0", "false", "no", "off"):
        request["chat_template_kwargs"] = {"enable_thinking": False}
    body = json.dumps(request).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    # chip's llama-server requires a key; LM Studio on the Mac doesn't.
    if api_key := os.getenv("LLM_API_KEY", "").strip():
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(
        f"{base_url}/v1/chat/completions",
        data=body,
        headers=headers,
        method="POST",
    )
    # chip's iGPU generates at roughly half the M4 Max's speed, so the timeout is
    # configurable (run_daily.sh's SUMMARIZE_TIMEOUT must be at least this).
    timeout = int(os.getenv("LLM_TIMEOUT", "600"))
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    # Use only `content`. Servers that separate thinking into
    # `reasoning_content` (LM Studio, llama-server with --reasoning) put the
    # answer in `content` — the reasoning field is intentionally ignored.
    message = payload["choices"][0]["message"]
    content = message.get("content")
    if not content or not content.strip():
        raise RuntimeError(
            "Local LLM returned an empty content field"
            + (" (response was entirely reasoning_content — the model likely"
               " ran out of tokens mid-think)" if message.get("reasoning_content") else "")
        )
    return content


def load_recent_closings(output_dir: Path, limit: int) -> list[str]:
    """Return the most recent N episode closings, newest first.

    Used to give Gemini explicit 'don't repeat any of these' context so the
    daily closing genuinely varies instead of relying on Gemini's non-existent
    memory of yesterday's output.
    """
    if not output_dir.exists():
        return []
    closing_files = sorted(
        output_dir.glob("Reddit *.closing.txt"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    closings: list[str] = []
    for p in closing_files[:limit]:
        try:
            text = p.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            continue
        if text:
            closings.append(text)
    return closings

def summarize():
    load_dotenv()
    api_key = os.getenv("GOOGLE_API_KEY")
    model_name = os.getenv("GEMINI_MODEL", "gemini-3-flash-preview")

    def get_date_with_ordinal():
        d = datetime.now()
        day = d.day
        if 11 <= day <= 13:
            suffix = 'th'
        else:
            suffix = {1: 'st', 2: 'nd', 3: 'rd'}.get(day % 10, 'th')
        return d.strftime(f"%A, %B {day}{suffix}, %Y")

    def get_time_of_day():
        """Return (hour_24, label) for the current local time.

        Labels are used to steer the intro greeting — Gemini picks the
        specific wording ('Good morning', 'Good evening', etc.) based on
        the label, so manual runs at off-hours don't open with a stale
        'Good morning' at 10pm.
        """
        hour = datetime.now().hour
        if 5 <= hour < 12:
            return hour, "morning"
        if 12 <= hour < 17:
            return hour, "afternoon"
        if 17 <= hour < 21:
            return hour, "evening"
        return hour, "late night"

    today_str = get_date_with_ordinal()
    current_hour, time_of_day = get_time_of_day()

    backend = os.getenv("LLM_BACKEND", "local").lower()
    client = None
    if backend != "local":
        # Lazy import so a 100%-local setup doesn't require google-genai.
        try:
            from google import genai
        except ImportError:
            print(
                "Error: LLM_BACKEND=gemini but the google-genai package is not installed.\n"
                "  Install it with:  pip install google-genai\n"
                "  Or set LLM_BACKEND=local to use llama-server."
            )
            return
        if not api_key:
            print("Error: GOOGLE_API_KEY not found in .env. Get one at https://aistudio.google.com/")
            return
        client = genai.Client(api_key=api_key)

    try:
        with open('reddit_today.json', 'r') as f:
            raw_json = f.read()
        with open('podcast-persona.md', 'r') as f:
            persona = f.read()
    except FileNotFoundError as e:
        print(f"Error: Missing input file - {e}")
        return

    check_data_freshness('reddit_today.json')
    reddit_data = trim_reddit_data(raw_json)

    # Load the last N closings so Gemini can actually vary the sign-off
    # instead of being asked to "not repeat yesterday" without any memory of it.
    recent_closings = load_recent_closings(Path("output"), RECENT_CLOSINGS_WINDOW)
    if recent_closings:
        recent_closings_block = (
            "\n\n    RECENT CLOSINGS YOU'VE ALREADY USED (each one is from a previous episode — "
            "do NOT repeat any of their ideas, framings, callbacks, metaphors, structures, or rhetorical moves; "
            "the new closing must feel genuinely different from all of them):\n\n"
            + "\n\n---\n\n".join(recent_closings)
            + "\n\n---\n"
        )
    else:
        recent_closings_block = ""

    prompt = f"""
    TODAY'S DATE: {today_str}
    CURRENT LOCAL TIME: {current_hour:02d}:00 ({time_of_day})

    Read the following Reddit data and podcast persona.
    Write a conversational 1700-2000 word podcast script in the style of Apple News Today,
    followed by a short episode description for the podcast app and a clean copy of the
    closing for archival.

    OUTPUT FORMAT (exactly):
    1. The podcast script (1700-2000 words, TTS-optimized per rules below). The script must
       end with the creative closing described in the persona.
    2. On its own line, exactly this marker: ~~~EPISODE_DESCRIPTION~~~
    3. A 2-3 sentence episode description (plain prose, max ~400 characters) highlighting
       the top stories covered. The description is plain text for a podcast app UI — it is
       NOT read by TTS, so it does not need phonetic spellings or contractions.
    4. On its own line, exactly this marker: ~~~EPISODE_CLOSING~~~
    5. A verbatim copy of the closing passage from the end of the script (just the closing,
       nothing before it). This archival copy is saved so future episodes can avoid repeating it.{recent_closings_block}

    SCRIPT RULES (apply to part 1 only):
    - LENGTH IS A HARD REQUIREMENT. The script must be 1700-2000 words. Anything under 1700
      words is a failed script. Narration runs at ~150 words per minute and the target
      episode is 10-12 minutes, so the word count is what determines whether the episode is
      the right length. Before you finish, check that you actually hit the range.
    - To reach that length, structure the script as 8 to 10 distinct stories, in thematic
      groups, giving each story 2 to 3 full paragraphs: what happened (with the specific
      numbers, model names, and details from the post), what the top commenters actually
      said about it, and why it matters or how it connects to another story. That works out
      to roughly 20 to 24 paragraphs including the intro and the closing.
    - Reach the length through breadth and depth, NEVER through padding. Do not restate a
      point you already made, do not inflate transitions, do not add hedging commentary, and
      do not summarize the episode back to the listener mid-script. If you are running short,
      cover another story from the data or go deeper into the comment reaction on one you
      already have — there is far more material in the Reddit data than you need.
    - This script is for a Text-to-Speech (TTS) engine. It will read EVERYTHING literally.
    - NEVER put pronunciation guides in parentheses (e.g., NO "LLM (L-L-M)").
    - If a term or username is hard to pronounce, use ONLY the phonetic version that sounds natural when spoken.
    - DO NOT include both the original spelling and the pronunciation. Choose one.
    - Use TODAY'S DATE ({today_str}) in your opening line. Do not use the example date from the persona.
    - Open with a warm, natural greeting that matches the CURRENT LOCAL TIME ({time_of_day}). Do NOT default to a morning greeting if it is not morning — pick wording that genuinely fits the current time of day. If it is late night, acknowledge the unusual hour with a greeting that sounds right for that time, not a recycled morning template.
    - Write "AI" as "AI" — a single two-letter word. NEVER write it as "A-I", "A.I.", "A I", or any hyphenated/spaced/punctuated variant. The TTS engine reads "AI" as "ay-eye" correctly on its own; any hyphen or punctuation between the letters makes it read as letter-by-letter spelling ("A dash I"), which sounds wrong. Same rule applies to "CLI" — write it as "CLI", not "C-L-I" — or replace it with "command-line tool" if the context allows.
    - Always write "localLLaMA" as "local lahma".
    - Always write "Qwen" as "kwen".
    - Always write "llama.cpp" as "lahma dot CPP".
    - Spell out ANY decimal number as "point", not just model names (e.g., "3.5" becomes "three point five", "4.8" becomes "four point eight", "2.0" becomes "two point oh", "v3.0" becomes "v three point oh").
    - ALWAYS use contractions in place of formal phrasing (e.g., "it's" not "it is", "don't" not "do not", "we're" not "we are", "that's" not "that is"). The script should sound natural and spoken.
    - Always write "RAM" as "ram" (lowercase, pronounced as a word, not spelled out).
    - Always write "CUDA" as "cooda" (phonetic spelling for TTS).
    - Always write "Claude Cowork" as "Claude Co-work" (hyphenated, so TTS pronounces it "co-work", not "cow-ork").
    - NEVER write "AM", "PM", "a.m.", or "p.m." anywhere in the script. The TTS engine reads them letter-by-letter with pauses ("P. M.") which sounds robotic. Use natural spoken phrasing instead: "in the morning", "in the afternoon", "in the evening", "at night", "tonight", "this morning", "o'clock at night", etc. For example, ten at night should be written as "ten o'clock at night" or "ten in the evening", not "10 PM".
    - The word "massive" is BANNED from the entire script. Zero occurrences. Past episodes overused it to the point of self-parody. Wherever you reach for "massive", pick a more specific word (or cut the intensifier entirely — "a 26-billion-parameter model" needs no adjective).
    - "Vibe coding" is not a new or novel concept — it is an established, widely
      practiced way of working that has been around for years and simply acquired a
      catchy name. If the Reddit data discusses it, treat it as familiar ground: cover
      what is actually new in the specific post (the scale, the outcome, the failure, the
      person's take), not the existence of the practice itself. Never introduce it as an
      emerging trend, a new phenomenon, a recent development, or something the industry
      is just discovering.
    - Do not open with a generic claim about how big the news day is ("a huge day in tech", "a busy morning in AI"). Vary the opening hook's structure from episode to episode: lead with the single most interesting concrete story, a sharp contrast between two stories, a surprising detail, or a question.

    DESCRIPTION RULES (apply to part 3 only):
    - Normal written English. Proper capitalization of model names, terms, and companies.
    - No phonetic spellings, no "point" for decimals, no special TTS formatting.
    - Focus on the top 1-2 stories. Don't quote the script verbatim.
    - Keep it under ~400 characters.

    START IMMEDIATELY with the host's first line of the script.
    NO 'I will read...' statements.

    PERSONA:
    {persona}

    REDDIT DATA:
    {reddit_data}
    """

    if backend == "local":
        local_model_label = os.getenv("LLM_LOCAL_MODEL", "llama-server")
        print(f"Generating podcast script via local llama-server ({local_model_label})...")
    else:
        print(f"Generating podcast script via Gemini API (Model: {model_name})...")
    if recent_closings:
        print(f"  (providing {len(recent_closings)} recent closings as 'don't repeat' context)")
    try:
        if backend == "local":
            raw_text = generate_via_local_llm(prompt)
        else:
            response = client.models.generate_content(
                model=model_name,
                contents=prompt
            )
            raw_text = response.text

        # Strip any inlined reasoning/thinking trace before parsing — if it
        # reaches the script, the TTS reads the model's chain-of-thought on air.
        raw_text = strip_reasoning_blocks(raw_text)

        # Parse the three-part response: script, description, closing.
        desc_marker = "~~~EPISODE_DESCRIPTION~~~"
        closing_marker = "~~~EPISODE_CLOSING~~~"

        # Some models (notably Gemma) rewrite the tilde markers as markdown
        # emphasis (`***EPISODE_DESCRIPTION***`, `**EPISODE_CLOSING**`, etc.).
        # Normalize any 2-4 `*` or `~` delimiter variant back to the canonical
        # tilde form so the split below works regardless of backend quirks.
        raw_text = re.sub(r"[*~]{2,4}\s*EPISODE_DESCRIPTION\s*[*~]{2,4}", desc_marker, raw_text)
        raw_text = re.sub(r"[*~]{2,4}\s*EPISODE_CLOSING\s*[*~]{2,4}", closing_marker, raw_text)

        if desc_marker in raw_text:
            script_part, rest = raw_text.split(desc_marker, 1)
        else:
            print("Warning: description marker not found. Falling back to script-only.")
            script_part = raw_text
            rest = ""

        if closing_marker in rest:
            description_part, closing_part = rest.split(closing_marker, 1)
        else:
            description_part = rest
            closing_part = ""

        lines = script_part.split('\n')
        cleaned_lines = [
            line for line in lines
            if not any(line.strip().startswith(p) for p in ["I will read", "I'll read", "Reading"])
        ]
        final_script = '\n'.join(cleaned_lines).strip()
        final_description = description_part.strip()
        final_closing = closing_part.strip()

        # Last line of defense: if the script still opens with reasoning
        # artifacts, shout to stderr so output.log shows the failure instead
        # of silently shipping a broken episode.
        script_head = final_script[:200]
        leaked = [a for a in REASONING_ARTIFACTS if a in script_head]
        if leaked:
            print(
                "!!! WARNING: podcast script appears to start with a leaked "
                f"reasoning trace (matched {leaked} in the first 200 chars). "
                "The episode will read the model's chain-of-thought aloud — "
                "inspect podcast_script.txt before publishing.",
                file=sys.stderr,
            )

        # Enforce the mechanical TTS rules the model is unreliable about.
        # Script only — the description is written English for the app UI.
        final_script, applied = enforce_tts_rules(final_script)
        if applied:
            print("TTS rules enforced: " + "; ".join(applied))

        # Rules regex can't safely repair — surface them rather than guess.
        violations = find_unfixable_violations(final_script)
        for v in violations:
            print(f"!!! WARNING: {v}", file=sys.stderr)

        # Narration measures at ~152 wpm, so word count is a direct proxy for
        # runtime. Warn loudly on an undershoot — every August 2026 episode
        # landed 840-1160 words against a 1200-word floor and nothing flagged it.
        word_count = len(final_script.split())
        est_minutes = word_count / WORDS_PER_MINUTE
        print(f"Script length: {word_count} words (~{est_minutes:.1f} min narrated)")
        if word_count < MIN_SCRIPT_WORDS:
            print(
                f"!!! WARNING: script is {word_count} words, below the "
                f"{MIN_SCRIPT_WORDS}-word floor (~{est_minutes:.1f} min vs the "
                f"~10 min target). The model undershot the length instruction.",
                file=sys.stderr,
            )

        with open('podcast_script.txt', 'w') as f:
            f.write(final_script)
        print("Successfully generated podcast_script.txt")

        if final_description:
            with open('podcast_description.txt', 'w') as f:
                f.write(final_description)
            print("Successfully generated podcast_description.txt")

        if final_closing:
            with open('podcast_closing.txt', 'w') as f:
                f.write(final_closing)
            print("Successfully generated podcast_closing.txt")
    except Exception as e:
        print(f"Error during generation: {e}")

if __name__ == "__main__":
    summarize()
