"""
Script Extractor Module (Speech-to-Text & Subtitle Generation)
Powered exclusively by Groq Free-Tier Whisper API (`whisper-large-v3-turbo` / `whisper-large-v3`)
with Multi-Key Auto-Rotation and optional embedded subtitle extraction.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass
from typing import Callable, List, Optional


@dataclass
class SubtitleSegment:
    start: float
    end: float
    text: str


def seconds_to_srt_timestamp(seconds: float) -> str:
    """
    Convert a duration in seconds to standard SRT timestamp format:
    HH:MM:SS,mmm (e.g. 00:01:23,456)
    """
    total_ms = max(0, int(round(seconds * 1000)))
    hours = total_ms // 3600000
    remainder = total_ms % 3600000
    minutes = remainder // 60000
    remainder = remainder % 60000
    secs = remainder // 1000
    millis = remainder % 1000
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"


class ScriptExtractor:
    """
    Video Script & Subtitle (SRT) Extractor using Groq Free-Tier Whisper API.
    """

    def __init__(
        self,
        model_size: str = "base",
        default_language: str = "en-US",
        device: str = "auto",
        antigravity_client=None,
    ):
        self.model_size = model_size
        self.default_language = default_language
        self.device = device
        if antigravity_client is None:
            try:
                from .antigravity_client import AntigravityClient
                antigravity_client = AntigravityClient()
            except Exception:
                antigravity_client = None
        self.antigravity_client = antigravity_client

    def warmup(self):
        """No-op warmup for API-only transcription."""
        return

    def get_available_engine(self) -> str:
        """Return 'google-ai' when Gmail account is connected, else 'none'."""
        if self.antigravity_client and self.antigravity_client.is_connected():
            return "google-ai"
        return "none"

    def extract_script_to_srt(
        self,
        video_path: str,
        output_srt_path: Optional[str] = None,
        language: Optional[str] = None,
        on_progress: Optional[Callable[[str, int], None]] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> str:
        """
        Extract spoken script from video via Groq Free Whisper API and format into .srt.
        """
        if not os.path.exists(video_path):
            raise FileNotFoundError(f"Video file not found: {video_path}")

        if cancel_check and cancel_check():
            raise InterruptedError("Script extraction cancelled before execution.")

        from .video_engine import VideoEngine
        ve = VideoEngine()

        # Fast-path: extract embedded text subtitles if the video container already includes them
        try:
            sub_tmp = os.path.join(ve.temp_dir, f"embedded_{int(time.time() * 1000)}.srt")
            cmd_sub = [ve.ffmpeg_path, "-nostdin", "-loglevel", "error", "-i", video_path, "-map", "0:s:0", "-y", sub_tmp]
            subprocess.run(cmd_sub, capture_output=True, creationflags=0x08000000)
            if os.path.exists(sub_tmp) and os.path.getsize(sub_tmp) > 30:
                with open(sub_tmp, "r", encoding="utf-8", errors="replace") as f_sub:
                    emb_srt = f_sub.read().strip()
                try:
                    os.remove(sub_tmp)
                except Exception:
                    pass
                if emb_srt and "-->" in emb_srt:
                    if output_srt_path:
                        os.makedirs(os.path.dirname(os.path.abspath(output_srt_path)), exist_ok=True)
                        with open(output_srt_path, "w", encoding="utf-8") as f_out:
                            f_out.write(emb_srt)
                    if on_progress:
                        on_progress("Extracted embedded subtitles! ðŸŽ‰", 100)
                    return emb_srt
            elif os.path.exists(sub_tmp):
                try:
                    os.remove(sub_tmp)
                except Exception:
                    pass
        except Exception:
            pass

        if not (self.antigravity_client and self.antigravity_client.is_connected()):
            raise RuntimeError(
                "Google Account is not connected!\n\n"
                "Please click the Key icon and sign in with your Gmail account."
            )

        if on_progress:
            on_progress("Extracting audio track for transcription...", 10)

        temp_wav = os.path.join(ve.temp_dir, f"transcribe_{int(time.time())}.wav")
        extracted_wav = ve.extract_audio(video_path, temp_wav, enhance_speech=False, cancel_check=cancel_check)

        if not extracted_wav or not os.path.exists(extracted_wav) or os.path.getsize(extracted_wav) == 0:
            raise RuntimeError(
                "Failed to extract audio track from video.\n"
                "Please verify that FFmpeg is available in bin/ or in your system PATH."
            )

        try:
            srt_content = self._transcribe_antigravity(
                extracted_wav, ve, language, on_progress, cancel_check=cancel_check
            )
        finally:
            if temp_wav and os.path.exists(temp_wav):
                try:
                    os.remove(temp_wav)
                except Exception:
                    pass

        if not srt_content or not srt_content.strip():
            raise RuntimeError("Speech transcription returned no speech segments.")

        if output_srt_path:
            try:
                os.makedirs(os.path.dirname(os.path.abspath(output_srt_path)), exist_ok=True)
                with open(output_srt_path, "w", encoding="utf-8") as f:
                    f.write(srt_content)
            except Exception:
                alt_dir = os.path.dirname(os.path.abspath(video_path))
                alt_path = os.path.join(alt_dir, os.path.basename(output_srt_path))
                with open(alt_path, "w", encoding="utf-8") as f:
                    f.write(srt_content)

        if on_progress:
            on_progress("Transcription complete", 100)

        return srt_content

    def _transcribe_antigravity(
        self,
        audio_path: str,
        video_engine,
        language: Optional[str],
        on_progress: Optional[Callable[[str, int], None]],
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> str:
        """Transcribe audio independently using connected Antigravity OAuth account."""
        if not (self.antigravity_client and self.antigravity_client.is_connected()):
            return ""
        if cancel_check and cancel_check():
            raise InterruptedError("Antigravity transcription cancelled.")
        if on_progress:
            on_progress("Transcribing speech...", 30)

        temp_mp3 = os.path.join(video_engine.temp_dir, f"ag_{int(time.time() * 1000)}.mp3")
        try:
            import wave
            total_dur = 0.0
            try:
                with wave.open(audio_path, "rb") as wf:
                    total_dur = wf.getnframes() / float(max(1, wf.getframerate()))
            except Exception:
                total_dur = 0.0

            eff_lang = language.split("-")[0].lower() if language and language.strip() else "auto"
            chunk_sec = 60.0
            if total_dur > 75.0:
                offsets = []
                cur = 0.0
                while cur < total_dur - 0.5:
                    offsets.append(cur)
                    cur += chunk_sec
            else:
                offsets = [0.0]

            all_segs: List[Dict[str, Any]] = []
            for ci, offset in enumerate(offsets):
                if cancel_check and cancel_check():
                    raise InterruptedError("Antigravity transcription cancelled.")
                if on_progress:
                    pct = 30 + int((ci / max(1, len(offsets))) * 50)
                    on_progress(f"Transcribing speech ({ci + 1}/{len(offsets)})...", pct)

                dur_arg = min(chunk_sec, total_dur - offset) if total_dur > 0 else None
                cmd_mp3 = [
                    video_engine.ffmpeg_path, "-nostdin", "-loglevel", "error",
                ]
                if len(offsets) > 1:
                    cmd_mp3.extend(["-ss", f"{offset:.3f}", "-t", f"{chunk_sec:.3f}"])
                cmd_mp3.extend([
                    "-i", audio_path,
                    "-ar", "16000", "-ac", "1", "-b:a", "64k", "-y", temp_mp3
                ])
                subprocess.run(cmd_mp3, capture_output=True, creationflags=0x08000000)

                upload_path = temp_mp3 if (os.path.exists(temp_mp3) and os.path.getsize(temp_mp3) > 100) else audio_path
                mime_type = "audio/mpeg" if upload_path == temp_mp3 else "audio/wav"
                with open(upload_path, "rb") as af:
                    audio_bytes = af.read()

                segs = self.antigravity_client.transcribe_audio_to_segments(
                    audio_bytes=audio_bytes,
                    mime_type=mime_type,
                    language=eff_lang,
                    max_duration=dur_arg,
                    cancel_check=cancel_check,
                )
                for s in segs:
                    st = offset + s["start"]
                    en = offset + s["end"]
                    if total_dur > 0:
                        if st >= total_dur:
                            continue
                        en = min(total_dur, en)
                    if all_segs and st < all_segs[-1]["end"]:
                        st = all_segs[-1]["end"]
                    if en <= st:
                        en = st + 0.3
                    all_segs.append({"start": st, "end": en, "text": s["text"]})

            if on_progress:
                on_progress("Formatting short-line subtitles...", 85)

            srt_entries: List[str] = []
            for idx, s in enumerate(all_segs, start=1):
                srt_entries.append(
                    f"{idx}\n{seconds_to_srt_timestamp(s['start'])} --> {seconds_to_srt_timestamp(s['end'])}\n{s['text']}\n"
                )
            return "\n".join(srt_entries)
        finally:
            if os.path.exists(temp_mp3):
                try:
                    os.remove(temp_mp3)
                except Exception:
                    pass

