#!/usr/bin/env python3
"""
MEET_RUDI — record the welcome zone's voice samples: every call voice a tenant can pick, saying
the same sentence, recorded from a real call.

    python services/welcome-zone/record_voice_samples.py --dry-run     the plan; dials nobody
    python services/welcome-zone/record_voice_samples.py --setup       once: the check line answers
    python services/welcome-zone/record_voice_samples.py               every voice in voices.json
    python services/welcome-zone/record_voice_samples.py --only en-amy nl-lisa
    python services/welcome-zone/record_voice_samples.py --teardown    the check line stops answering

A sample is recorded exactly as services/call/rudi_voice_check.py records a voice check (its
functions are reused here, not copied): a real Twilio call from Rudi's number to the account's
own spare number, which answers and stays silent. ConversationRelay speaks the sample sentence as
its welcome greeting, in the voice and language under test, then the engine's normal opening;
Twilio records, and the dispatcher's voice_check_report returns Rudi's side and judges its
language (Whisper, not told the language, plus a model judge).

Rudi's side is then cut down to the sentence. The opening follows the sentence after a pause no
longer than the pauses inside it (200-450 ms on the checks of 2026-11-05, and Google's Journey
pauses over a second between sentences), so no fixed silence length finds the cut. The cut is the
pause where the share of speaking time before it best matches the sentence's share of the letters
Rudi said (the sentence plus the opening; the report gives both), among the pauses no later pause
outlasts: the opening is a separate utterance. Letters alone are not enough: on 2026-12-10
Journey said its opening half again as fast as the sentence, and the share pointed one sentence
too early.

Out: _voice_samples/welcome-zone/{voice_key}.wav (git-ignored), Rudi's untrimmed side under raw/,
a summary JSON beside them, and each sample uploaded to platform/voices/samples/{voice_key}.wav in
the data bucket, where the welcome zone serves it. A sample is uploaded only when the judge heard
the right language and the cut checks out. The audio is what a phone line carries: 8 kHz, mono,
16-bit PCM WAV.

The calls reach only our own line (the dispatcher refuses to record any other number), so quiet
hours are overridden, audited on each call. Direct Lambda invokes as rudi-deployer.
"""

import argparse
import array
import io
import json
import os
import re
import sys
import time
import wave

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path[:0] = [os.path.join(ROOT, "services", "call"), os.path.join(ROOT, "packages")]

import rudi_voice_check
from rudi_platform.naming import platform_s3_key
from rudi_voice_check import _check_line, _clients, _dispatch, check

VOICES_FILE = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "src", "voices.json"
)
OUT_DIR = os.path.join(ROOT, "_voice_samples", "welcome-zone")
RAW_DIR = os.path.join(OUT_DIR, "raw")
BUCKET = rudi_voice_check.BUCKET
CACHE_CONTROL = "public, max-age=86400"
# How _voice_attrs (services/call/rudi_test_call_platform.py) reads a voice: ElevenLabs bare.
PROVIDER_PREFIX = {"ElevenLabs": "", "Amazon": "amazon:", "Google": "google:"}

# A voice that cannot speak is blamed on the production voice of the call's language: ws.py marks
# a TTS error against the manifest's cascade voice_key, which a voice override does not change.
# One failed sample voice would move every English call off Journey. A flip made during a sample
# call is undone (services/call/src/calllog.py: PREFIX + VOICE_HEALTH_KEY).
HEALTH_KEY = "calls/_voices/health.json"

WINDOW_MS = 10  # loudness is measured per 10 ms
MIN_PAUSE_MS = 150  # quieter stretches shorter than this are inside a word, not a pause
LEAD_MS, TAIL_MS, FADE_MS = 150, 250, 10
PLAUSIBLE_S = (4.0, 9.0)  # how long the sentence may take to say


# --------------------------------------------------------------------------- the plan
def load_plan(only: list[str] | None) -> tuple[dict[str, str], list[dict]]:
    with open(VOICES_FILE, encoding="utf-8") as f:
        data = json.load(f)
    voices = data["voices"]
    if only:
        unknown = sorted(set(only) - {v["voice_key"] for v in voices})
        if unknown:
            known = ", ".join(v["voice_key"] for v in voices)
            sys.exit(
                f"!! unknown voice key(s) {', '.join(unknown)}; voices.json has {known}"
            )
        voices = [v for v in voices if v["voice_key"] in only]
    return {k: s.strip() for k, s in data["sentence"].items()}, voices


