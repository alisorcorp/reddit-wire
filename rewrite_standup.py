"""Rewrite the day's news script in a conversational host voice (optionally witty).

Still called "standup" in file and env names for history; the prompt is no
longer a comedy set (changed 2026-11-12).

Reads podcast_script.txt (plus reddit_today.json for real commenter quotes),
writes podcast_script_standup.txt. STANDUP_LLM_BACKEND picks the writer: local
(follows LLM_BACKEND by default), gemini (STANDUP_GEMINI_MODEL), or openrouter
(STANDUP_OPENROUTER_MODEL, needs OPENROUTER_API_KEY). Run after summarize_news.py:

    python rewrite_standup.py
    TTS_BACKEND=qwen3 python generate_vo.py "<name>" podcast_script_standup.txt
"""
import json
import os
import sys
import urllib.error
import urllib.request
from dotenv import load_dotenv

from summarize_news import (
    WORDS_PER_MINUTE,
    enforce_tts_rules,
    find_unfixable_violations,
    generate_via_local_llm,
    strip_reasoning_blocks,
    trim_reddit_data,
)

SOURCE_PATH = "podcast_script.txt"
OUTPUT_PATH = "podcast_script_standup.txt"
# Comic delivery measured ~110-165 wpm in the first Qwen3-TTS test, well below
# Kokoro's 152 average once the beats are in, so a same-length rewrite already
# runs a little longer than the news version.
LENGTH_TOLERANCE = 0.10

# Optional sensibility (STANDUP_PERSONA="<comedian>"). Style only: the
# show is not by that person, so the script must never claim to be them or put
# invented biography in their mouth.
PERSONA_BLOCK = """
Write it with the sensibility of {persona}: their rhythm and attitude, and the angle
they'd take on a story. Channel the style
without impersonating the person. Never say the host is {persona}, never use their name,
and never invent biographical details, family members, or stories about them. Don't reuse
their actual jokes or catchphrases. Where their style conflicts with the register rules
below, follow their style.
"""

PROMPT = """Today's episode of Reddit Wire, a daily AI news podcast, is below as a straight news
script. Rewrite it as the host would actually say it: a sharp, conversational person who
reads AI Reddit every morning and is telling you what happened.

THIS SCRIPT WILL BE SPOKEN ALOUD, NOT READ. A text-to-speech voice delivers it. Nobody will
ever see the text. The listener hears each line once, in real time, and can't go back.
Write for the ear, not the page.
{persona_block}
This is a new piece of writing, not a light edit. Keep the source's facts and rewrite its
sentences so they sound like someone talking. For each story, lead with what matters or
what's interesting about it, then let the details follow.

Be witty where it comes naturally: a dry aside, a good real comment, an understatement.
It's optional. Don't force a joke into every story, and never at the cost of clarity.

Here's the register, on an invented story. Don't reuse any of it:

  News version: OpenAI's new model scored 92 percent on a major coding benchmark.
  Commenters pointed out that the benchmark's answers leaked online in March.

  Spoken version: OpenAI has a new model, and it scored ninety-two percent on the big
  coding benchmark. That's a great number. The catch, as commenters were quick to point
  out, is that the answers to that benchmark have been online since March.

Writing for the ear:
- Short sentences, one idea each. Stacked clauses lose a listener.
- Use punctuation to pace the voice. That's all it has to go on.
- Contractions everywhere: it's, I'm, we're, don't, that's, they've.
- Talk to the listener with "you", "we", and "I". Asides are fine.
- Callbacks to an earlier story are good. Restating a point you already made isn't.

Content rules:
- Every fact, number, model name, company, and quote must stay true to the source. Never
  invent a fact, a statistic, a quote, or a Reddit comment. Anything a listener could take
  as a real claim has to be true.
- The Reddit data below is there for checking details and for real comments. Commenters
  are often sharper than the news, so pull the best real comment for a story when it beats
  what the source quotes. Don't add stories the source doesn't cover.
- If you poke fun, aim at companies, hype cycles, benchmarks, pricing, and the industry.
  Don't mock commenters as people.
- Never use the contrast reframe, anywhere in the script. That's any line built as "it's
  not X, it's Y", "less X and more Y", "less X than Y", "that's not X, that's Y", "Not X.
  Y.", or the reverse, "that's X, not Y" / "X, not Y". It's badly overused. Just say what
  the thing is.
- Frame uncertain material once, in passing, with the attribution: "the rumor is", "one
  commenter thinks", "the poster argues". Don't follow it with a separate disclaimer
  sentence. One clear attribution is enough, and repeated caveats make the host sound
  nervous.
- No "folks", no "buckle up", no "let's dive in", and never tell the listener something is
  funny or wild.
- Vibe coding isn't new. It's been standard practice for years and only recently got a
  name. Never present it as an emerging trend.
- The listener should come away knowing what happened in every story the source covers.
  You can reorder stories when it makes a better run.

Structure:
- Open with a greeting that keeps the date and time of day from the source's first line,
  then get into it. Skip any "I'm your host" introduction.
- One story per paragraph, with a blank line between paragraphs. Keep every paragraph
  under 150 words.
- Length: {target_low}-{target_high} words. The source is {source_words} words.
- End on a short closing thought about the day's news, in your own words.
- Then sign off in its own short final paragraph. Something like "That's all for today.
  Have a good one," in your own words and different every day. One or two short sentences,
  casual, and matched to the time of day in the source's opening.

Text-to-speech formatting. The voice reads everything literally:
- Plain text only. No markdown, no asterisks, no headings, no stage directions, no brackets,
  no sound cues.
- Keep the phonetic spellings the source already uses: "local lahma", "kwen", "lahma dot
  CPP", "V-ram", "cooda", decimals spelled out with "point". Don't correct them, and don't
  invent new phonetic spellings for names the source writes normally.
- Write AI as "AI". Never write AM or PM; say "in the morning", "at night", and so on.
- Never use the word "massive".

Before you finish, check every quote and every "a commenter said" or "Reddit wanted" line
against the source and the Reddit data. If you can't find it there, cut it.

Output only the finished script. No title, no preamble, no notes after it.

SOURCE SCRIPT:
{source}

REDDIT DATA (for checking details and finding real comments):
{reddit_data}
"""


