"""Add performance directions to a stand-up script for Fish Audio Drama 3.

Drama 3 reads plain-language directions in square brackets before a line
("[deadpan] ..."), inline sound/pause tags ("[laughs]", "[pause]"), and paired
delivery tags ("<whisper>...</whisper>"). This pass asks an LLM to add those
tags without touching a single spoken word, then checks that: stripping the
tags must give back the original word sequence, or the run fails.

Usage: python3 direct_drama.py <in_script> <out_script>
Uses STANDUP_OPENROUTER_MODEL via OpenRouter (same as rewrite_standup.py).
"""

import difflib
import re
import sys

from dotenv import load_dotenv

load_dotenv(".env")

from rewrite_standup import generate_via_openrouter  # noqa: E402

PROMPT = """You are directing a voice actor who will PERFORM this stand-up comedy set for a podcast. The text-to-speech model is Fish Audio Drama 3, which takes stage directions as tags.

Add direction tags to the script below. Do NOT change, add, remove, or reorder any spoken word or punctuation. Your output must be the exact script with tags inserted, nothing else: no preamble, no notes, no markdown.

Tag syntax:
- A direction in square brackets before a line or sentence sets how it is delivered, in plain language: [deadpan], [building to disbelief], [conspiratorial, leaning into the mic], [fast, rattling it off].
- Inline sound and pause tags in square brackets: [laughs], [chuckles], [sighs], [scoffs], [pause], [long pause].
- Paired tags change the delivery of specific words: <whisper>...</whisper>, <emphasis>...</emphasis>.

Direction guidance:
- This is a comedian working a room, not a narrator. Directions should serve the jokes: set-ups, turns, timing before punchlines, callbacks, asides.
- Give each paragraph an opening direction. Inside paragraphs, add a direction only where the delivery genuinely shifts.
- Pauses go where a comic would wait: right before a punchline or after a line that needs to land. Use them sparingly; a pause everywhere is a pause nowhere.
- Laughs, sighs and scoffs: a handful across the whole set, where a performer would naturally do one. Never laugh at your own punchline right after it.
- Whispers and emphasis: rare, for specific words only.
- Vary the directions. Don't reuse the same one over and over.

SCRIPT:
{script}
"""

TAG_RE = re.compile(r"\[[^\]]*\]|</?(?:whisper|emphasis)>")


def spoken_words(text):
    return re.findall(r"[\w'’-]+", TAG_RE.sub(" ", text).lower())


def main():
    if len(sys.argv) != 3:
        sys.exit("usage: direct_drama.py <in_script> <out_script>")
    src, dst = sys.argv[1], sys.argv[2]
    script = open(src, encoding="utf-8").read().strip()

    # The original may already contain square brackets; they'd be mistaken
    # for tags in the check and performed as directions by the TTS.
    if "[" in script or "<" in script:
        sys.exit("Error: source script already contains [ or <; refusing to direct it")

    directed = generate_via_openrouter(PROMPT.format(script=script)).strip()
    if not directed:
        sys.exit("Error: empty response")

    want, got = spoken_words(script), spoken_words(directed)
    if want != got:
        diff = [d for d in difflib.ndiff(want, got) if d[0] in "+-"]
        sys.exit(f"Error: directed script changed the spoken words ({len(diff)} diffs): {diff[:20]}")

    tags = TAG_RE.findall(directed)
    with open(dst, "w", encoding="utf-8") as f:
        f.write(directed + "\n")
    print(f"Directed script: {len(tags)} tags, spoken words unchanged ({len(want)}). Saved {dst}")


if __name__ == "__main__":
    main()
