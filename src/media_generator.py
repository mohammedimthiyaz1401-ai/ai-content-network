"""
media_generator.py
----------------
Replicate API integration for:
- SDXL image generation (Stable Diffusion XL)
- XTTS-v2 voice synthesis (Coqui TTS)

Uses tenacity for retry logic with exponential backoff.
Handles Replicate rate limits (6 req/min with <$5 credit).
Includes FALLBACK CHAIN: Method 1 -> Method 2 -> Method 3.

NOTE: Must use specific model version IDs, NOT :latest tag.
"""

import os
import json
import time
import random
import urllib.parse
import replicate
import requests
from pathlib import Path
from tenacity import retry, stop_after_attempt, wait_exponential
from config import REPLICATE_API_TOKEN, FREE_TIER

DATA_DIR = Path(__file__).parent.parent / "data"
IMAGES_DIR = DATA_DIR / "images"
AUDIO_DIR = DATA_DIR / "audio"
ASSETS_DIR = Path(__file__).parent.parent / "assets"
VOICE_SAMPLES_DIR = ASSETS_DIR / "voice_samples"

IMAGES_DIR.mkdir(parents=True, exist_ok=True)
AUDIO_DIR.mkdir(parents=True, exist_ok=True)
VOICE_SAMPLES_DIR.mkdir(parents=True, exist_ok=True)

# Expected voice-cloning sample per channel (e.g. assets/voice_samples/channel_1.wav)
VOICE_SAMPLE_FILES = {
    "channel_1": VOICE_SAMPLES_DIR / "channel_1.wav",
}


def _get_speaker_sample(channel: str) -> str:
    """Return the voice-cloning reference sample path for a channel.
    Falls back to any .wav/.mp3 in assets/voice_samples/ if the exact name is missing."""
    path = VOICE_SAMPLE_FILES.get(channel)
    if path and path.exists():
        return str(path)
    # fallback: any audio file in voice_samples dir
    samples = list(VOICE_SAMPLES_DIR.glob("*.wav")) + list(VOICE_SAMPLES_DIR.glob("*.mp3"))
    if samples:
        return str(samples[0])
    raise FileNotFoundError(
        f"No voice-cloning sample found. Add a 10-20s recording of the host voice at: "
        f"{VOICE_SAMPLES_DIR} (e.g. channel_1.wav)"
    )


def _extract_output_url(output) -> str:
    """Replicate SDK 1.x wraps URL outputs in FileOutput objects with a .url attr.
    Handle str, list, or FileOutput for maximum SDK compatibility."""
    if isinstance(output, str):
        return output
    if hasattr(output, "url"):
        return output.url
    if isinstance(output, (list, tuple)):
        return _extract_output_url(output[0])
    return str(output)


def _get_speaker_url(channel: str) -> str:
    """Upload the local speaker sample to Replicate and return its accessible URL.
    XTTS-v2 requires 'speaker' to be a URI (uploaded file), NOT a local path.
    Uploads once per process and caches the URL."""
    from datetime import datetime, timedelta
    cached = _SPEAKER_URL_CACHE.get(channel)
    if cached and cached[1] > datetime.now():
        return cached[0]

    from replicate import files
    sample_path = _get_speaker_sample(channel)
    _throttle("speaker_upload")
    print(f"[UPLOAD] Uploading speaker sample for {channel}: {Path(sample_path).name}")
    f = files.create(sample_path)
    url = f.urls["get"]
    _SPEAKER_URL_CACHE[channel] = (url, datetime.now() + timedelta(hours=23))
    print(f"[UPLOAD] Speaker URL ready (expires ~24h)")
    return url

# ============================================================
# MODEL CONFIGURATION (specific version IDs - :latest is broken)
# ============================================================
SDXL_MODEL = "stability-ai/sdxl:7762fd07cf82c948538e41f63f77d685e02b063e37e496e96eefd46c929f9bdc"
XTTS_MODEL = "lucataco/xtts-v2:684bc3855b37866c0c65add2ff39c78f3dea3f4ff103a436465326e0f438d55e"

