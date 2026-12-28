"""
video_assembler.py
------------------
Stitches AI images, voiceover, and subtitles into final videos.
Uses MoviePy 2.x + FFmpeg for assembly.

Outputs:
- 1920x1080 (Long-form)
- 1080x1920 (Shorts/Reels)

Notes:
- Uses PIL-based text rendering (NO ImageMagick dependency)
- Compatible with moviepy 2.x (imports from moviepy, not moviepy.editor)
"""

import os
import json
from pathlib import Path
from datetime import datetime
from typing import List, Optional
from moviepy import (
    ImageClip,
    AudioFileClip,
    CompositeVideoClip,
    CompositeAudioClip,
    concatenate_videoclips,
    VideoFileClip,
    afx,
)
from PIL import Image, ImageDraw, ImageFont

DATA_DIR = Path(__file__).parent.parent / "data"
IMAGES_DIR = DATA_DIR / "images"
AUDIO_DIR = DATA_DIR / "audio"
VIDEOS_DIR = DATA_DIR / "videos"
SUBTITLES_DIR = DATA_DIR / "subtitles"
ASSETS_DIR = Path(__file__).parent.parent / "assets"
FONTS_DIR = ASSETS_DIR / "fonts"

VIDEOS_DIR.mkdir(parents=True, exist_ok=True)
SUBTITLES_DIR.mkdir(parents=True, exist_ok=True)

# Video settings
LONG_FORM_SIZE = (1920, 1080)
SHORTS_SIZE = (1080, 1920)
FPS = 30
IMAGE_DURATION = 5  # seconds per image
WATERMARK_TEXT = "AI"


def _get_font(size: int):
    """Load a bold font, falling back to default if unavailable."""
    for font_path in [
        FONTS_DIR / "arial.ttf",
        "arial.ttf",
        "DejaVuSans-Bold.ttf",
    ]:
        try:
            return ImageFont.truetype(str(font_path), size)
        except Exception:
            continue
    try:
        return ImageFont.truetype("arial", size)
    except Exception:
        return ImageFont.load_default()


def _make_text_png(text: str, output_size: tuple, fontsize: int = 48,
                    color: str = "white", stroke: bool = True) -> ImageClip:
    """
    Render text to a transparent PNG using PIL (no ImageMagick needed).
    
    Args:
        text: Text to render
        output_size: (width, height) of the canvas
        fontsize: Font size
        color: Text color
        stroke: Whether to add black outline
    
    Returns:
        ImageClip with transparent background
    """
    from PIL import Image as PILImage
    from moviepy import ImageClip as MPImageClip
    
    img = PILImage.new("RGBA", output_size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    font = _get_font(fontsize)
    
    # Wrap text to fit width
    max_width = int(output_size[0] * 0.85)
    words = text.split()
    lines = []
    current_line = []
    
    for word in words:
        test_line = " ".join(current_line + [word])
        bbox = draw.textbbox((0, 0), test_line, font=font)
        if bbox[2] - bbox[0] <= max_width or not current_line:
            current_line.append(word)
        else:
            lines.append(" ".join(current_line))
            current_line = [word]
    
    if current_line:
        lines.append(" ".join(current_line))
    
    # Draw each line centered
    line_height = fontsize + 10
    total_height = len(lines) * line_height
    start_y = (output_size[1] - total_height) // 2
    
    for i, line in enumerate(lines):
        bbox = draw.textbbox((0, 0), line, font=font)
        text_width = bbox[2] - bbox[0]
        x = (output_size[0] - text_width) // 2
        y = start_y + i * line_height
        
        if stroke:
            # Outline
            for dx in range(-3, 4):
                for dy in range(-3, 4):
                    if dx * dx + dy * dy <= 9:
                        draw.text((x + dx, y + dy), line, font=font, fill="black")
        
        draw.text((x, y), line, font=font, fill=color)
    
    # Save to temp file
    temp_path = str(SUBTITLES_DIR / f"text_{datetime.now().strftime('%H%M%S_%f')}.png")
    img.save(temp_path)
    
    clip = MPImageClip(temp_path).with_duration(1)
    clip._temp_path = temp_path
    return clip


def _ken_burns(clip, output_size: tuple, zoom_from: float = 1.0, zoom_to: float = 1.12):
    """
    Apply a slow Ken Burns zoom (start zoom_from, end zoom_to) so a static
    image appears to be in motion. The moving clip is centered on an
    output_size canvas so the final frame is always exactly output_size.
    """
    from moviepy import vfx, CompositeVideoClip
    try:
        # Fit to canvas first, then zoom over time
        resized = clip.resized(output_size)
        moving = resized.with_effects(
            [vfx.Resize(lambda t: zoom_from + (zoom_to - zoom_from) * (t / max(clip.duration, 1e-3)))]
        )
        canvas = CompositeVideoClip([moving.with_position("center")], size=output_size)
        canvas = canvas.with_duration(clip.duration)
        return canvas
    except Exception as e:
        print(f"[WARN] Ken Burns failed, using static resize: {e}")
        return clip.resized(output_size)


def load_images(
    image_paths: List[str],
    durations: Optional[List[float]] = None,
) -> List[ImageClip]:
    """
    Load images and create clips.

    Args:
        image_paths: List of image file paths
        durations: Optional per-image durations (seconds). Falls back to
            IMAGE_DURATION for missing/None entries.

    Returns:
        List of ImageClip objects
    """
    clips = []

    for i, path in enumerate(image_paths):
        if os.path.exists(path):
            try:
                dur = IMAGE_DURATION
                if durations and i < len(durations) and durations[i]:
                    dur = max(1.0, float(durations[i]))
                clip = ImageClip(path).with_duration(dur)
                clips.append(clip)
            except Exception as e:
                print(f"[WARN] Failed to load image {path}: {e}")

    print(f"[IMAGES] Loaded {len(clips)} image clips")
    return clips


def _audio_duration(path: str) -> float:
    """Duration of an audio file via ffprobe (0.0 when unavailable)."""
    try:
        import subprocess
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "csv=p=0", str(path)],
            capture_output=True, text=True, timeout=30)
        return float((r.stdout or "0").strip() or 0)
    except Exception:
        return 0.0


