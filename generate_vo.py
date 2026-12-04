import difflib
import os
import re
import sys
import tempfile
import time
import subprocess
import numpy as np
import soundfile as sf
from datetime import datetime
from dotenv import load_dotenv

load_dotenv()

# --- Qwen3-TTS VoiceDesign (opt-in via TTS_BACKEND=qwen3) -------------------
# VoiceDesign has no preset speakers: it invents a voice from the instruct text
# on every call. The whole script is one call so the episode has a single
# voice; splitting by paragraph gave each paragraph a different person. The
# voice is a new draw for every episode, which is intended: a different host
# each day.
QWEN_TTS_MODEL_DEFAULT = "mlx-community/Qwen3-TTS-12Hz-1.7B-VoiceDesign-bf16"
QWEN_TTS_INSTRUCT_DEFAULT = (
    "A man in his late thirties with a warm, slightly husky baritone voice. "
    "Deliver this like an experienced stand-up comic in a small comedy club. "
    "Conversational, not announcer-like. Slightly dry and self-aware. Use natural "
    "hesitations and changes in pace. Let setup lines move quickly, then slow slightly "
    "before important words. Leave a noticeable but natural beat immediately before the "
    "punchline. After the punchline, do not rush into the next sentence. Occasionally "
    "sound like you're suppressing your own amusement. Underplay the joke rather than "
    "performing it theatrically."
)
QWEN_SEED = 1234
QWEN_MAX_ATTEMPTS = 3
# A full-episode render takes 3-8 min and slows as the episode gets longer
# (a 1700-word script ran at 1.7x realtime). No new attempt starts if the last
# one wouldn't finish inside this budget, which leaves room for the Kokoro
# fallback inside run_daily.sh's 25-minute cap on this step.
QWEN_TIME_BUDGET_S = 1200
# One long generation can end early: the model stops at a paragraph ending
# that sounds final and drops the rest (2026-09-30: it stopped after 14 of 20
# paragraphs, at 0.29 s of audio per script word). Nothing in the loop knows
# when the script is done, so the stop token is blocked outright until the
# audio reaches this many seconds per word. Complete episodes measured
# 0.36-0.43, so real endings fall after the gate opens. A flat logit penalty
# on the stop token was tried first and is worse: at 2.5 the model never
# stopped and talked until max_tokens.
QWEN_MIN_SECONDS_PER_WORD = 0.30
# Every render is transcribed and compared against the script, and a render
# that's missing text or its ending is retried. Whisper turbo transcribes a
# 7-minute episode in ~9s. The thresholds leave room for Whisper writing
# numbers as digits, which costs a few percent on its own.
QWEN_VERIFY_MODEL = "mlx-community/whisper-large-v3-turbo-asr-fp16"
QWEN_MIN_COVERAGE = 0.85
QWEN_TAIL_WORDS = 40
QWEN_MIN_TAIL_COVERAGE = 0.6
# The model sometimes mumbles for a few seconds after the last line before it
# stops. Audio after the transcript's last stretch of the script's ending is
# cut, keeping this much tail.
QWEN_TRIM_PAD_S = 0.7
# The codec runs at 12.5 tokens per second of audio.
QWEN_TOKENS_PER_SECOND = 12.5


def write_mp3(samples, sample_rate, output_path):
    # Write WAV to a temp file, then convert to MP3 via ffmpeg
    wav_path = output_path.rsplit(".", 1)[0] + ".wav"
    sf.write(wav_path, samples, sample_rate)
    try:
        subprocess.run(
            ["ffmpeg", "-y", "-i", wav_path, "-b:a", "192k", output_path],
            check=True, capture_output=True,
        )
    finally:
        os.remove(wav_path)
    print(f"Audio saved to {output_path}")


def generate_local_audio(text, output_path, voice_name):
    from kokoro_onnx import Kokoro

    print(f"Initializing Kokoro TTS engine (Voice: {voice_name})...")
    kokoro = Kokoro("kokoro-v1.0.onnx", "voices.bin")

    print("Synthesizing audio (local)...")
    samples, sample_rate = kokoro.create(
        text,
        voice=voice_name,
        speed=1.0,
        lang="en-us"
    )
    write_mp3(samples, sample_rate, output_path)