def voice_string(voice: dict) -> str:
    prefix = PROVIDER_PREFIX.get(voice["tts_provider"])
    if prefix is None:
        sys.exit(
            f"!! {voice['voice_key']}: unknown tts_provider {voice['tts_provider']!r}"
        )
    return prefix + voice["provider_voice_id"]


def sample_key(voice_key: str) -> str:
    return platform_s3_key("voices", "samples", f"{voice_key}.wav")


# --------------------------------------------------------------------------- audio
def _rms(samples: array.array) -> float:
    return (sum(s * s for s in samples) / len(samples)) ** 0.5 if samples else 0.0


def _letters(text: str) -> int:
    return sum(ch.isalnum() for ch in text)


def read_mono(path: str) -> tuple[array.array, int]:
    with wave.open(path) as w:
        if w.getnchannels() != 1 or w.getsampwidth() != 2:
            raise ValueError(
                f"expected mono 16-bit PCM, got {w.getnchannels()} channel(s) "
                f"of {w.getsampwidth()}-byte samples"
            )
        return array.array("h", w.readframes(w.getnframes())), w.getframerate()


def wav_bytes(samples: array.array, rate: int) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(samples.tobytes())
    return buf.getvalue()


def trim(
    samples: array.array, rate: int, sentence: str, opening: str
) -> tuple[array.array, dict]:
    """Rudi's side cut down to the sentence, with a short lead-in and tail. Returns (audio, info).

    Twilio trims the silence around a recording, so the side starts with the sentence and ends
    with the opening. Speech is any 10 ms window louder than 3% of the loudest; a pause is a
    quieter stretch of at least MIN_PAUSE_MS. The cut is the pause where the speaking time before
    it best matches the sentence's share of all the letters said, among the pauses no later pause
    outlasts: the opening is a new utterance, so the break before it is at least as long as any
    pause inside it, unless the opening holds more than one sentence.
    """
    win = rate * WINDOW_MS // 1000
    env = [_rms(samples[i : i + win]) for i in range(0, len(samples), win)]
    threshold = max(300.0, 0.03 * max(env, default=0.0))
    loud = [v >= threshold for v in env]
    if True not in loud:
        raise ValueError("no speech on Rudi's side")
    first = loud.index(True)
    last = len(loud) - 1 - loud[::-1].index(True)
    pauses = []
    i = first
    while i < last:
        if loud[i]:
            i += 1
            continue
        j = i
        while not loud[j]:
            j += 1
        if (j - i) * WINDOW_MS >= MIN_PAUSE_MS:
            pauses.append((i, j))
        i = j
    spoken = (last + 1 - first) - sum(b - a for a, b in pauses)
    said, more = _letters(sentence), _letters(opening)

    # Windows: the sentence ends at `end`, the opening starts at `resume`.
    end, resume = last + 1, None
    if more and pauses:
        target = spoken * said / (said + more)
        stops = len(re.findall(r"[.!?]+\s+(?=\S)", opening))
        best, before, prev = None, 0, first
        for n, (a, b) in enumerate(pauses):
            before += a - prev
            prev = b
            outlasted = sum(1 for c, d in pauses[n + 1 :] if d - c > b - a)
            if outlasted > stops:  # a longer pause later: that one is the break
                continue
            if best is None or abs(before - target) < best[0]:
                best = (abs(before - target), a, b)
        _, end, resume = best

    lead = min(first * win, rate * LEAD_MS // 1000)
    if resume is not None:
        room_ms = (resume - end) * WINDOW_MS - 50
    else:
        room_ms = (len(env) - end) * WINDOW_MS
    tail = max(0, min(TAIL_MS, room_ms)) * rate // 1000
    start, stop = first * win - lead, min(len(samples), end * win + tail)
    cut = array.array("h", samples[start:stop])
    fade = min(rate * FADE_MS // 1000, len(cut) // 2)
    for k in range(fade):
        cut[k] = int(cut[k] * k / fade)
        cut[-1 - k] = int(cut[-1 - k] * k / fade)
    pad_front = rate * LEAD_MS // 1000 - lead
    pad_back = max(0, rate * TAIL_MS // 1000 - (stop - end * win))
    out = (
        array.array("h", bytes(2 * pad_front))
        + cut
        + array.array("h", bytes(2 * pad_back))
    )

    quiet = sorted(v for v in env if v < threshold)
    floor = quiet[len(quiet) // 2] if quiet else 0.0
    head = _rms(out[: rate * 300 // 1000])
    removed = (last + 1 - resume) * WINDOW_MS / 1000 if resume is not None else 0.0
    expected_removed = spoken * WINDOW_MS / 1000 * more / (said + more) if more else 0.0
    return out, {
        "rate": rate,
        "untrimmed_s": round(len(samples) / rate, 2),
        "trimmed_s": round(len(out) / rate, 2),
        "speech_s": round((end - first) * WINDOW_MS / 1000, 2),
        "cut_at_s": round(end * WINDOW_MS / 1000, 2),
        "pause_at_cut_ms": (resume - end) * WINDOW_MS if resume is not None else None,
        "removed_speech_s": round(removed, 2),
        "expected_removed_s": round(expected_removed, 2),
        "pauses_ms": [[a * WINDOW_MS, (b - a) * WINDOW_MS] for a, b in pauses],
        "threshold_rms": round(threshold),
        "floor_rms": round(floor),
        "head_rms": round(head),
        "starts_with_speech": head >= max(threshold / 2, 4 * floor),
    }


# --------------------------------------------------------------------------- voice health
def _health(s3) -> dict:
    try:
        return json.loads(s3.get_object(Bucket=BUCKET, Key=HEALTH_KEY)["Body"].read())
    except s3.exceptions.NoSuchKey:
        return {}


def _undo_health(s3, before: dict) -> list[str]:
    """Undo a voice marked failed while a sample call ran. Returns the keys restored."""
    after = _health(s3)
    flipped = [
        k
        for k, e in after.items()
        if e.get("ok") is False and (before.get(k) or {}).get("ok") is not False
    ]
    for k in flipped:
        reason = after[k].get("reason") or "no reason"
        print(
            f"!! voice health: {k} was marked FAILED during this call ({reason}); restoring it"
        )
        if k in before:
            after[k] = before[k]
        else:
            after.pop(k)
    if flipped:
        s3.put_object(
            Bucket=BUCKET,
            Key=HEALTH_KEY,
            ContentType="application/json",
            Body=json.dumps(after, ensure_ascii=False, indent=2).encode("utf-8"),
        )
    return flipped


# --------------------------------------------------------------------------- one sample
def record(
    lam, s3, line: str, sentence: dict[str, str], voice: dict, upload: bool
) -> dict:
    key, locale = voice["voice_key"], voice["locale"]
    # check() reads these module globals: the greeting is our sentence, the call language the
    # voice's own.
    rudi_voice_check.SAMPLE = {locale: sentence[locale]}
    rudi_voice_check.LANGUAGES = {locale: voice["call_language"]}
    before = _health(s3)
    report = check(lam, s3, line, locale, voice_string(voice))
    restored = _undo_health(s3, before)
    verdict = report.get("verdict") or {}
    row = {
        "voice_key": key,
        "tts_provider": voice["tts_provider"],
        "provider_voice_id": voice["provider_voice_id"],
        "voice": voice_string(voice),
        "call_language": voice["call_language"],
        "call_id": report.get("call_id"),
        "ok": bool(report.get("ok")),
        "error": report.get("error"),
        "heard_language": report.get("heard_language"),
        "heard": report.get("heard"),
        "expected": report.get("expected"),
        "verdict": verdict,
        "language_ok": (
            report.get("heard_language") == rudi_voice_check.EXPECTED[locale]
            and verdict.get("language_ok") is True
        ),
        "raw_file": report.get("file"),
        "health_restored": restored,
        "passed": False,
        "uploaded": False,
    }
    if not report.get("ok") or not report.get("file"):
        return row

    expected = (report.get("expected") or "").strip()
    known = expected.startswith(sentence[locale])
    opening = expected[len(sentence[locale]) :].strip() if known else ""
    samples, rate = read_mono(report["file"])
    audio, info = trim(samples, rate, sentence[locale], opening)
    low, high = PLAUSIBLE_S
    plausible = low <= info["speech_s"] <= high
    cut_ok = known and (
        not opening
        or (
            info["removed_speech_s"] >= 0.2
            and abs(info["removed_speech_s"] - info["expected_removed_s"])
            <= max(0.8, 0.5 * info["expected_removed_s"])
        )
    )
    data = wav_bytes(audio, rate)
    os.makedirs(OUT_DIR, exist_ok=True)
    path = os.path.join(OUT_DIR, f"{key}.wav")
    with open(path, "wb") as f:
        f.write(data)
    row.update(
        info,
        opening=opening,
        plausible=plausible,
        cut_ok=cut_ok,
        file=path,
        bytes_written=len(data),
        s3_key=sample_key(key),
    )
    row["passed"] = bool(
        row["language_ok"] and plausible and cut_ok and info["starts_with_speech"]
    )
    if row["passed"] and upload:
        s3.put_object(
            Bucket=BUCKET,
            Key=row["s3_key"],
            Body=data,
            ContentType="audio/wav",
            CacheControl=CACHE_CONTROL,
        )
        row["uploaded"] = True
    return row


def _line(row: dict) -> str:
    verdict = row.get("verdict") or {}
    judge = (
        f"lang {verdict.get('language_ok')} text {verdict.get('text_ok')}"
        if verdict
        else row.get("error")
    )
    head = (
        f"{row['voice_key']:<10} {'PASS' if row['passed'] else 'FAIL'}  "
        f"{row['tts_provider']:<10} {row['provider_voice_id']:<22} "
        f"heard={row.get('heard_language') or '-':<7} judge={judge}"
    )
    if "trimmed_s" not in row:
        return head
    where = row["s3_key"] if row["uploaded"] else "NOT uploaded"
    return (
        f"{head}  {row['trimmed_s']:.2f} s (speech {row['speech_s']:.2f} s; "
        f"raw {row['untrimmed_s']:.2f} s, cut at a {row['pause_at_cut_ms']} ms pause, "
        f"{row['removed_speech_s']:.2f} s removed)  {row['bytes_written']} B  {where}"
    )


# --------------------------------------------------------------------------- main
def main() -> int:
    parser = argparse.ArgumentParser(
        description="Record the welcome zone's voice samples."
    )
    parser.add_argument(
        "--setup", action="store_true", help="point the check line at us"
    )
    parser.add_argument(
        "--teardown", action="store_true", help="the check line stops answering"
    )
    parser.add_argument(
        "--only", nargs="+", metavar="VOICE_KEY", help="voices to record"
    )
    parser.add_argument(
        "--no-upload", action="store_true", help="keep the samples local"
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="print the plan, dial nobody"
    )
    args = parser.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")

    sentence, voices = load_plan(args.only)
    lam, s3 = _clients()
    if args.setup or args.teardown:
        out = _dispatch(lam, {"action": "voice_check_line", "enable": bool(args.setup)})
        if not out.get("ok"):
            sys.exit(f"!! {out.get('error')}")
        masked = rudi_voice_check._masked(out["number"])
        print(f"check line {masked} -> {out['voice_url'] or '(cleared)'}")
        return 0

    line = _check_line(lam)
    answers = "answer=voice-check" in (line.get("voice_url") or "")
    state = "answers" if answers else "NOT SET UP: run --setup"
    masked = rudi_voice_check._masked(line["phone_number"])
    print(f"check line {masked} ({state}); {len(voices)} voice sample(s)\n")
    if args.dry_run:
        for v in voices:
            print(
                f"  {v['voice_key']:<10} {v['call_language']:<6} {voice_string(v):<30} "
                f"-> {sample_key(v['voice_key'])}"
            )
        print()
        for locale, text in sentence.items():
            print(f"  {locale}: {text}")
        print(
            f"\ndry run: nobody dialled. Samples would go to {OUT_DIR} and s3://{BUCKET}/"
        )
        return 0
    if not answers:
        sys.exit("!! the check line does not answer: run --setup first")

    rudi_voice_check.OUT_DIR = RAW_DIR  # check() saves Rudi's untrimmed side here
    results = []
    for voice in voices:
        row = record(lam, s3, line["phone_number"], sentence, voice, not args.no_upload)
        results.append(row)
        print(_line(row))
        if row.get("heard"):
            print(f"      heard: {row['heard'][:200]}")
        verdict = row.get("verdict") or {}
        if verdict.get("accent") or verdict.get("notes"):
            print(
                f"      judge: {verdict.get('accent') or ''} {verdict.get('notes') or ''}"
            )
        if "trimmed_s" in row and not row["passed"]:
            print(
                f"      checks: language {row['language_ok']}, plausible {row['plausible']}, "
                f"cut {row['cut_ok']}, starts with speech {row['starts_with_speech']}"
            )
    os.makedirs(OUT_DIR, exist_ok=True)
    summary = os.path.join(OUT_DIR, f"summary-{time.strftime('%Y%m%d-%H%M%S')}.json")
    with open(summary, "w", encoding="utf-8") as f:
        json.dump(results, f, ensure_ascii=False, indent=2)
    passed = sum(r["passed"] for r in results)
    print(f"\n{passed} of {len(results)} passed. Samples and summary: {OUT_DIR}")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
