"""
subtitle_timing.py
------------------
Gives subtitles REAL speech timing instead of fixed 3-second chunks.

Timing sources, best first:
  1. edge-tts word sidecar (<audio>_words.json) - written by
     media_generator.generate_voice_edgetts(). Ground truth, $0, instant.
  2. openai-whisper (base model) segment timestamps - only when
     WHISPER_SUBTITLES=1 (fast machines / GPU server).
  3. Fixed evenly-spaced chunks - last-resort failsafe so assembly NEVER
     breaks (matches old video_assembler behavior).

WHY IT MATTERS: fixed 3s chunks drift from the actual voiceover; word-timed
captions appear exactly when each phrase is spoken (WhisperX-style).

Cost: $0 (source 1 needs no model at all).
"""

import os
import json
import time
from pathlib import Path
from typing import List, Dict, Optional


def _fixed_chunks(text: str, chunk_duration: float = 3.0, chunk_size: int = 8) -> List[Dict]:
    """Fallback: evenly space chunks (matches old video_assembler behavior)."""
    words = text.split()
    chunks = []
    for i in range(0, len(words), chunk_size):
        chunk = " ".join(words[i:i + chunk_size])
        start = (i // chunk_size) * chunk_duration
        chunks.append({"start": start, "end": start + chunk_duration, "text": chunk})
    return chunks


def load_word_timings(audio_path: str) -> Optional[List[Dict]]:
    """
    Load the edge-tts word sidecar written next to the audio file.
    Returns [{"start","end","text"}, ...] or None when unavailable.
    """
    if not audio_path:
        return None
    p = Path(audio_path)
    candidates = [
        p.with_name(p.stem + "_words.json"),   # channel_freevoice_..._words.json
        Path(str(audio_path) + ".words.json"),  # alternate naming
    ]
    for cand in candidates:
        try:
            if cand.exists():
                data = json.loads(cand.read_text(encoding="utf-8"))
                words = data.get("words") if isinstance(data, dict) else data
                if words:
                    return words
        except Exception as e:
            print(f"[SUBTITLES] Word sidecar read failed ({cand.name}): {e}")
    return None


def _chunks_from_words(words: List[Dict],
                       max_words: int = 8,
                       max_chars: int = 42,
                       gap_break: float = 0.45) -> List[Dict]:
    """
    Group word timings into caption chunks:
      - break on sentence punctuation ( . ! ? ; : )
      - break on a speech pause >= gap_break seconds
      - hard break at max_words / max_chars so lines stay short
    Chunk end never runs into the next chunk's first word.
    """
    chunks: List[Dict] = []
    cur: List[Dict] = []

    def flush(end_time: float):
        if not cur:
            return
        text = " ".join(w["text"] for w in cur).strip()
        if text:
            chunks.append({"start": cur[0]["start"], "end": end_time, "text": text})
        cur.clear()

    for i, w in enumerate(words):
        cur.append(w)
        nxt = words[i + 1] if i + 1 < len(words) else None
        joined = " ".join(x["text"] for x in cur)
        pause = (nxt["start"] - w["end"]) if nxt else 999.0
        ends_sentence = w["text"].rstrip().endswith((".", "!", "?", ";", ":"))
        if (nxt is None
                or len(cur) >= max_words
                or len(joined) >= max_chars
                or ends_sentence
                or pause >= gap_break):
            if nxt is None:
                end = w["end"] + 0.3
            elif pause >= gap_break or ends_sentence:
                end = min(w["end"] + 0.25, nxt["start"] - 0.02)
            else:
                end = min(w["end"] + 0.1, nxt["start"] - 0.02)
            flush(max(end, cur[0]["start"] + 0.3))
    return chunks


def get_timed_subtitles(audio_path: str, text: str) -> List[Dict]:
    """
    Return [{start, end, text}, ...] with real speech timing.
    Priority: edge-tts word sidecar -> whisper (opt-in) -> fixed chunks.
    """
    words = load_word_timings(audio_path)
    if words:
        chunks = _chunks_from_words(words)
        if chunks:
            print(f"[SUBTITLES] {len(chunks)} speech-timed chunks from edge-tts "
                  f"word boundaries ({len(words)} words, no whisper needed)")
            return chunks

    if os.getenv("WHISPER_SUBTITLES", "0") != "1":
        print("[SUBTITLES] No word sidecar; whisper disabled (WHISPER_SUBTITLES!=1)"
              " - using fixed chunks")
        return _fixed_chunks(text)

    try:
        import whisper
        print("[SUBTITLES] Loading whisper base model...")
        model = whisper.load_model("base")
        print("[SUBTITLES] Transcribing audio for timed subtitles...")
        result = model.transcribe(audio_path, language="en")
        segs = result.get("segments", [])
        if segs:
            chunks = [{
                "start": float(s.get("start", 0)),
                "end": float(s.get("end", 3)),
                "text": s.get("text", "").strip(),
            } for s in segs if s.get("text", "").strip()]
            if chunks:
                print(f"[SUBTITLES] Got {len(chunks)} timed segments from whisper")
                return chunks
        print("[SUBTITLES] No whisper segments - using fixed chunks")
    except Exception as e:
        print(f"[SUBTITLES] Whisper unavailable ({str(e)[:120]}) - using fixed chunks")
    return _fixed_chunks(text)


if __name__ == "__main__":
    import sys, glob
    print("=" * 50)
    print("SUBTITLE TIMING - TEST MODE")
    print("=" * 50)
    audio = glob.glob("data/audio/*.wav") + glob.glob("data/audio/*.mp3")
    if audio:
        chunks = get_timed_subtitles(audio[0], "This is a test of timed subtitles across multiple words to verify the timing works correctly.")
        for c in chunks[:5]:
            print(f"[{c['start']:5.1f}-{c['end']:5.1f}] {c['text'][:60]}")
    else:
        print("No audio found - testing fallback only")
        for c in _fixed_chunks("This is a fallback test.", 3.0, 8):
            print(f"[{c['start']:5.1f}-{c['end']:5.1f}] {c['text']}")
    print("=" * 50)