def compute_shot_durations(
    audio_path: str,
    n_images: int,
    min_shot: float = 2.5,
) -> Optional[List[float]]:
    """
    Sentence-aligned shot pacing: cut images at sentence ends / speech
    pauses (from the edge-tts word sidecar) instead of a flat IMAGE_DURATION.

    Returns a list of n_images durations summing to the audio duration,
    or None when word timings are unavailable (caller keeps old behavior).

    WHY IT MATTERS: a cut that lands mid-sentence or right after a hook
    reads as amateur; cutting on natural pauses makes the video feel edited.
    """
    if n_images <= 1:
        return None
    try:
        from subtitle_timing import load_word_timings
        words = load_word_timings(audio_path)
        if not words:
            return None
        total = _audio_duration(audio_path)
        if total <= 0:
            total = float(words[-1]["end"]) + 0.5
        if total < n_images * min_shot:
            return None  # too short to pace; uniform is safer

        # Candidate cut points: sentence ends and pauses >= 0.45s.
        cands: List[float] = []
        for i, w in enumerate(words):
            ends_sent = w["text"].rstrip().endswith((".", "!", "?"))
            nxt = words[i + 1] if i + 1 < len(words) else None
            pause = (nxt["start"] - w["end"]) if nxt else 999.0
            if ends_sent or pause >= 0.45:
                cands.append(min(w["end"] + 0.2,
                                 (w["end"] + nxt["start"]) / 2 if nxt else w["end"] + 0.2))
        if not cands:
            return None

        ideal = total / n_images
        cuts = [0.0]
        for k in range(1, n_images):
            target = ideal * k
            best = min(cands, key=lambda c: abs(c - target))
            cut = best if abs(best - target) <= ideal * 0.45 else target
            # Keep shots >= min_shot apart and leave room for the rest.
            lo = cuts[-1] + min_shot
            hi = total - min_shot * (n_images - k)
            cuts.append(min(max(cut, lo), hi) if hi >= lo else target)
        cuts.append(total)

        durations = [round(cuts[i + 1] - cuts[i], 2) for i in range(n_images)]
        # Force an exact sum so video.duration == audio.duration (no loop/subclip).
        durations[-1] = round(max(min_shot, total - sum(durations[:-1])), 2)
        print(f"[PACING] {n_images} shots snapped to sentence/pause boundaries "
              f"(audio {total:.1f}s, shots {durations[0]}-{max(durations)}s)")
        return durations
    except Exception as e:
        print(f"[PACING] Shot pacing skipped ({str(e)[:120]}) - uniform timing")
        return None