# Rate limit: Replicate allows ~6 req/min and 1 burst with <$5 credit
MIN_REQUEST_INTERVAL = 12  # seconds between API calls
LAST_REQUEST_TIME = {}  # per-function last call time

# Cached speaker upload URL per channel (Replicate File objects expire in 24h;
# we upload once per process and reuse the URL across voice calls)
_SPEAKER_URL_CACHE = {}

# ============================================================
# FALLBACK EVENT LOG
# Every method attempt is recorded here so the daily report can
# show exactly WHAT failed and WHAT we fell back to.
# Format: {"service", "method", "status", "detail"}
# ============================================================
FALLBACK_LOG = []


def log_fallback(service: str, method: str, status: str, detail: str = ""):
    """Record a method attempt for the daily report. Detail holds full error text."""
    from datetime import datetime
    FALLBACK_LOG.append({
        "time": datetime.now().strftime("%H:%M:%S"),
        "service": service,
        "method": method,
        "status": status,  # "used" (primary), "failed", "fallback_used", "success"
        "detail": detail,
    })


def get_fallback_log() -> list:
    """Return a copy of the fallback log for the report."""
    return list(FALLBACK_LOG)


def clear_fallback_log():
    """Reset the log at the start of each pipeline run."""
    FALLBACK_LOG.clear()


def _throttle(func_name: str):
    """Enforce minimum interval between Replicate API calls to avoid 429 rate limits."""
    now = time.time()
    last = LAST_REQUEST_TIME.get(func_name, 0)
    wait_time = max(0, MIN_REQUEST_INTERVAL - (now - last))
    if wait_time > 0:
        print(f"[RATE] Waiting {wait_time:.0f}s to respect Replicate rate limit...")
        time.sleep(wait_time)
    LAST_REQUEST_TIME[func_name] = time.time()


# Channel-specific face seeds for consistency
CHANNEL_SEEDS = {
    "channel_1": 12345,  # AI Influencer - fixed female face
}

# Voice configurations per channel
VOICE_CONFIG = {
    "channel_1": {
        # AvaMultilingual sounds markedly more natural than Jenny on long
        # narration; slight rate bump keeps the pacing from dragging.
        "voice": "en-US-AvaMultilingualNeural",
        "style": "cheerful",
        "rate": "+3%",
    },
}


@retry(stop=stop_after_attempt(3), wait=wait_exponential(multiplier=2, min=15, max=60), reraise=True)
def generate_image_sdxl(prompt: str, channel: str = "channel_1", width: int = 1024, height: int = 1024) -> str:
    """Primary image generation method (Replicate SDXL). Uses specific version ID."""
    seed = CHANNEL_SEEDS.get(channel, 0)
    
    input_params = {
        "prompt": prompt,
        "width": width,
        "height": height,
        "num_outputs": 1,
        "guidance_scale": 7.5,
        "num_inference_steps": 50,
    }
    
    if seed > 0:
        input_params["seed"] = seed
    
    _throttle("sdxl")
    print(f"[SDXL] Generating image for {channel}...")
    
    try:
        output = replicate.run(
            SDXL_MODEL,
            input=input_params,
        )
    except Exception as e:
        log_fallback("image", "SDXL Replicate", "failed", str(e)[:200])
        raise
        
    image_url = output[0] if isinstance(output, list) else output
    
    filename = f"{channel}_img_{int(time.time())}_{random.randint(100,999)}.png"
    filepath = IMAGES_DIR / filename
    
    response = requests.get(str(image_url), timeout=120)
    response.raise_for_status()
    
    with open(filepath, "wb") as f:
        f.write(response.content)
    
    log_fallback("image", "SDXL Replicate", "used")
    print(f"[SDXL] Image saved: {filepath.name}")
    return str(filepath)


# --- Pollinations free-tier rate limiter -------------------------------------
# As of 2026-11 the anonymous tier allows only 1 image every 45 seconds per IP
# (HTTP 402 FREE_LIMIT). Space requests out process-wide and retry so a full
# video's shot list still completes instead of dropping to placeholders.
POLLINATIONS_MIN_INTERVAL = 47  # seconds (45s limit + safety margin)
_pollinations_last_request_ts = 0.0