# --- OpenRouter speech models (opt-in via TTS_BACKEND=openrouter) -----------
# Any model behind POST /api/v1/audio/speech: Speechify Simba 3.5 (default),
# Fish Audio Drama 3, etc. The response is raw audio bytes. The input limit
# isn't documented, so the script goes up in paragraph-aligned chunks and the
# MP3s are joined with a short pause between them. Simba voice IDs are
# lowercase and not all listed ("george", "dominic", "hugh_32"); an unknown
# voice is a 400, not a silent fallback. An empty OPENROUTER_TTS_VOICE omits
# the field so the provider's default voice is used (Drama 3 lists none).
# Drama 3 performs [direction] / [laughs] / <whisper> tags; see direct_drama.py.
OR_TTS_URL = "https://openrouter.ai/api/v1/audio/speech"
OR_TTS_GAP_S = 0.5


def chunk_paragraphs(text, max_chars):
    """Group paragraphs into chunks of at most max_chars. A single paragraph
    longer than that is split at sentence ends."""
    pieces = []
    for para in (p.strip() for p in re.split(r"\n\s*\n", text)):
        if not para:
            continue
        if len(para) <= max_chars:
            pieces.append(para)
            continue
        current = ""
        for sentence in re.split(r"(?<=[.!?])\s+", para):
            if current and len(current) + 1 + len(sentence) > max_chars:
                pieces.append(current)
                current = sentence
            else:
                current = f"{current} {sentence}".strip()
        if current:
            pieces.append(current)

    chunks, current = [], ""
    for piece in pieces:
        if current and len(current) + 2 + len(piece) > max_chars:
            chunks.append(current)
            current = piece
        else:
            current = f"{current}\n\n{piece}" if current else piece
    if current:
        chunks.append(current)
    return chunks


def openrouter_tts_request(text, model, voice, api_key, attempts=3):
    import json
    import urllib.error
    import urllib.request

    payload = {"model": model, "input": text, "response_format": "mp3"}
    if voice:
        payload["voice"] = voice
    body = json.dumps(payload).encode()
    last_error = None
    for attempt in range(1, attempts + 1):
        req = urllib.request.Request(OR_TTS_URL, data=body, headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        })
        try:
            with urllib.request.urlopen(req, timeout=180) as resp:
                data = resp.read()
                if not data:
                    raise RuntimeError("empty audio response")
                return data
        except urllib.error.HTTPError as e:
            detail = e.read()[:300].decode("utf-8", "replace")
            last_error = RuntimeError(f"HTTP {e.code}: {detail}")
            if e.code < 500 and e.code != 429:
                raise last_error  # bad voice / bad request: retrying won't help
        except Exception as e:  # timeouts, connection resets
            last_error = e
        if attempt < attempts:
            time.sleep(2 * attempt)
    raise last_error


def generate_openrouter_audio(text, output_path):
    api_key = os.getenv("OPENROUTER_API_KEY")
    if not api_key:
        raise RuntimeError("OPENROUTER_API_KEY is not set")
    model = os.getenv("OPENROUTER_TTS_MODEL", "speechify/simba-3.5")
    default_voice = "george" if model.startswith("speechify/") else ""
    voice = os.getenv("OPENROUTER_TTS_VOICE", default_voice).strip()
    max_chars = int(os.getenv("OPENROUTER_TTS_MAX_CHARS", "2000"))

    chunks = chunk_paragraphs(text, max_chars)
    print(f"Synthesizing via OpenRouter {model} (voice: {voice or 'provider default'}), "
          f"{len(text)} chars in {len(chunks)} chunks...")

    with tempfile.TemporaryDirectory() as tmp:
        gap = os.path.join(tmp, "gap.mp3")
        subprocess.run(
            ["ffmpeg", "-y", "-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono",
             "-t", str(OR_TTS_GAP_S), "-b:a", "192k", gap],
            check=True, capture_output=True,
        )
        parts = []
        for i, chunk in enumerate(chunks, 1):
            path = os.path.join(tmp, f"chunk_{i:03d}.mp3")
            with open(path, "wb") as f:
                f.write(openrouter_tts_request(chunk, model, voice, api_key))
            print(f"  chunk {i}/{len(chunks)}: {len(chunk)} chars")
            if parts:
                parts.append(gap)
            parts.append(path)

        # Decode and re-encode rather than stream-copy: chunks and the gap
        # may differ in sample rate, which the concat filter resamples away.
        inputs = []
        for p in parts:
            inputs += ["-i", p]
        filt = "".join(f"[{i}:a]aresample=44100,aformat=channel_layouts=mono[a{i}];"
                       for i in range(len(parts)))
        filt += "".join(f"[a{i}]" for i in range(len(parts)))
        filt += f"concat=n={len(parts)}:v=0:a=1[out]"
        subprocess.run(
            ["ffmpeg", "-y", *inputs, "-filter_complex", filt,
             "-map", "[out]", "-b:a", "192k", output_path],
            check=True, capture_output=True,
        )
    print(f"Audio saved to {output_path}")