def _ensure_music_bed() -> Optional[Path]:
    """
    Return the path to a calm ambient music loop, generating it once with
    numpy when missing (no external asset/license needed, $0).

    The bed is ~-16 dB under the voice when mixed (see MUSIC_BED_VOLUME),
    so it reads as production value rather than a competing track.
    """
    bed = ASSETS_DIR / "music" / "bed.wav"
    try:
        if bed.exists() and bed.stat().st_size > 10000:
            return bed
        import numpy as np
        import wave

        sr = 44100
        dur = 64.0  # 4 x 16s chords
        t = np.arange(int(sr * dur)) / sr
        # Warm ambient progression: Am9 -> Fmaj9 -> Cmaj7 -> G6.
        chords = [
            [220.00, 261.63, 329.63, 493.88],
            [174.61, 261.63, 329.63, 440.00],
            [261.63, 329.63, 392.00, 493.88],
            [196.00, 246.94, 293.66, 392.00],
        ]
        seg = dur / len(chords)
        mix = np.zeros_like(t)
        for ci, chord in enumerate(chords):
            start = ci * seg
            mask = (t >= start) & (t < start + seg)
            local = t[mask] - start
            # 2s attack/release so chord changes never click.
            env = np.clip(np.minimum(local / 2.0, (seg - local) / 2.0), 0, 1)
            sig = np.zeros_like(local)
            for f in chord:
                sig += np.sin(2 * np.pi * f * local) * 0.5
                sig += np.sin(2 * np.pi * f * 1.003 * local + 1.7) * 0.3
                sig += np.sin(2 * np.pi * f * 2.0 * local + 0.6) * 0.08
            mix[mask] = sig * env / len(chord)
        # Slow global swell so the bed "breathes".
        mix *= 0.85 + 0.15 * np.sin(2 * np.pi * t / 16.0)
        peak = float(np.max(np.abs(mix))) or 1.0
        mix = mix / peak * 0.5

        # Stereo width: tiny delay on the right channel.
        delay = int(sr * 0.02)
        right = np.roll(mix, delay)
        right[:delay] = 0.0
        pcm = (np.stack([mix, right], axis=1) * 32767).astype(np.int16)

        bed.parent.mkdir(parents=True, exist_ok=True)
        with wave.open(str(bed), "wb") as w:
            w.setnchannels(2)
            w.setsampwidth(2)
            w.setframerate(sr)
            w.writeframes(pcm.tobytes())
        print(f"[MUSIC] Generated ambient bed: {bed.name} ({dur:.0f}s)")
        return bed
    except Exception as e:
        print(f"[MUSIC] Bed unavailable ({str(e)[:120]}) - voice only")
        return None


# Music sits well under narration: ~-16 dB relative to the voice track.
MUSIC_BED_VOLUME = 0.15


def create_video_from_images(
    image_paths: List[str],
    output_size: tuple = LONG_FORM_SIZE,
    durations: Optional[List[float]] = None,
) -> Optional[CompositeVideoClip]:
    """
    Create video from images with proper sizing + Ken Burns motion + crossfades
    so slides aren't a static slideshow.
    
    Args:
        image_paths: List of image paths
        output_size: Target video size (width, height)
        durations: Optional per-image durations for sentence-aligned pacing
    
    Returns:
        CompositeVideoClip or None
    """
    clips = load_images(image_paths, durations=durations)
    
    if not clips:
        print("[ERROR] No image clips loaded")
        return None
    
    resized_clips = []
    for i, clip in enumerate(clips):
        try:
            # Alternate zoom direction for visual variety
            if i % 2 == 0:
                moving = _ken_burns(clip, output_size, zoom_from=1.0, zoom_to=1.12)
            else:
                moving = _ken_burns(clip, output_size, zoom_from=1.12, zoom_to=1.0)
            resized_clips.append(moving)
        except Exception as e:
            print(f"[WARN] Failed to resize clip: {e}")
            try:
                resized_clips.append(clip.resized(output_size))
            except Exception:
                continue
    
    if not resized_clips:
        print("[ERROR] All clips failed to resize")
        return None
    
    # Crossfade between slides so cuts aren't hard
    from moviepy import vfx
    crossfade = 0.5
    clips_out = []
    for i, c in enumerate(resized_clips):
        if i < len(resized_clips) - 1:
            c = c.with_effects([vfx.CrossFadeOut(crossfade)])
        clips_out.append(c)
    
    return concatenate_videoclips(clips_out, method="compose")