def _pollinations_wait_slot() -> None:
    """Sleep until the next allowed Pollinations request slot."""
    global _pollinations_last_request_ts
    elapsed = time.time() - _pollinations_last_request_ts
    wait = POLLINATIONS_MIN_INTERVAL - elapsed
    if wait > 0:
        print(f"[POLLINATIONS] Free tier: waiting {wait:.0f}s for rate-limit slot...")
        time.sleep(wait)
    _pollinations_last_request_ts = time.time()


def generate_image_pollinations(prompt: str, channel: str = "channel_1", width: int = 1920, height: int = 1080) -> str:
    """
    FREE TIER primary image generation via Pollinations.ai (no API key, $0).
    Pollinations runs a free Stable Diffusion image endpoint:
      https://image.pollinations.ai/prompt/<prompt>?width=&height=&seed=&nologo=true
    No credit card, no token. Filename includes the seed so re-running a topic
    gives consistent visuals (same prompt + seed -> same image).

    Rate-limited: the anonymous tier allows 1 image / 45s / IP (HTTP 402
    FREE_LIMIT since 2026-11). Requests are spaced process-wide and retried
    so multi-shot videos don't fall back to placeholders.
    """
    seed = CHANNEL_SEEDS.get(channel, int(time.time()) % 100000)
    url = (
        "https://image.pollinations.ai/prompt/"
        + urllib.parse.quote(prompt[:300])
        + f"?width={width}&height={height}&seed={seed}&nologo=true&nofeed=true"
    )

    print(f"[POLLINATIONS] Generating free image for {channel}...")
    last_error: Exception = RuntimeError("Pollinations not attempted")
    #6 attempts (~5-6 min window) instead of3: transient Pollinations 5xx
    # blips have lasted longer than the old ~2-min window (2026-12-24/25 runs
    # each burned a placeholder -> degraded video -> no shorts -> gate fail).
    for attempt in range(6):
        _pollinations_wait_slot()
        try:
            # Pollinations can take a while on first cold call; generous timeout.
            resp = requests.get(url, timeout=180)
            if resp.status_code == 402:
                try:
                    detail = resp.json().get("error", {}).get("message", "free limit reached")
                except Exception:
                    detail = resp.text[:120]
                print(f"[POLLINATIONS] 402 FREE_LIMIT (attempt {attempt + 1}/6): {detail}")
                last_error = RuntimeError(f"402 FREE_LIMIT: {detail}")
                continue  # next loop iteration waits out the 45s window
            resp.raise_for_status()
            if len(resp.content) < 5_000:
                raise RuntimeError(f"Image suspiciously small ({len(resp.content)} bytes)")
            filename = f"{channel}_freeimg_{seed}_{int(time.time())}.png"
            filepath = IMAGES_DIR / filename
            with open(filepath, "wb") as f:
                f.write(resp.content)
            log_fallback("image", "Pollinations free", "used", f"seed={seed}")
            print(f"[POLLINATIONS] Image saved: {filepath.name}")
            return str(filepath)
        except Exception as e:
            last_error = e
            print(f"[POLLINATIONS] attempt {attempt + 1}/6 failed: {str(e)[:150]}")
            # Back off longer for server errors (5xx) - short blips outlasted5s.
            time.sleep(15 if getattr(e, "response", None) is not None and
                      getattr(e.response, "status_code", 0) >= 500 else 5)

    log_fallback("image", "Pollinations free", "failed", str(last_error)[:200])
    raise last_error


