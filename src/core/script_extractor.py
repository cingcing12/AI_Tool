"""
Script Extractor Module (Speech-to-Text & Subtitle Generation)
High-precision subtitle generation with speech enhancement, phrase detection,
and overlapping sliding windows with prefix deduplication to ensure zero dropped text.
"""

from __future__ import annotations

import os
import re
import sys
import time
import subprocess
from dataclasses import dataclass
from typing import Callable, List, Optional, Tuple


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


def normalize_word(word: str) -> str:
    """Lowercase alphanumeric word normalizer for text comparison."""
    return "".join(c.lower() for c in word if c.isalnum())


def count_words(text: str) -> int:
    """Count non-empty normalized words."""
    return sum(1 for w in text.split() if normalize_word(w))


def remove_duplicate_prefix(previous_text: str, current_text: str) -> str:
    """
    Remove overlapping duplicate words from the beginning of current_text
    that already appeared at the end of previous_text.
    """
    if not previous_text or not current_text:
        return current_text.strip()

    prev_words = [w for w in previous_text.split() if normalize_word(w)]
    curr_words = [w for w in current_text.split() if normalize_word(w)]

    if not prev_words or not curr_words:
        return current_text.strip()

    max_overlap = min(len(prev_words), len(curr_words), 14)
    for k in range(max_overlap, 0, -1):
        prev_tail = [normalize_word(w) for w in prev_words[-k:]]
        curr_head = [normalize_word(w) for w in curr_words[:k]]
        if prev_tail == curr_head:
            trimmed = " ".join(curr_words[k:])
            return trimmed.strip()

    return current_text.strip()


def google_recognize_best(recognizer, audio_data, speech_lang: str = "en-US") -> str:
    """
    Query Google Speech Recognition and pick the best alternative candidate
    scored by confidence and sentence completeness.
    """
    lang = speech_lang if speech_lang and speech_lang != "auto" else "en-US"
    try:
        res = recognizer.recognize_google(audio_data, language=lang, show_all=True)
        if isinstance(res, dict) and "alternative" in res and res["alternative"]:
            best_text = ""
            best_score = -1.0
            for alt in res["alternative"]:
                text = str(alt.get("transcript", "")).strip()
                if not text:
                    continue
                conf = float(alt.get("confidence", 0.0) or 0.0)
                words = count_words(text)
                score = (conf * 100.0) + words
                if score > best_score:
                    best_score = score
                    best_text = text
            if best_text:
                return best_text
    except Exception:
        pass

    # Standard fallback
    return recognizer.recognize_google(audio_data, language=lang).strip()


def split_segments_by_words(
    segments: List[dict],
    min_pause: float = 0.30,
    max_dur: float = 3.8
) -> List[Tuple[float, float, str]]:
    """
    Split speech recognition segments into natural, tightly-timed dialogue units
    using word-level timestamps to detect pauses, sentence boundaries, and speaker turns.
    Guarantees accurate real-time synchronization with on-screen subtitles.
    """
    subtitles: List[Tuple[float, float, str]] = []

    for seg in segments:
        words = seg.get("words") or []
        if not words:
            text = str(seg.get("text", "")).strip()
            if text:
                subtitles.append((float(seg.get("start", 0.0)), float(seg.get("end", 0.0)), text))
            continue

        current_words: List[str] = []
        current_start: Optional[float] = None

        for i, w in enumerate(words):
            if isinstance(w, dict):
                word_txt = str(w.get("word", ""))
                w_start = float(w.get("start", 0.0))
                w_end = float(w.get("end", w_start + 0.1))
            else:
                word_txt = str(getattr(w, "word", ""))
                w_start = float(getattr(w, "start", 0.0))
                w_end = float(getattr(w, "end", w_start + 0.1))

            if not word_txt.strip():
                continue

            if current_start is None:
                current_start = w_start
            current_words.append(word_txt)

            has_terminal_punct = bool(re.search(r"[.?!。？！!]$", word_txt.strip()))

            has_pause = False
            if i + 1 < len(words):
                next_w = words[i + 1]
                next_start = float(next_w.get("start", w_end) if isinstance(next_w, dict) else getattr(next_w, "start", w_end))
                if (next_start - w_end) >= min_pause:
                    has_pause = True

            dur_so_far = w_end - current_start
            is_too_long = dur_so_far >= max_dur

            if (has_terminal_punct and dur_so_far >= 0.65) or has_pause or is_too_long or (i == len(words) - 1):
                raw_join = "".join(current_words).strip()
                has_cjk = any(re.search(r"[\u4e00-\u9fff\u3040-\u30ff]", tok) for tok in current_words)
                if not has_cjk and len(current_words) > 1 and " " not in raw_join:
                    clean_text = " ".join(tok.strip() for tok in current_words if tok.strip()).strip()
                else:
                    clean_text = re.sub(r"\s+", " ", raw_join).strip()
                if clean_text:
                    end_s = max(current_start + 0.25, w_end)
                    subtitles.append((current_start, end_s, clean_text))
                current_words = []
                current_start = None

    return subtitles