def add_subtitles(
    video: CompositeVideoClip,
    subtitle_text: str,
    output_size: tuple = LONG_FORM_SIZE,
    audio_path: Optional[str] = None,
) -> CompositeVideoClip:
    """
    Add styled subtitles to video using PIL-rendered text.

    Uses REAL speech timing (whisper transcription of the audio) when audio_path
    is provided; falls back to evenly-spaced chunks when whisper isn't available
    or for shorts (fast).

    Args:
        video: Input video clip
        subtitle_text: Full subtitle text
        output_size: Video size for positioning
        audio_path: Optional path to the voiceover audio (for speech-timed captions)

    Returns:
        Video with subtitles
    """
    if not subtitle_text:
        return video
    
    try:
        # Real speech timing when we have the audio + whisper is available
        if audio_path:
            from subtitle_timing import get_timed_subtitles
            subtitle_chunks = get_timed_subtitles(audio_path, subtitle_text[:3000])
        else:
            words = subtitle_text.split()
            chunk_size = 8
            subtitle_chunks = [{
                "start": i * 3.0,
                "end": (i + 1) * 3.0,
                "text": " ".join(words[i:i + chunk_size]),
            } for i in range(0, len(words), chunk_size)]

        subtitle_clips = []
        subtitle_height = 200
        subtitle_size = (output_size[0], subtitle_height)
        
        for chunk in subtitle_chunks:
            start_time = chunk["start"]
            chunk_duration = max(0.5, chunk["end"] - chunk["start"])
            
            if start_time >= video.duration:
                break
            
            try:
                txt_clip = _make_text_png(chunk["text"], subtitle_size, fontsize=44)
                txt_clip = txt_clip.with_duration(min(chunk_duration, video.duration - start_time))
                # Position at bottom center
                y_pos = output_size[1] - subtitle_height - 60
                txt_clip = txt_clip.with_position(("center", y_pos))
                txt_clip = txt_clip.with_start(start_time)
                subtitle_clips.append(txt_clip)
            except Exception as e:
                print(f"[WARN] Failed to create subtitle clip: {e}")
                continue
        
        if subtitle_clips:
            return CompositeVideoClip([video] + subtitle_clips)
    
    except Exception as e:
        print(f"[WARN] Subtitle addition failed: {e}")
    
    return video


def add_watermark(
    video: CompositeVideoClip,
    output_size: tuple = LONG_FORM_SIZE,
) -> CompositeVideoClip:
    """
    Add AI watermark to video (Instagram requirement).
    
    Args:
        video: Input video clip
        output_size: Video size
    
    Returns:
        Video with watermark
    """
    try:
        watermark = _make_text_png("AI", (200, 100), fontsize=48)
        watermark = watermark.with_duration(video.duration)
        watermark = watermark.with_opacity(0.7)
        
        margin = 30
        watermark = watermark.with_position((
            output_size[0] - 200 - margin,
            output_size[1] - 100 - margin,
        ))
        
        return CompositeVideoClip([video, watermark])
    
    except Exception as e:
        print(f"[WARN] Watermark addition failed: {e}")
        return video


def generate_thumbnail(
    image_path: str,
    title: str,
    output_path: str,
    output_size: tuple = LONG_FORM_SIZE,
) -> str:
    """
    Generate thumbnail from best SDXL image + text overlay.
    
    Args:
        image_path: Path to source image
        title: Video title for thumbnail
        output_path: Where to save thumbnail
        output_size: Thumbnail size
    
    Returns:
        Path to saved thumbnail
    """
    try:
        img = Image.open(image_path).convert("RGB")
        
        img = img.resize(output_size, Image.LANCZOS)
        
        from PIL import ImageEnhance
        enhancer = ImageEnhance.Brightness(img)
        img = enhancer.enhance(0.7)
        
        draw = ImageDraw.Draw(img)
        font_size = 80
        font = _get_font(font_size)
        
        # Wrap text
        max_chars = 20
        lines = []
        words = title.split()
        current_line = []
        
        for word in words:
            if len(" ".join(current_line + [word])) <= max_chars:
                current_line.append(word)
            else:
                lines.append(" ".join(current_line))
                current_line = [word]
        
        if current_line:
            lines.append(" ".join(current_line))
        
        text_y = output_size[1] // 2 - (len(lines) * font_size) // 2
        
        for line in lines:
            bbox = draw.textbbox((0, 0), line, font=font)
            text_width = bbox[2] - bbox[0]
            text_x = (output_size[0] - text_width) // 2
            
            # Black outline
            for dx in range(-3, 4):
                for dy in range(-3, 4):
                    if dx * dx + dy * dy <= 9:
                        draw.text((text_x + dx, text_y + dy), line, font=font, fill="black")
            
            # White text
            draw.text((text_x, text_y), line, font=font, fill="yellow")
            text_y += font_size + 10
        
        img.save(output_path, quality=95)
        print(f"[THUMBNAIL] Saved: {output_path}")
        return output_path
    
    except Exception as e:
        print(f"[ERROR] Thumbnail generation failed: {e}")
        return ""