def generate_image_fallback(prompt: str, channel: str) -> str:
    """
    FALLBACK 2: Generate a solid-color placeholder image if Replicate SDXL fails.
    This ensures the pipeline continues even if the paid API is down.
    """
    from PIL import Image, ImageDraw, ImageFont
    
    print(f"[FALLBACK] Generating placeholder image for {channel}...")
    
    # Create a branded 1920x1080 placeholder (16:9 so it never gets stretched)
    img = Image.new("RGB", (1920, 1080), color=(30, 30, 60))
    draw = ImageDraw.Draw(img)
    
    # Simple gradient-ish pattern
    for x in range(0, 1920, 64):
        shade = int(30 + x / 1920 * 40)
        draw.rectangle([x, 0, x + 64, 1080], fill=(shade, shade, shade + 20))
    
    filename = f"{channel}_img_{int(time.time())}_{random.randint(100,999)}.png"
    filepath = IMAGES_DIR / filename
    img.save(filepath)
    print(f"[FALLBACK] Placeholder saved: {filepath.name}")
    return str(filepath)


def generate_image(prompt: str, channel: str = "channel_1") -> str:
    """
    FALLBACK CHAIN for image generation:
      FREE_TIER=1:  0. Pollinations.ai ($0, no key)
                    1. Placeholder (always works)
      else:         0. Kaggle GPU (free, 30hr/week) via SDXL
                    1. Local SDXL (GPU server - free) when USE_LOCAL_MODELS=1
                    2. Replicate SDXL (premium)
                    3. Pollinations free ($0)
                    4. Placeholder (always works)
    Returns first successful image path.
    """
    if FREE_TIER:
        methods = [
            ("Pollinations free", lambda: generate_image_pollinations(prompt, channel)),
            ("Placeholder", lambda: generate_image_fallback(prompt, channel)),
        ]
    else:
        methods = [
            ("Kaggle GPU SDXL", lambda: _kaggle_image(prompt, channel)),
            ("Local SDXL", lambda: _local_image(prompt, channel)),
            ("SDXL Replicate", lambda: generate_image_sdxl(prompt, channel)),
            ("Pollinations free", lambda: generate_image_pollinations(prompt, channel)),
            ("Placeholder", lambda: generate_image_fallback(prompt, channel)),
        ]

    primary = methods[0][0]
    for name, method in methods:
        try:
            print(f"[IMG-METHOD] Trying method: {name}")
            result = method()
            # If we did NOT use the primary method, log the fallback clearly
            if name != primary:
                log_fallback("image", name, "fallback_used", f"{primary} skipped/failed")
            return result
        except Exception as e:
            print(f"[IMG-METHOD] Method '{name}' failed: {e}")
            continue

    raise Exception("All image generation methods failed")


def _local_image(prompt: str, channel: str) -> str:
    """Route to local SDXL if available; raises FileNotFoundError otherwise."""
    import local_models
    if not local_models.should_use_local():
        raise FileNotFoundError("Local models not configured (USE_LOCAL_MODELS=1 + /models)")
    seed = CHANNEL_SEEDS.get(channel, 0)
    return local_models.generate_image_local(prompt, seed)


def _kaggle_image(prompt: str, channel: str) -> str:
    """Route to Kaggle GPU for SDXL image generation."""
    try:
        from kaggle_integration import kaggle_generate_image
        result = kaggle_generate_image(prompt=prompt)
        if result:
            return result
        raise FileNotFoundError("Kaggle returned empty result")
    except ImportError:
        raise FileNotFoundError("kaggle_integration module not installed")
    except Exception as e:
        raise FileNotFoundError(f"Kaggle image failed: {e}")


