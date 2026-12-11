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
        api_key_manager=None,
    ):
        self.model_size = model_size
        self.default_language = default_language
        self.device = device
        if api_key_manager is None:
            from .api_keys import ApiKeyManager
            api_key_manager = ApiKeyManager()
        self.api_key_manager = api_key_manager

    def warmup(self):
        """No-op warmup for API-only transcription."""
        return

    def get_available_engine(self) -> str:
        """Return 'groq-whisper' when at least one Groq API key is configured, else 'none'."""
        if self.api_key_manager and self.api_key_manager.has_groq_keys():
            return "groq-whisper"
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
                        on_progress("Extracted embedded subtitles! 🎉", 100)
                    return emb_srt
            elif os.path.exists(sub_tmp):
                try:
                    os.remove(sub_tmp)
                except Exception:
                    pass
        except Exception:
            pass

        if not (self.api_key_manager and self.api_key_manager.has_groq_keys()):
            raise RuntimeError(
                "No Groq API key configured!\n\n"
                "Please click the 🔑 button and add at least one free Groq API key\n"
                "from https://console.groq.com/keys"
            )

        if on_progress:
            on_progress("Extracting audio track for Groq Whisper API...", 10)

        temp_wav = os.path.join(ve.temp_dir, f"transcribe_{int(time.time())}.wav")
        extracted_wav = ve.extract_audio(video_path, temp_wav, enhance_speech=False, cancel_check=cancel_check)

        if not extracted_wav or not os.path.exists(extracted_wav) or os.path.getsize(extracted_wav) == 0:
            raise RuntimeError(
                "Failed to extract audio track from video.\n"
                "Please verify that FFmpeg is available in bin/ or in your system PATH."
            )

        try:
            srt_content = self._transcribe_groq_api(
                extracted_wav,
                ve,
                language,
                on_progress,
                cancel_check=cancel_check,
            )
        finally:
            if temp_wav and os.path.exists(temp_wav):
                try:
                    os.remove(temp_wav)
                except Exception:
                    pass

        if not srt_content or not srt_content.strip():
            raise RuntimeError("Groq Whisper API returned no speech segments.")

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
            on_progress("Groq Whisper transcription complete! 🎉", 100)

        return srt_content

    def _transcribe_groq_api(
        self,
        audio_path: str,
        video_engine,
        language: Optional[str],
        on_progress: Optional[Callable[[str, int], None]],
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> str:
        """
        Transcribe audio using Groq Free-Tier Whisper API (`whisper-large-v3-turbo` primary,
        `whisper-large-v3` fallback).
        Follows GitHub community best practices for Groq Whisper:
        - Clean 16kHz mono audio (no aggressive filters, 128k MP3 only if > 20MB)
        - Explicit ISO-639-1 `language="en"` to prevent cross-language drift
        - No `prompt` injection (prevents Whisper from hallucinating filename/prompt text during pauses)
        - Default Groq temperature fallback (prevents decoder lockups on tricky 30s windows)
        - Intact word-level timestamp grouping (never drops words mid-sentence)
        """
        keys = self.api_key_manager.get_groq_keys() if self.api_key_manager else []
        if not keys:
            return ""

        if cancel_check and cancel_check():
            raise InterruptedError("Groq transcription cancelled.")

        if on_progress:
            on_progress("Transcribing via Groq Whisper API...", 30)

        upload_path = audio_path
        temp_audio = None
        try:
            # Groq free-tier limit is 25MB; compress to clean 128kbps mono MP3 only if > 20MB
            if os.path.getsize(audio_path) > 20 * 1024 * 1024:
                temp_mp3 = os.path.join(video_engine.temp_dir, f"groq_{int(time.time() * 1000)}.mp3")
                cmd_mp3 = [
                    video_engine.ffmpeg_path, "-nostdin", "-loglevel", "error", "-i", audio_path,
                    "-ar", "16000", "-ac", "1", "-b:a", "128k", "-y", temp_mp3
                ]
                subprocess.run(cmd_mp3, capture_output=True, creationflags=0x08000000)
                if os.path.exists(temp_mp3) and os.path.getsize(temp_mp3) > 100:
                    temp_audio = temp_mp3
                    upload_path = temp_mp3

            with open(upload_path, "rb") as af:
                audio_bytes = af.read()
            filename = os.path.basename(upload_path)
            ext = os.path.splitext(filename)[1].lower()
            mime_type = "audio/mpeg" if ext == ".mp3" else "audio/wav"

            last_err = None
            models = getattr(self.api_key_manager, "GROQ_FREE_MODELS", ("whisper-large-v3-turbo", "whisper-large-v3"))
            eff_lang = (language or self.default_language or "en").strip()
            lang_code = eff_lang.split("-")[0].lower() if eff_lang and eff_lang.lower() != "auto" else ""

            for key in keys:
                if cancel_check and cancel_check():
                    raise InterruptedError("Groq transcription cancelled.")

                for model_name in models:
                    boundary = f"----WebKitFormBoundary{uuid.uuid4().hex}"
                    parts: List[bytes] = []

                    def _add_field(name: str, val: str) -> None:
                        parts.append(
                            f"--{boundary}\r\n"
                            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                            f"{val}\r\n".encode("utf-8")
                        )

                    _add_field("model", model_name)
                    _add_field("response_format", "verbose_json")
                    _add_field("timestamp_granularities[]", "word")
                    _add_field("timestamp_granularities[]", "segment")
                    if lang_code:
                        _add_field("language", lang_code)

                    parts.append(
                        f"--{boundary}\r\n"
                        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
                        f"Content-Type: {mime_type}\r\n\r\n".encode("utf-8")
                    )
                    parts.append(audio_bytes)
                    parts.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
                    body = b"".join(parts)

                    req = urllib.request.Request(
                        "https://api.groq.com/openai/v1/audio/transcriptions",
                        data=body,
                        headers={
                            "Authorization": f"Bearer {key}",
                            "Content-Type": f"multipart/form-data; boundary={boundary}",
                            "User-Agent": "VideoTranslateStudio/1.0",
                        },
                        method="POST",
                    )

                    try:
                        with urllib.request.urlopen(req, timeout=90) as resp:
                            data = json.loads(resp.read().decode("utf-8"))

                        if on_progress:
                            on_progress("Formatting short-line subtitles...", 85)

                        srt_entries: List[str] = []
                        idx = 1
                        words = data.get("words") or []

                        if words:
                            # Smean.ai-style short captions (max 9 words or 3.5s per subtitle)
                            grp: List[dict] = []
                            for w in words:
                                w_txt = str(w.get("word", "")).strip()
                                if not w_txt:
                                    continue
                                grp.append(w)
                                g_start = float(grp[0].get("start", 0.0))
                                g_end = float(grp[-1].get("end", g_start + 0.5))
                                ends_punct = w_txt.endswith((".", "?", "!", ","))
                                if len(grp) >= 9 or (g_end - g_start) >= 3.5 or (ends_punct and len(grp) >= 5):
                                    line = " ".join(str(x.get("word", "")).strip() for x in grp)
                                    srt_entries.append(
                                        f"{idx}\n{seconds_to_srt_timestamp(g_start)} --> {seconds_to_srt_timestamp(max(g_start + 0.4, g_end))}\n{line}\n"
                                    )
                                    idx += 1
                                    grp = []
                            if grp:
                                g_start = float(grp[0].get("start", 0.0))
                                g_end = float(grp[-1].get("end", g_start + 0.5))
                                line = " ".join(str(x.get("word", "")).strip() for x in grp)
                                srt_entries.append(
                                    f"{idx}\n{seconds_to_srt_timestamp(g_start)} --> {seconds_to_srt_timestamp(max(g_start + 0.4, g_end))}\n{line}\n"
                                )
                        else:
                            segments = data.get("segments") or []
                            for seg in segments:
                                txt = str(seg.get("text", "")).strip()
                                if not txt:
                                    continue
                                seg_s = float(seg.get("start", 0.0))
                                seg_e = float(seg.get("end", seg_s + 1.0))
                                seg_words = txt.split()
                                if len(seg_words) <= 10:
                                    srt_entries.append(
                                        f"{idx}\n{seconds_to_srt_timestamp(seg_s)} --> {seconds_to_srt_timestamp(seg_e)}\n{txt}\n"
                                    )
                                    idx += 1
                                else:
                                    # Split long segment proportionally into ~8-word chunks
                                    total_w = len(seg_words)
                                    for i_w in range(0, total_w, 8):
                                        chunk_w = seg_words[i_w : i_w + 8]
                                        c_start = seg_s + (seg_e - seg_s) * (i_w / total_w)
                                        c_end = seg_s + (seg_e - seg_s) * (min(total_w, i_w + 8) / total_w)
                                        srt_entries.append(
                                            f"{idx}\n{seconds_to_srt_timestamp(c_start)} --> {seconds_to_srt_timestamp(c_end)}\n{' '.join(chunk_w)}\n"
                                        )
                                        idx += 1

                        if not srt_entries and data.get("text"):
                            full_txt = str(data.get("text", "")).strip()
                            if full_txt:
                                srt_entries.append(f"1\n00:00:00,000 --> 00:00:05,000\n{full_txt}\n")

                        if srt_entries:
                            return "\n".join(srt_entries)
                        return ""
                    except urllib.error.HTTPError as he:
                        last_err = f"HTTP {he.code}"
                        if he.code in (401, 403, 429):
                            if self.api_key_manager:
                                self.api_key_manager.advance_groq_key()
                            break
                    except Exception as exc:
                        last_err = str(exc)

            raise RuntimeError(f"Groq Whisper API failed: {last_err or 'Unknown error'}")
        finally:
            if temp_audio and os.path.exists(temp_audio):
                try:
                    os.remove(temp_audio)
                except Exception:
                    pass