def splice_host_clips(
    video: CompositeVideoClip,
    host_clips: List[str],
    output_size: tuple = LONG_FORM_SIZE,
) -> CompositeVideoClip:
    """
    Splice talking-host segments into the video:
      - First host clip becomes the INTRO (host introduces the topic)
      - Remaining host clips become transitions (spliced every ~90s)
      Returns a concatenated video with host segments interleaved.

    host_clips: list of paths. Each can be an animated MP4 (SadTalker) or
    a static image (fallback). STATIC images are SKIPPED: they carry no audio
    and prepending them creates a silent dead-zone before the voiceover
    ("video plays, then audio starts" bug). Only animated MP4 clips that have
    their own audio are spliced.
    """
    if not host_clips:
        return video

    segments = []
    for p in host_clips:
        if p.lower().endswith(".mp4"):
            try:
                segments.append(VideoFileClip(p))
            except Exception as e:
                print(f"[WARN] Host MP4 load failed, skipping: {e}")
        else:
            print(f"[HOST] Skipping static host clip (no audio): {Path(p).name}")

    if not segments:
        return video

    # Resize the base video AND host segments to a common size for splicing
    host = []
    for h in segments:
        try:
            h = h.resized(output_size)
            host.append(h)
        except Exception as e:
            print(f"[WARN] Host clip resize failed: {e}")

    if not host:
        return video

    total = [host[0], video]  # intro host, then main video
    # Extra host clips become transitions. We splice them by splitting the main
    # video into N equal chunks and interleaving host segments.
    n_trans = len(host) - 1
    if n_trans > 0:
        main = video
        chunk = main.duration / n_trans
        pieces = []
        for i in range(n_trans):
            part = main.subclipped(i * chunk, min((i + 1) * chunk, main.duration))
            pieces.append(part)
            pieces.append(host[i + 1])
        total = [host[0]] + pieces

    print(f"[HOST] Splice complete: intro + {n_trans} transition(s)")
    return concatenate_videoclips(total, method="compose")