def duration_bounds(words):
    # Full episodes measured 0.36-0.43 s/word. Too short means text was dropped;
    # too long means the model babbled past the end of the script.
    return 0.2 * words, 10.0 + 0.5 * words


class StopTokenGate:
    """Blocks the stop token for the first N generation steps of each render.

    Wraps the model's private token sampler, so it's checked at install time
    and disables itself (with a warning) if an mlx-audio upgrade renames it.
    """

    def __init__(self, model):
        self.min_steps = 0
        self.step = 0
        self._sample = getattr(model, "_sample_token", None)
        if self._sample is None:
            print("Qwen3-TTS: can't find the token sampler; early-stop guard disabled",
                  file=sys.stderr)
            return
        self._eos_id = model.config.talker_config.codec_eos_token_id
        model._sample_token = self._sample_gated

    def reset(self, min_steps):
        self.min_steps, self.step = min_steps, 0

    def _sample_gated(self, logits, *args, suppress_tokens=None, **kwargs):
        # Only the first-codebook call passes suppress_tokens, once per step;
        # the code predictor's sub-codebook calls never sample the stop token.
        if suppress_tokens is not None:
            self.step += 1
            if self.step <= self.min_steps:
                suppress_tokens = list(suppress_tokens) + [self._eos_id]
        return self._sample(logits, *args, suppress_tokens=suppress_tokens, **kwargs)


def load_verifier():
    try:
        from mlx_audio.stt.utils import load_model as load_stt
        return load_stt(QWEN_VERIFY_MODEL)
    except Exception as e:
        print(f"Transcript check unavailable ({e}); relying on the duration check",
              file=sys.stderr)
        return None


def _words(text):
    return re.findall(r"[a-z0-9]+", text.lower().replace("\u2019", "").replace("'", ""))


def script_coverage(script, transcript, tail_words=QWEN_TAIL_WORDS):
    """Fraction of the script's words heard in the transcript, overall and in the ending."""
    ref, hyp = _words(script), _words(transcript)
    if not ref:
        return 1.0, 1.0
    heard = [False] * len(ref)
    matcher = difflib.SequenceMatcher(None, ref, hyp, autojunk=False)
    for block in matcher.get_matching_blocks():
        heard[block.a:block.a + block.size] = [True] * block.size
    tail = heard[-tail_words:]
    return sum(heard) / len(ref), sum(tail) / len(tail)


def transcribe(verifier, samples, sample_rate):
    """Returns (text, [(start_s, end_s, text), ...])."""
    with tempfile.NamedTemporaryFile(suffix=".wav") as f:
        sf.write(f.name, samples, sample_rate)
        result = verifier.generate(f.name)
    segments = []
    for seg in result.segments or []:
        get = seg.get if isinstance(seg, dict) else lambda k: getattr(seg, k)
        segments.append((float(get("start")), float(get("end")), get("text")))
    return result.text, segments


def trim_after_ending(samples, sample_rate, segments, script):
    """Cut audio after the last transcript segment that belongs to the script's ending."""
    ending = set(_words(script)[-QWEN_TAIL_WORDS:])
    for _start, end, seg_text in reversed(segments):
        words = _words(seg_text)
        if words and sum(w in ending for w in words) / len(words) >= 0.5:
            cut = int((end + QWEN_TRIM_PAD_S) * sample_rate)
            return samples[:cut] if cut < len(samples) else samples
    return samples