@retry(stop=stop_after_attempt(3), wait=wait_exponential(multiplier=2, min=15, max=60), reraise=True)
def generate_voice_xtts(text: str, channel: str = "channel_1", cleanup: bool = True) -> str:
    """Primary voice generation method (Replicate XTTS-v2).
    Requires a 'speaker' voice-cloning reference sample per channel.
    The speaker sample is uploaded to Replicate and passed as a URI."""
    voice_config = VOICE_CONFIG.get(channel, VOICE_CONFIG["channel_1"])
    speaker_url = _get_speaker_url(channel)

    input_params = {
        "text": text,
        "speaker": speaker_url,
        "language": "en",
        "cleanup_voice": cleanup,
    }
    
    _throttle("xtts")
    print(f"[XTTS] Generating voice for {channel}...")
    
    try:
        output = replicate.run(
            XTTS_MODEL,
            input=input_params,
        )
    except Exception as e:
        log_fallback("voice", "XTTS Replicate", "failed", str(e)[:200])
        raise
        
    audio_url = _extract_output_url(output)
    
    filename = f"{channel}_voice_{int(time.time())}_{random.randint(100,999)}.wav"
    filepath = AUDIO_DIR / filename
    
    response = requests.get(audio_url, timeout=300)
    response.raise_for_status()
    
    with open(filepath, "wb") as f:
        f.write(response.content)
    
    log_fallback("voice", "XTTS Replicate", "used")
    print(f"[XTTS] Audio saved: {filepath.name}")
    return str(filepath)


def generate_voice_edgetts(text: str, channel: str = "channel_1") -> str:
    """
    FREE TIER primary voice via Microsoft EdgeTTS (free, no API key, $0).
    Uses the neural voices from Microsoft Edge (AsyncIO API). Falls into the
    normal chain automatically if edge-tts isn't installed.

    Long scripts are chunked (~4000 chars each, EdgeTTS per-request limit)
    and concatenated with ffmpeg into one MP3.
    """
    try:
        import asyncio
        import edge_tts
    except ImportError:
        log_fallback("voice", "EdgeTTS free", "failed", "edge-tts not installed")
        raise

    voice_cfg = VOICE_CONFIG.get(channel, VOICE_CONFIG["channel_1"])
    voice_name = voice_cfg["voice"]
    rate = voice_cfg.get("rate", "+0%")
    final_path = AUDIO_DIR / f"{channel}_freevoice_{int(time.time())}_{random.randint(100,999)}.mp3"
    text_for_tts = text[:20000]

    print(f"[EDGETTS] Generating free voice for {channel}...")
    chunks = [text_for_tts[i:i + 4000] for i in range(0, len(text_for_tts), 4000)]
    chunk_paths = []
    word_events = []  # {"start","end","text"} in FINAL-audio seconds

    def _probe_duration(path) -> float:
        """Duration of one synthesized chunk (base offset for the next one)."""
        try:
            import subprocess
            r = subprocess.run(
                ["ffprobe", "-v", "error", "-show_entries", "format=duration",
                 "-of", "csv=p=0", str(path)],
                capture_output=True, text=True, timeout=30)
            return float((r.stdout or "0").strip() or 0)
        except Exception:
            return 0.0

    try:
        async def _run():
            base = 0.0
            for idx, chunk in enumerate(chunks):
                # boundary="WordBoundary" makes edge-tts emit per-word timing
                # events -> free speech-synced captions (no whisper/GPU).
                # Older edge-tts without the kwarg falls back gracefully.
                try:
                    com = edge_tts.Communicate(chunk, voice_name, rate=rate,
                                               boundary="WordBoundary")
                except TypeError:
                    com = edge_tts.Communicate(chunk, voice_name, rate=rate)
                tmp = AUDIO_DIR / f"{final_path.stem}_ch{idx}.mp3"
                chunk_words = []
                with open(tmp, "wb") as fh:
                    async for ev in com.stream():
                        if ev.get("type") == "audio":
                            fh.write(ev["data"])
                        elif ev.get("type") == "WordBoundary":
                            s = ev.get("offset", 0) / 1e7
                            chunk_words.append({
                                "start": round(base + s, 3),
                                "end": round(base + s + ev.get("duration", 0) / 1e7, 3),
                                "text": ev.get("text", ""),
                            })
                chunk_paths.append(tmp)
                word_events.extend(chunk_words)
                base += _probe_duration(tmp)

        asyncio.run(_run())
        if not chunk_paths:
            raise RuntimeError("EdgeTTS produced no audio")

        # Concatenate all chunk MP3s into the final file
        if len(chunk_paths) == 1:
            chunk_paths[0].replace(final_path)
        else:
            import subprocess
            listfile = AUDIO_DIR / f"{final_path.stem}_list.txt"
            listfile.write_text("\n".join(f"file '{p.as_posix()}'" for p in chunk_paths) + "\n")
            subprocess.run(
                ["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(listfile),
                 "-c", "copy", str(final_path)],
                capture_output=True,
            )
            listfile.unlink(missing_ok=True)
            for p in chunk_paths:
                p.unlink(missing_ok=True)

        if os.path.exists(final_path) and os.path.getsize(final_path) > 0:
            log_fallback("voice", "EdgeTTS free", "used", f"{len(chunks)} chunk(s)")
            print(f"[EDGETTS] Audio saved: {final_path.name}")
            # Sidecar word timings -> subtitle_timing + shot pacing read this.
            if word_events:
                words_path = final_path.with_name(final_path.stem + "_words.json")
                try:
                    words_path.write_text(
                        json.dumps({"voice": voice_name, "words": word_events}),
                        encoding="utf-8")
                    print(f"[EDGETTS] Word timings saved: {words_path.name} "
                          f"({len(word_events)} words)")
                except Exception as e:
                    print(f"[EDGETTS] Word timing save failed: {e}")
            return str(final_path)
        raise RuntimeError("EdgeTTS saved empty file")
    except Exception as e:
        log_fallback("voice", "EdgeTTS free", "failed", str(e)[:200])
        raise