def assemble_video(
    image_paths: List[str],
    audio_path: str,
    subtitle_text: str,
    channel: str,
    output_size: tuple = LONG_FORM_SIZE,
    is_short: bool = False,
    host_clips: List[str] = None,
) -> str:
    """
    Complete video assembly pipeline.
    
    Args:
        image_paths: List of image paths
        audio_path: Path to voiceover audio
        subtitle_text: Full subtitle text
        channel: Channel identifier
        output_size: Target video size
        is_short: Whether this is a Short/Reel
        host_clips: Optional talking-host segments (intro + transitions)

    Returns:
        Path to assembled video
    """
    print(f"\n{'='*60}")
    print(f"VIDEO ASSEMBLY")
    print(f"Channel: {channel}")
    print(f"Type: {'Short' if is_short else 'Long-form'}")
    print(f"{'='*60}")
    
    print("\n[1/5] Creating video from images...")
    # Sentence-aligned shot pacing when word timings exist (else uniform).
    durations = None
    if audio_path and os.path.exists(audio_path):
        durations = compute_shot_durations(audio_path, len(image_paths))
    video = create_video_from_images(image_paths, output_size, durations=durations)
    
    if video is None:
        raise Exception("Failed to create video from images")
    
    print(f"[1/5] Video duration: {video.duration}s")
    
    print("[2/5] Adding audio...")
    if os.path.exists(audio_path):
        try:
            audio = AudioFileClip(audio_path)
            
            # Loop video if audio is longer
            if audio.duration > video.duration:
                loops_needed = int(audio.duration / video.duration) + 1
                video = concatenate_videoclips([video] * loops_needed, method="compose")
                video = video.subclipped(0, audio.duration)

            # Soft ambient bed under the voice (~-16 dB): generated once
            # with numpy, looped to the voice length, faded at the edges.
            tracks = [audio]
            bed_path = _ensure_music_bed()
            if bed_path:
                try:
                    bed = AudioFileClip(str(bed_path))
                    bed = bed.with_effects([
                        afx.AudioLoop(duration=audio.duration),
                        afx.MultiplyVolume(MUSIC_BED_VOLUME),
                        afx.AudioFadeIn(1.5),
                        afx.AudioFadeOut(2.0),
                    ])
                    tracks.append(bed)
                    print(f"[2/5] Music bed mixed at volume {MUSIC_BED_VOLUME}")
                except Exception as e:
                    print(f"[WARN] Music bed skipped: {str(e)[:120]}")

            video = video.with_audio(CompositeAudioClip(tracks))
            print(f"[2/5] Audio added: {audio.duration}s")
        except Exception as e:
            print(f"[WARN] Audio addition failed: {e}")
    else:
        print(f"[WARN] Audio file not found: {audio_path}")
    
    print("[3/5] Adding host segments (intro + transitions)...")
    if host_clips:
        try:
            video = splice_host_clips(video, host_clips, output_size)
            print(f"[3/5] Host spliced: {len(host_clips)} segment(s)")
        except Exception as e:
            print(f"[WARN] Host splice failed: {e}")
    
    print("[4/5] Adding subtitles...")
    if subtitle_text:
        video = add_subtitles(
            video,
            subtitle_text if not is_short else subtitle_text[:200],
            output_size,
            audio_path=audio_path if not is_short else None,
        )
    
    print("[5/5] Adding watermark...")
    if is_short:
        video = add_watermark(video, output_size)
    
    print("[5/5] Exporting video...")
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    video_type = "short" if is_short else "longform"
    filename = f"{channel}_{video_type}_{timestamp}.mp4"
    output_path = str(VIDEOS_DIR / filename)
    
    # 'medium' made the 8-minute 1080p export take ~2 hours of the runner's
    # time (long-form runs were landing at 117-121 minutes, right at the job
    # timeout). 'veryfast' is ~2-2.5x quicker at the same CRF with only a
    # marginal quality difference for this content; shorts keep 'fast'.
    # crf17 (vs x264 default crf23): YouTube re-encodes uploads, so a
    # cleaner source visibly reduces banding/smearing on gradients.
    video.write_videofile(
        output_path,
        fps=FPS,
        codec="libx264",
        audio_codec="aac",
        threads=4,
        preset="veryfast" if not is_short else "fast",
        ffmpeg_params=["-crf", "17"],
        logger=None,
    )
    
    video.close()
    
    print(f"\n[COMPLETE] Video saved: {output_path}")
    return output_path


def create_short_from_longform(
    longform_path: str,
    subtitle_text: str,
    channel: str,
    start_time: int = 0,
) -> str:
    """
    Create a 60-second Short from long-form video.
    
    Args:
        longform_path: Path to long-form video
        subtitle_text: Subtitle text
        channel: Channel identifier
        start_time: Start time in seconds for clip
    
    Returns:
        Path to Short video
    """
    print(f"\n[SHORT] Creating Short from {longform_path}")
    
    try:
        video = VideoFileClip(longform_path)
        
        end_time = min(start_time + 60, video.duration)
        short = video.subclipped(start_time, end_time)
        
        # Resize to vertical (9:16) - crop center
        short = short.resized(SHORTS_SIZE)
        
        short = add_watermark(short, SHORTS_SIZE)
        
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        filename = f"{channel}_short_{timestamp}.mp4"
        output_path = str(VIDEOS_DIR / filename)
        
        short.write_videofile(
            output_path,
            fps=FPS,
            codec="libx264",
            audio_codec="aac",
            threads=2,
            preset="fast",
            ffmpeg_params=["-crf", "17"],
            logger=None,
        )
        
        video.close()
        short.close()
        
        print(f"[SHORT] Saved: {output_path}")
        return output_path
    
    except Exception as e:
        print(f"[ERROR] Short creation failed: {e}")
        return ""


# Quick test
if __name__ == "__main__":
    print("=" * 60)
    print("VIDEO ASSEMBLER - TEST MODE")
    print("=" * 60)
    
    # Create test images
    test_images = []
    for i in range(3):
        img = Image.new("RGB", (1024, 1024), color=(50, 50, 100 + i * 50))
        img_path = str(IMAGES_DIR / f"test_{i}.png")
        img.save(img_path)
        test_images.append(img_path)
    
    print("[TEST] Created 3 test images")
    print("[TEST] Run with real audio/images for full test")
    
    print("=" * 60)
    print("TEST COMPLETE")
    print("=" * 60)