def generate_qwen_audio(text, output_path):
    os.environ.setdefault("TRANSFORMERS_VERBOSITY", "error")
    import mlx.core as mx
    from mlx_audio.tts.utils import load_model

    model_id = os.getenv("QWEN_TTS_MODEL", QWEN_TTS_MODEL_DEFAULT)
    instruct = os.getenv("QWEN_TTS_INSTRUCT", QWEN_TTS_INSTRUCT_DEFAULT)

    print(f"Initializing Qwen3-TTS ({model_id})...")
    t0 = time.time()
    model = load_model(model_id)
    sample_rate = model.sample_rate
    gate = StopTokenGate(model)
    verifier = load_verifier()
    print(f"Models loaded in {time.time() - t0:.1f}s")

    text = text.strip()
    words = len(text.split())
    min_s, max_s = duration_bounds(words)
    max_tokens = int(QWEN_TOKENS_PER_SECOND * max_s) + 25
    min_steps = int(QWEN_TOKENS_PER_SECOND * QWEN_MIN_SECONDS_PER_WORD * words)

    start = time.time()
    last_attempt_s = 0.0
    for attempt in range(QWEN_MAX_ATTEMPTS):
        if attempt and time.time() - start + last_attempt_s > QWEN_TIME_BUDGET_S:
            print("Qwen3-TTS: no time left for another attempt", file=sys.stderr)
            break
        t = time.time()
        mx.random.seed(QWEN_SEED + attempt)
        gate.reset(min_steps)
        results = list(model.generate(
            text=text,
            instruct=instruct,
            lang_code="english",
            max_tokens=max_tokens,
        ))
        samples = np.concatenate([np.array(r.audio, dtype=np.float32) for r in results])
        seconds = len(samples) / sample_rate
        render_s = time.time() - t

        problem = None
        if not min_s <= seconds <= max_s:
            problem = (f"{seconds:.0f}s of audio for {words} words is outside "
                       f"{min_s:.0f}-{max_s:.0f}s")
        elif verifier is not None:
            try:
                heard, segments = transcribe(verifier, samples, sample_rate)
                overall, ending = script_coverage(text, heard)
            except Exception as e:
                print(f"Transcript check failed ({e}); accepting the render", file=sys.stderr)
            else:
                print(f"Transcript check: {overall:.0%} of the script heard, "
                      f"{ending:.0%} of the ending")
                if overall < QWEN_MIN_COVERAGE or ending < QWEN_MIN_TAIL_COVERAGE:
                    problem = "the audio is missing part of the script"
                else:
                    trimmed = trim_after_ending(samples, sample_rate, segments, text)
                    if len(trimmed) < len(samples):
                        print(f"Trimmed {(len(samples) - len(trimmed)) / sample_rate:.1f}s "
                              "of trailing audio after the sign-off")
                        samples = trimmed
        last_attempt_s = time.time() - t

        if problem is None:
            print(f"Synthesized {seconds / 60:.1f} min of audio ({words} words) in "
                  f"{render_s / 60:.1f} min ({seconds / render_s:.1f}x realtime)")
            write_mp3(samples, sample_rate, output_path)
            return
        print(f"Qwen3-TTS attempt {attempt + 1}: {problem}", file=sys.stderr)

    raise RuntimeError("no complete render")


if __name__ == "__main__":
    os.makedirs("output", exist_ok=True)

    # Get filename from CLI argument if provided
    if len(sys.argv) > 1:
        base_name = sys.argv[1]
    else:
        # Fallback to default date format if no arg provided
        base_name = f"Reddit Daily - {datetime.now().strftime('%B %d, %Y')}"

    output_file = f"output/{base_name}.mp3"

    # Get voice from .env, default to af_sky
    current_voice = os.getenv("KOKORO_VOICE", "af_sky")
    backend = os.getenv("TTS_BACKEND", "kokoro").lower()

    # Optional second argument picks a different script (e.g. the standup rewrite)
    script_path = sys.argv[2] if len(sys.argv) > 2 else "podcast_script.txt"
    if os.path.exists(script_path):
        with open(script_path, "r") as f:
            full_text = f.read()

        if backend == "qwen3":
            try:
                generate_qwen_audio(full_text, output_file)
            except Exception as e:
                # A whole episode in Kokoro beats a broken one or none at all.
                print(f"Qwen3-TTS failed ({e}); falling back to Kokoro", file=sys.stderr)
                generate_local_audio(full_text, output_file, current_voice)
        elif backend in ("openrouter", "simba"):
            try:
                generate_openrouter_audio(full_text, output_file)
            except Exception as e:
                print(f"OpenRouter TTS failed ({e}); falling back to Kokoro", file=sys.stderr)
                # Kokoro would read performance tags aloud; strip them.
                plain = re.sub(r"\[[^\]]*\]|</?(?:whisper|emphasis)>", "", full_text)
                generate_local_audio(plain, output_file, current_voice)
        elif backend == "kokoro":
            generate_local_audio(full_text, output_file, current_voice)
        else:
            sys.exit(f"Unknown TTS_BACKEND={backend!r} (expected 'kokoro', 'qwen3' or 'openrouter')")
        print(f"Local synthesis complete! Saved to {output_file}")
    else:
        print("No script found.")