def generate_via_openrouter(prompt: str) -> str:
    api_key = os.getenv("OPENROUTER_API_KEY")
    if not api_key:
        sys.exit("Error: OPENROUTER_API_KEY not found in .env")
    model = os.getenv("STANDUP_OPENROUTER_MODEL", "x-ai/grok-4.3")
    print(f"Rewriting via OpenRouter ({model})...")
    body = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        # Reasoning tokens count against this cap, and Pro-tier models think long.
        "max_tokens": 32768,
    }).encode("utf-8")
    req = urllib.request.Request(
        "https://openrouter.ai/api/v1/chat/completions",
        data=body,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
            "X-Title": "Reddit Wire",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=1200) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        sys.exit(f"Error: OpenRouter returned HTTP {e.code}: {e.read().decode('utf-8', 'replace')[:500]}")
    if "error" in payload:
        sys.exit(f"Error: OpenRouter: {payload['error']}")
    # Reasoning models return their trace in a separate field; only the
    # answer in `content` goes to TTS.
    return payload["choices"][0]["message"].get("content") or ""


def generate(prompt: str) -> str:
    # Follows the pipeline's backend (local Gemma by default) unless overridden.
    backend = os.getenv("STANDUP_LLM_BACKEND", os.getenv("LLM_BACKEND", "local")).lower()
    if backend == "local":
        print(f"Rewriting via local LLM ({os.getenv('LLM_LOCAL_MODEL', 'local-model')})...")
        return generate_via_local_llm(prompt)
    if backend == "openrouter":
        return generate_via_openrouter(prompt)
    if backend != "gemini":
        sys.exit(f"Unknown STANDUP_LLM_BACKEND={backend!r} "
                 "(expected 'local', 'gemini', or 'openrouter')")

    from google import genai

    api_key = os.getenv("GOOGLE_API_KEY")
    if not api_key:
        sys.exit("Error: GOOGLE_API_KEY not found in .env")
    # Separate from GEMINI_MODEL so the comedy pass can use a stronger model
    # than the news fallback without changing that path.
    model_name = os.getenv("STANDUP_GEMINI_MODEL", os.getenv("GEMINI_MODEL", "gemini-3-flash-preview"))
    print(f"Rewriting via Gemini ({model_name})...")
    client = genai.Client(api_key=api_key)
    return client.models.generate_content(model=model_name, contents=prompt).text


def main():
    load_dotenv()
    try:
        with open(SOURCE_PATH) as f:
            source = f.read().strip()
        with open("reddit_today.json") as f:
            reddit_data = trim_reddit_data(f.read())
    except FileNotFoundError as e:
        sys.exit(f"Error: missing input file - {e}")

    source_words = len(source.split())
    persona = os.getenv("STANDUP_PERSONA", "").strip()
    if persona:
        print(f"Persona: {persona}")
    prompt = PROMPT.format(
        persona_block=PERSONA_BLOCK.format(persona=persona) if persona else "",
        source=source,
        reddit_data=reddit_data,
        source_words=source_words,
        target_low=int(source_words * (1 - LENGTH_TOLERANCE)),
        target_high=int(source_words * (1 + LENGTH_TOLERANCE)),
    )

    raw = generate(prompt)
    if not raw or not raw.strip():
        sys.exit("Error: the model returned an empty response")
    script = strip_reasoning_blocks(raw).strip()

    script, applied = enforce_tts_rules(script)
    if applied:
        print("TTS rules enforced: " + "; ".join(applied))
    for v in find_unfixable_violations(script):
        print(f"!!! WARNING: {v}", file=sys.stderr)

    words = len(script.split())
    paragraphs = [p for p in script.split("\n\n") if p.strip()]
    longest = max(len(p.split()) for p in paragraphs)
    print(f"Standup script: {words} words in {len(paragraphs)} paragraphs "
          f"(source {source_words}; longest paragraph {longest} words; "
          f"~{words / WORDS_PER_MINUTE:.1f} min at news pace)")

    with open(OUTPUT_PATH, "w") as f:
        f.write(script + "\n")
    print(f"Saved {OUTPUT_PATH}")


if __name__ == "__main__":
    main()