class ScriptExtractor:
    """
    High-Performance Video Script & Subtitle (SRT) Extractor.
    Automatically selects the best installed speech engine (faster-whisper or SpeechRecognition).
    Features Speech Enhancement, Phrase Segmentation, and Overlapping Windows with Deduplication.
    """

    def __init__(
        self,
        model_size: str = "base",
        default_language: str = "en-US",
        device: str = "auto"
    ):
        self.model_size = model_size
        self.default_language = default_language
        self.device = device
        self._whisper_model = None
        self._openai_whisper_model = None

    def _get_openai_whisper_model(self):
        """Lazy-load and cache OpenAI Whisper model in memory so subsequent runs have 0s load time."""
        if self._openai_whisper_model is not None:
            return self._openai_whisper_model
        import whisper
        target_model = self.model_size if self.model_size in ("tiny", "base", "small", "medium") else "base"
        self._openai_whisper_model = whisper.load_model(target_model)
        return self._openai_whisper_model

    def warmup(self):
        """Pre-load the active Whisper model in background for instant transcription."""
        engine = self.get_available_engine()
        if engine == "faster-whisper":
            try:
                self._get_whisper_model()
            except Exception:
                pass
        elif engine == "openai-whisper":
            try:
                self._get_openai_whisper_model()
            except Exception:
                pass

    def get_available_engine(self) -> str:
        """
        Check which speech-to-text engine is installed and ready.
        Handles Windows Smart App Control policy blocks on C++ DLLs (WinError 4551).
        """
        try:
            import faster_whisper
            from faster_whisper import WhisperModel
            return "faster-whisper"
        except (ImportError, OSError, Exception):
            pass

        try:
            import whisper
            return "openai-whisper"
        except (ImportError, OSError, Exception):
            pass

        try:
            import speech_recognition
            return "speech_recognition"
        except (ImportError, OSError, Exception):
            pass

        return "none"

    def _get_whisper_model(self):
        """Lazy-load WhisperModel on demand with safe CUDA/CPU detection."""
        if self._whisper_model is not None:
            return self._whisper_model

        from faster_whisper import WhisperModel

        target_device = self.device
        if target_device == "auto":
            # Test if CUDA and cublas DLLs can actually be loaded
            try:
                import torch
                if torch.cuda.is_available():
                    import ctypes
                    try:
                        ctypes.cdll.LoadLibrary("cublas64_12.dll")
                        target_device = "cuda"
                    except Exception:
                        target_device = "cpu"
                else:
                    target_device = "cpu"
            except Exception:
                target_device = "cpu"

        compute = "int8" if target_device == "cpu" else "float16"
        try:
            self._whisper_model = WhisperModel(
                self.model_size,
                device=target_device,
                compute_type=compute
            )
        except Exception as exc:
            print(f"[Whisper Model Notice]: {exc}. Falling back to CPU int8.")
            self._whisper_model = WhisperModel(
                self.model_size,
                device="cpu",
                compute_type="int8"
            )

        return self._whisper_model

    def extract_script_to_srt(
        self,
        video_path: str,
        output_srt_path: Optional[str] = None,
        language: Optional[str] = None,
        on_progress: Optional[Callable[[str, int], None]] = None,
        cancel_check: Optional[Callable[[], bool]] = None
    ) -> str:
        """
        Extract spoken script from video and format into a standard SubRip (.srt) subtitle file.
        """
        if not os.path.exists(video_path):
            raise FileNotFoundError(f"Video file not found: {video_path}")

        if cancel_check and cancel_check():
            raise InterruptedError("Script extraction cancelled before execution.")

        engine = self.get_available_engine()
        if engine == "none":
            raise RuntimeError(
                "No speech recognition engine found!\n"
                "Please run: python -m pip install SpeechRecognition"
            )

        if on_progress:
            on_progress("Extracting and enhancing audio for transcription...", 10)

        from .video_engine import VideoEngine
        ve = VideoEngine()

        # Fast-path: check if the video already has an embedded subtitle stream (takes ~0.05s)
        try:
            if ve._has_binary(ve.ffmpeg_path):
                sub_tmp = os.path.join(ve.temp_dir, f"embedded_sub_{int(time.time())}.srt")
                cmd_sub = [
                    ve.ffmpeg_path, "-nostdin", "-loglevel", "error",
                    "-i", video_path, "-map", "0:s:0", "-f", "srt", "-y", sub_tmp
                ]
                subprocess.run(cmd_sub, capture_output=True, creationflags=0x08000000)
                if os.path.exists(sub_tmp) and os.path.getsize(sub_tmp) > 30:
                    with open(sub_tmp, "r", encoding="utf-8", errors="replace") as f_sub:
                        emb_srt = f_sub.read().strip()
                    try:
                        os.remove(sub_tmp)
                    except Exception:
                        pass
                    if "-->" in emb_srt:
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

        # Step 1: Extract 16kHz audio track (Whisper works fastest & cleanest without slow denoise filters)
        temp_wav = os.path.join(ve.temp_dir, f"transcribe_{int(time.time())}.wav")
        use_enhance = (engine == "speech_recognition")
        extracted_wav = ve.extract_audio(video_path, temp_wav, enhance_speech=use_enhance, cancel_check=cancel_check)

        # Fallback to standard extraction if filter failed
        if not extracted_wav or not os.path.exists(extracted_wav) or os.path.getsize(extracted_wav) == 0:
            extracted_wav = ve.extract_audio(video_path, temp_wav, enhance_speech=False, cancel_check=cancel_check)

        if not extracted_wav or not os.path.exists(extracted_wav) or os.path.getsize(extracted_wav) == 0:
            raise RuntimeError(
                "Failed to extract audio track from video.\n"
                "Please verify that FFmpeg is available in bin/ or in your system PATH."
            )

        srt_content = ""
        try:
            if cancel_check and cancel_check():
                raise InterruptedError("Script extraction cancelled.")

            # Optional fast-path: OpenAI Whisper Cloud API if OPENAI_API_KEY is configured
            openai_key = os.environ.get("OPENAI_API_KEY", "").strip()
            if openai_key:
                try:
                    srt_content = self._transcribe_openai_api(
                        extracted_wav, openai_key, language, on_progress, cancel_check=cancel_check
                    )
                except InterruptedError:
                    raise
                except Exception as api_err:
                    print(f"[OpenAI Whisper API Notice]: {api_err}. Falling back to Local Whisper.")
                    srt_content = ""

            if not srt_content and engine == "faster-whisper":
                try:
                    srt_content = self._transcribe_faster_whisper(
                        extracted_wav, language, on_progress, cancel_check=cancel_check
                    )
                except InterruptedError:
                    raise
                except (OSError, Exception) as whisper_err:
                    print(f"[Faster-Whisper Warning]: {whisper_err}. Trying OpenAI Whisper.")
                    srt_content = ""

            if not srt_content and engine in ("openai-whisper", "faster-whisper"):
                try:
                    srt_content = self._transcribe_openai_whisper(
                        extracted_wav, language, on_progress, cancel_check=cancel_check
                    )
                except InterruptedError:
                    raise
                except Exception as o_err:
                    print(f"[OpenAI-Whisper Warning]: {o_err}. Falling back to SpeechRecognition.")
                    srt_content = ""

            # Check if Whisper produced a meaningful transcript
            has_valid_speech = False
            if srt_content and len(srt_content.strip()) > 5:
                lines = [l for l in srt_content.strip().splitlines() if l and not l.isdigit() and "-->" not in l]
                text_content = " ".join(lines).strip()
                if len(text_content) >= 2:
                    has_valid_speech = True

            if not has_valid_speech:
                if cancel_check and cancel_check():
                    raise InterruptedError("Script extraction cancelled.")
                if on_progress:
                    on_progress("Enhancing transcript with SpeechRecognition (Khmer/Auto)...", 30)
                srt_content = self._transcribe_speech_recognition(
                    extracted_wav, video_path, ve, language, on_progress, cancel_check=cancel_check
                )
        finally:
            if temp_wav and os.path.exists(temp_wav):
                try:
                    os.remove(temp_wav)
                except Exception:
                    pass

        # Save to destination file if specified
        if output_srt_path:
            try:
                os.makedirs(os.path.dirname(os.path.abspath(output_srt_path)), exist_ok=True)
                with open(output_srt_path, "w", encoding="utf-8") as f:
                    f.write(srt_content)
            except Exception:
                alt_dir = os.path.dirname(os.path.abspath(video_path))
                alt_path = os.path.join(alt_dir, os.path.basename(output_srt_path))
                try:
                    with open(alt_path, "w", encoding="utf-8") as f:
                        f.write(srt_content)
                except Exception:
                    pass

        if on_progress:
            on_progress("Script extraction complete! 🎉", 100)

        return srt_content

    def _transcribe_openai_api(
        self,
        audio_path: str,
        api_key: str,
        language: Optional[str],
        on_progress: Optional[Callable[[str, int], None]],
        cancel_check: Optional[Callable[[], bool]] = None
    ) -> str:
        """Transcribe via OpenAI Whisper Cloud API (whisper-1) using pure Python urllib."""
        if cancel_check and cancel_check():
            raise InterruptedError("Transcription cancelled.")
        if on_progress:
            on_progress("Transcribing via OpenAI Whisper API...", 35)

        import json
        import uuid
        import urllib.request

        boundary = f"----WebKitFormBoundary{uuid.uuid4().hex}"
        parts = []

        def _add_field(name, val):
            parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{val}\r\n".encode("utf-8"))

        _add_field("model", "whisper-1")
        _add_field("response_format", "verbose_json")
        if language and language not in ("auto", "none"):
            _add_field("language", language)

        with open(audio_path, "rb") as f_aud:
            aud_bytes = f_aud.read()
        parts.append(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"audio.wav\"\r\n"
            f"Content-Type: audio/wav\r\n\r\n".encode("utf-8") + aud_bytes + b"\r\n"
        )
        parts.append(f"--{boundary}--\r\n".encode("utf-8"))
        body = b"".join(parts)

        req = urllib.request.Request(
            "https://api.openai.com/v1/audio/transcriptions",
            data=body,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": f"multipart/form-data; boundary={boundary}",
            }
        )
        with urllib.request.urlopen(req, timeout=45) as resp:
            data = json.loads(resp.read().decode("utf-8"))

        segments = data.get("segments") or []
        srt_entries: List[str] = []
        for idx, seg in enumerate(segments, 1):
            txt = str(seg.get("text", "")).strip()
            if not txt:
                continue
            start_s = float(seg.get("start", 0.0))
            end_s = float(seg.get("end", start_s + 1.0))
            srt_entries.append(
                f"{idx}\n{seconds_to_srt_timestamp(start_s)} --> {seconds_to_srt_timestamp(end_s)}\n{txt}\n"
            )
        if not srt_entries and data.get("text"):
            srt_entries.append(f"1\n00:00:00,000 --> 00:00:05,000\n{data['text'].strip()}\n")
        return "\n".join(srt_entries)

    def _transcribe_faster_whisper(
        self,
        audio_path: str,
        language: Optional[str],
        on_progress: Optional[Callable[[str, int], None]],
        cancel_check: Optional[Callable[[], bool]] = None
    ) -> str:
        """Transcription via faster-whisper offline engine."""
        if cancel_check and cancel_check():
            raise InterruptedError("Transcription cancelled.")

        if on_progress:
            on_progress("Loading faster-whisper AI model...", 25)

        model = self._get_whisper_model()

        if cancel_check and cancel_check():
            raise InterruptedError("Transcription cancelled.")

        if on_progress:
            on_progress("Transcribing audio into subtitles (.srt)...", 35)

        segments, info = model.transcribe(
            audio_path,
            language=language,
            vad_filter=True,
            vad_parameters=dict(min_silence_duration_ms=300),
            beam_size=5,
            word_timestamps=True
        )

        duration = info.duration or 1.0
        seg_dicts = []
        for segment in segments:
            if cancel_check and cancel_check():
                raise InterruptedError("Transcription cancelled by user.")
            seg_dicts.append({
                "start": segment.start,
                "end": segment.end,
                "text": segment.text,
                "words": getattr(segment, "words", []) or [],
            })

        precision_subs = split_segments_by_words(seg_dicts, min_pause=0.30, max_dur=3.8)
        srt_entries: List[str] = []
        for index, (start_s, end_s, text) in enumerate(precision_subs, 1):
            if cancel_check and cancel_check():
                raise InterruptedError("Transcription cancelled by user.")
            if not text:
                continue
            start_str = seconds_to_srt_timestamp(start_s)
            end_str = seconds_to_srt_timestamp(end_s)
            srt_entries.append(f"{index}\n{start_str} --> {end_str}\n{text}\n")

            if on_progress and duration > 0:
                pct = min(95, 35 + int((end_s / duration) * 60))
                on_progress(f"Transcribing: {end_s:.1f}s / {duration:.1f}s", pct)

        return "\n".join(srt_entries)

    def _transcribe_openai_whisper(
        self,
        audio_path: str,
        language: Optional[str],
        on_progress: Optional[Callable[[str, int], None]],
        cancel_check: Optional[Callable[[], bool]] = None
    ) -> str:
        """Transcription via official OpenAI Whisper offline engine with precision timestamps."""
        if cancel_check and cancel_check():
            raise InterruptedError("Transcription cancelled.")

        if on_progress:
            on_progress("Loading OpenAI Whisper AI model...", 25)

        model = self._get_openai_whisper_model()

        if cancel_check and cancel_check():
            raise InterruptedError("Transcription cancelled.")

        if on_progress:
            on_progress("Transcribing audio into precision subtitles (.srt)...", 35)

        use_fp16 = False
        try:
            import torch
            use_fp16 = torch.cuda.is_available()
        except Exception:
            pass

        kwargs = {
            "fp16": use_fp16,
            "beam_size": 3,
            "best_of": 3,
            "temperature": 0.0,
            "condition_on_previous_text": False,
            "word_timestamps": True,
        }
        if language and language not in ("auto", "none"):
            kwargs["language"] = language

        result = model.transcribe(audio_path, **kwargs)

        # Guard: if auto-detected language produced garbled replacement/Burmese/Arabic noise, retry English
        raw_text_check = (result.get("text") or "").strip()
        if (not language or language in ("auto", "none")) and raw_text_check:
            bad_chars = (
                raw_text_check.count("\ufffd")
                + len(re.findall(r"[\u1000-\u109f\u0600-\u06ff]", raw_text_check))
            )
            if bad_chars > max(2, len(raw_text_check) * 0.15):
                kwargs["language"] = "en"
                result = model.transcribe(audio_path, **kwargs)

        if cancel_check and cancel_check():
            raise InterruptedError("Transcription cancelled by user.")

        segments = result.get("segments", [])
        precision_subs = split_segments_by_words(segments, min_pause=0.30, max_dur=3.8)
        srt_entries: List[str] = []
        for idx, (start_s, end_s, grp_text) in enumerate(precision_subs, 1):
            if cancel_check and cancel_check():
                raise InterruptedError("Transcription cancelled by user.")
            if not grp_text:
                continue
            srt_entries.append(
                f"{idx}\n{seconds_to_srt_timestamp(start_s)} --> {seconds_to_srt_timestamp(end_s)}\n{grp_text}\n"
            )

        return "\n".join(srt_entries)

    def _transcribe_speech_recognition(
        self,
        audio_path: str,
        video_path: str,
        video_engine,
        language: Optional[str],
        on_progress: Optional[Callable[[str, int], None]],
        cancel_check: Optional[Callable[[], bool]] = None
    ) -> str:
        """
        Pure-Python Speech Recognition using SpeechRecognition library.
        Combines natural phrase detection and overlapping sliding windows with prefix
        deduplication to ensure seamless, complete transcripts without cut-off words.
        """
        import speech_recognition as sr

        if cancel_check and cancel_check():
            raise InterruptedError("Transcription cancelled.")

        target_lang = language or self.default_language
        if target_lang == "auto":
            target_lang = "en-US"

        meta = video_engine.probe_video_metadata(video_path)
        total_duration = meta.get("duration", 0.0)
        if total_duration <= 0:
            total_duration = 30.0

        if on_progress:
            on_progress("Analyzing speech audio...", 20)

        recognizer = sr.Recognizer()
        recognizer.energy_threshold = 260
        recognizer.dynamic_energy_threshold = True

        # Smart Khmer audio probe: if audio contains Khmer speech, prioritize km-KH
        if not language or language in ("auto", "en-US"):
            try:
                if cancel_check and cancel_check():
                    raise InterruptedError("Transcription cancelled.")
                with sr.AudioFile(audio_path) as s_probe:
                    probe_data = recognizer.record(s_probe, offset=0.0, duration=min(6.5, total_duration))
                    km_try = recognizer.recognize_google(probe_data, language="km-KH").strip()
                    if km_try and re.search(r"[\u1780-\u17ff]", km_try):
                        target_lang = "km-KH"
            except InterruptedError:
                raise
            except Exception:
                pass

        # Method: Parallel Overlapping Sliding Window with Prefix Deduplication
        window_size = 7.0
        step = 5.0
        windows: List[Tuple[int, float, float]] = []
        t = 0.0
        idx_w = 0
        while t < total_duration:
            cur_duration = min(window_size, total_duration - t)
            if cur_duration < 0.6:
                break
            windows.append((idx_w, t, cur_duration))
            idx_w += 1
            t += step

        total_steps = max(1, len(windows))
        raw_results = {}

        def _rec_worker(win):
            w_idx, w_t, w_dur = win
            if cancel_check and cancel_check():
                return w_idx, ""
            local_rec = sr.Recognizer()
            local_rec.energy_threshold = 260
            local_rec.dynamic_energy_threshold = True
            txt = ""
            try:
                with sr.AudioFile(audio_path) as source:
                    audio_data = local_rec.record(source, offset=w_t, duration=w_dur)
                    txt = google_recognize_best(local_rec, audio_data, speech_lang=target_lang)
            except Exception:
                txt = ""
            if not txt and target_lang != "km-KH":
                try:
                    with sr.AudioFile(audio_path) as source:
                        audio_data = local_rec.record(source, offset=w_t, duration=w_dur)
                        txt = google_recognize_best(local_rec, audio_data, speech_lang="km-KH")
                except Exception:
                    txt = ""
            return w_idx, txt

        import concurrent.futures
        completed_w = 0
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(6, total_steps)) as pool:
            futs = {pool.submit(_rec_worker, w): w[0] for w in windows}
            for fut in concurrent.futures.as_completed(futs):
                if cancel_check and cancel_check():
                    for f in futs:
                        f.cancel()
                    raise InterruptedError("Transcription cancelled by user.")
                try:
                    w_idx, txt = fut.result()
                    raw_results[w_idx] = txt
                except Exception:
                    raw_results[futs[fut]] = ""
                completed_w += 1
                if on_progress:
                    pct = min(95, 20 + int((completed_w / total_steps) * 75))
                    on_progress(f"Transcribing speech ({completed_w}/{total_steps})...", pct)

        segments: List[SubtitleSegment] = []
        previous_text = ""

        for w_idx, w_t, w_dur in windows:
            raw_text = raw_results.get(w_idx, "")
            if raw_text:
                raw_text = raw_text.strip()
                deduped = remove_duplicate_prefix(previous_text, raw_text).strip()
                if not deduped and raw_text and (not segments or raw_text.lower() != segments[-1].text.lower()):
                    deduped = raw_text

                if deduped:
                    if len(deduped) > 1:
                        deduped = deduped[0].upper() + deduped[1:]
                    elif len(deduped) == 1:
                        deduped = deduped.upper()

                    seg_start = w_t
                    seg_end = min(total_duration, w_t + w_dur)
                    if segments and seg_start < segments[-1].end:
                        seg_start = segments[-1].end
                    if seg_end > seg_start:
                        segments.append(SubtitleSegment(start=seg_start, end=seg_end, text=deduped))
                        previous_text = deduped

        # Fallback if no speech was detected anywhere in the entire video
        if not segments:
            segments.append(SubtitleSegment(
                start=0.0,
                end=min(5.0, total_duration),
                text="[No clear speech detected]"
            ))

        # Format into clean standard SRT format
        srt_entries: List[str] = []
        for index, seg in enumerate(segments, 1):
            start_str = seconds_to_srt_timestamp(seg.start)
            end_str = seconds_to_srt_timestamp(seg.end)
            srt_entries.append(f"{index}\n{start_str} --> {end_str}\n{seg.text}\n")

        return "\n".join(srt_entries)

    def _transcribe_openai_whisper(
        self,
        audio_path: str,
        language: Optional[str],
        on_progress: Optional[Callable[[str, int], None]],
        cancel_check: Optional[Callable[[], bool]] = None
    ) -> str:
        """Transcription via official OpenAI Whisper offline engine with precision timestamps."""
        if cancel_check and cancel_check():
            raise InterruptedError("Transcription cancelled.")

        if on_progress:
            on_progress("Loading OpenAI Whisper AI model...", 25)

        model = self._get_openai_whisper_model()

        if cancel_check and cancel_check():
            raise InterruptedError("Transcription cancelled.")

        if on_progress:
            on_progress("Transcribing audio into precision subtitles (.srt)...", 35)

        use_fp16 = False
        try:
            import torch
            use_fp16 = torch.cuda.is_available()
        except Exception:
            pass

        kwargs = {
            "fp16": use_fp16,
            "beam_size": 1,
            "best_of": 1,
            "condition_on_previous_text": False,
            "word_timestamps": True,
        }
        if language and language not in ("auto", "none"):
            kwargs["language"] = language

        result = model.transcribe(audio_path, **kwargs)

        # Guard: if auto-detected language produced garbled replacement chars or misdetected Burmese, retry English
        raw_text_check = (result.get("text") or "").strip()
        if (not language or language in ("auto", "none")) and raw_text_check:
            bad_chars = raw_text_check.count("\ufffd") + len(re.findall(r"[\u1000-\u109f]", raw_text_check))
            if bad_chars > max(3, len(raw_text_check) * 0.25):
                kwargs["language"] = "en"
                result = model.transcribe(audio_path, **kwargs)

        if cancel_check and cancel_check():
            raise InterruptedError("Transcription cancelled by user.")

        segments = result.get("segments", [])
        srt_entries: List[str] = []
        idx = 1

        for segment in segments:
            if cancel_check and cancel_check():
                raise InterruptedError("Transcription cancelled by user.")

            words = segment.get("words") or []
            if words:
                # Tighten segment bounds to exact first/last spoken word and split on pauses >= 0.75s
                groups: List[List[dict]] = []
                curr_group: List[dict] = []
                for w in words:
                    w_txt = str(w.get("word", "")).strip()
                    if not w_txt:
                        continue
                    w_start = float(w.get("start", 0.0))
                    if curr_group and (w_start - float(curr_group[-1].get("end", w_start))) >= 0.75:
                        groups.append(curr_group)
                        curr_group = [w]
                    else:
                        curr_group.append(w)
                if curr_group:
                    groups.append(curr_group)

                for grp in groups:
                    grp_text = "".join(str(w.get("word", "")) for w in grp).strip()
                    if not grp_text:
                        continue
                    start_s = float(grp[0].get("start", segment.get("start", 0.0)))
                    end_s = float(grp[-1].get("end", segment.get("end", start_s + 0.5)))
                    if end_s <= start_s:
                        end_s = start_s + 0.4
                    srt_entries.append(
                        f"{idx}\n{seconds_to_srt_timestamp(start_s)} --> {seconds_to_srt_timestamp(end_s)}\n{grp_text}\n"
                    )
                    idx += 1
            else:
                text = segment.get("text", "").strip()
                if not text:
                    continue
                start_s = float(segment.get("start", 0.0))
                end_s = float(segment.get("end", start_s + 1.0))
                srt_entries.append(
                    f"{idx}\n{seconds_to_srt_timestamp(start_s)} --> {seconds_to_srt_timestamp(end_s)}\n{text}\n"
                )
                idx += 1

        return "\n".join(srt_entries)