def generate_voice_fallback(text: str, channel: str) -> str:
    """
    FALLBACK 2: Use pyttsx3 (offline TTS) if Replicate fails.
    Lower quality but ALWAYS works - ensures pipeline continues.
    """
    print(f"[FALLBACK] Generating offline voice for {channel}...")
    
    try:
        import pyttsx3
        
        temp_path = str(AUDIO_DIR / f"tts_{int(time.time())}.wav")
        engine = pyttsx3.init()
        engine.save_to_file(text[:3000], temp_path)
        engine.runAndWait()
        
        if os.path.exists(temp_path):
            print(f"[FALLBACK] Offline voice saved: {os.path.basename(temp_path)}")
            log_fallback("voice", "Offline TTS", "success")
            return temp_path
    except Exception as e:
        print(f"[FALLBACK] pyttsx3 failed: {e}")
        log_fallback("voice", "Offline TTS", "failed", str(e)[:200])
    
    # FALLBACK 3: Generate a silent audio file so the video still assembles
    print("[FALLBACK] Generating silent audio track...")
    silent_path = str(AUDIO_DIR / f"silent_{int(time.time())}.wav")
    try:
        import subprocess
        duration = max(10, len(text) // 15)
        subprocess.run(
            ["ffmpeg", "-y", "-f", "lavfi", "-i", f"anullsrc=r=44100:cl=mono",
             "-t", str(duration), "-q:a", "9", "-acodec", "pcm_s16le", silent_path],
            capture_output=True,
        )
        if os.path.exists(silent_path) and os.path.getsize(silent_path) > 0:
            print(f"[FALLBACK] Silent audio saved: {os.path.basename(silent_path)}")
            log_fallback("voice", "Silent Audio", "fallback_used", "Both XTTS and offline TTS failed")
            return silent_path
    except Exception as e:
        print(f"[FALLBACK] Silent audio generation failed: {e}")
        log_fallback("voice", "Silent Audio", "failed", str(e)[:200])
    
    raise Exception("All voice generation methods failed")


def generate_voice(text: str, channel: str = "channel_1") -> str:
    """
    FALLBACK CHAIN for voice generation:
      FREE_TIER=1:  0. Microsoft EdgeTTS ($0, no key)
                    1. Offline TTS (pyttsx3)
                    2. Silent audio (ensures video assembles)
      else:         0. Kaggle GPU (free, 30hr/week) via XTTS
                    1. Local XTTS (GPU server - free) when USE_LOCAL_MODELS=1
                    2. Replicate XTTS-v2 (premium)
                    3. Offline TTS (pyttsx3)
                    4. Silent audio (ensures video assembles)
    Returns first successful audio path.
    """
    if FREE_TIER:
        methods = [
            ("EdgeTTS free", lambda: generate_voice_edgetts(text, channel)),
            ("Offline TTS", lambda: generate_voice_fallback(text, channel)),
        ]
    else:
        methods = [
            ("Kaggle GPU XTTS", lambda: _kaggle_voice(text, channel)),
            ("Local XTTS", lambda: _local_voice(text, channel)),
            ("XTTS Replicate", lambda: generate_voice_xtts(text, channel)),
            ("Offline TTS", lambda: generate_voice_fallback(text, channel)),
        ]

    primary = methods[0][0]
    for name, method in methods:
        try:
            print(f"[VOICE-METHOD] Trying method: {name}")
            result = method()
            if name != primary:
                log_fallback("voice", name, "fallback_used", f"{primary} skipped/failed")
            return result
        except Exception as e:
            print(f"[VOICE-METHOD] Method '{name}' failed: {e}")
            continue

    raise Exception("All voice generation methods failed")


def _local_voice(text: str, channel: str) -> str:
    """Route to local XTTS if available; raises FileNotFoundError otherwise."""
    import local_models
    if not local_models.should_use_local():
        raise FileNotFoundError("Local models not configured (USE_LOCAL_MODELS=1 + /models)")
    speaker = _get_speaker_sample(channel)
    return local_models.generate_voice_local(text, speaker)


def _kaggle_voice(text: str, channel: str) -> str:
    """Route to Kaggle GPU for XTTS voice generation."""
    try:
        from kaggle_integration import kaggle_generate_voice
        speaker_wav = _get_speaker_sample(channel) if os.path.exists(_get_speaker_sample(channel)) else ""
        result = kaggle_generate_voice(text=text, speaker_wav=speaker_wav)
        if result:
            return result
        raise FileNotFoundError("Kaggle returned empty result")
    except ImportError:
        raise FileNotFoundError("kaggle_integration module not installed")
    except Exception as e:
        raise FileNotFoundError(f"Kaggle voice failed: {e}")


def generate_video_visuals(prompt: str, channel: str, num_images: int = 10) -> list:
    print(f"[VISUALS] Generating {num_images} images for '{prompt[:50]}...'")
    image_paths = []
    
    # Style suffix: keeps every shot visually consistent and raises prompt
    # quality above the bare video title (title-only prompts made mushy,
    # inconsistent frames).
    style = ("cinematic photograph, rich detail, soft natural lighting, "
             "shallow depth of field, high quality, no text, no watermark, no logo")
    for i in range(num_images):
        varied_prompt = f"{prompt}, shot {i+1}, different angle, {style}"
        try:
            path = generate_image(varied_prompt, channel)
            image_paths.append(path)
        except Exception as e:
            print(f"[ERROR] Failed to generate image {i+1}: {e}")
            break
    
    print(f"[VISUALS] Generated {len(image_paths)}/{num_images} images")
    return image_paths


def generate_full_audio(script: str, channel: str) -> str:
    clean_script = script.strip().replace("\n", " ")
    
    # XTTS-v2 has character limits; chunk long scripts for TTS
    MAX_CHARS = 4000
    
    # Use offline/fallback full-audio path for reliability
    return generate_voice(clean_script[:12000], channel)


if __name__ == "__main__":
    print("=" * 50)
    print("MEDIA GENERATOR - TEST MODE")
    print("=" * 50)
    
    test_script = "Welcome to Aria Future. Today we're going to explore three AI tools that feel illegal to know. Let's dive in."
    
    # Test image with fallback chain
    try:
        img = generate_image("modern luxury apartment interior", "channel_1")
        print(f"[SUCCESS] Image: {img}")
    except Exception as e:
        print(f"[ERROR] Image failed: {e}")
    
    # Test voice with fallback chain
    try:
        audio = generate_voice(test_script, "channel_1")
        print(f"[SUCCESS] Voice: {audio}")
    except Exception as e:
        print(f"[ERROR] Voice failed: {e}")
    
    print("=" * 50)
    print("TEST COMPLETE")
    print("=" * 50)
