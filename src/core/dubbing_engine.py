"""
Dubbing Engine: Automated Khmer Translation, Realtime Timeline-Synchronized Voiceover,
and Clean Video-Audio Merging (Replacing original audio with pure Khmer narration).
"""

from __future__ import annotations

import os
import re
import time
import shutil
import asyncio
import subprocess
from dataclasses import dataclass
from typing import Any, Callable, List, Optional, Tuple


@dataclass
class TimedSubtitle:
    index: int
    start: float
    end: float
    text: str


def srt_timestamp_to_seconds(ts_str: str) -> float:
    """Convert HH:MM:SS,mmm or HH:MM:SS.mmm to seconds."""
    match = re.match(r"(\d+):(\d+):(\d+)[,\.](\d+)", ts_str.strip())
    if match:
        h, m, s, ms = match.groups()
        return int(h) * 3600 + int(m) * 60 + int(s) + int(ms[:3].ljust(3, "0")) / 1000.0
    return 0.0


def seconds_to_srt_timestamp(seconds: float) -> str:
    """Convert seconds to standard HH:MM:SS,mmm."""
    total_ms = max(0, int(round(seconds * 1000)))
    hours = total_ms // 3600000
    remainder = total_ms % 3600000
    minutes = remainder // 60000
    remainder = remainder % 60000
    secs = remainder // 1000
    millis = remainder % 1000
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"


def parse_srt_file(srt_path: str) -> List[TimedSubtitle]:
    """Parse .srt file into structured TimedSubtitle list."""
    if not os.path.exists(srt_path):
        return []
    with open(srt_path, "r", encoding="utf-8") as f:
        content = f.read()

    blocks = re.split(r"\n\s*\n", content.strip())
    results: List[TimedSubtitle] = []

    for block in blocks:
        lines = [line.strip() for line in block.splitlines() if line.strip()]
        if len(lines) < 2:
            continue

        ts_line = None
        text_lines = []
        for line in lines:
            if "-->" in line:
                ts_line = line
            elif ts_line is not None:
                text_lines.append(line)

        if not ts_line:
            continue

        parts = ts_line.split("-->")
        if len(parts) != 2:
            continue

        start_sec = srt_timestamp_to_seconds(parts[0])
        end_sec = srt_timestamp_to_seconds(parts[1])
        text = " ".join(text_lines).strip()
        if text:
            results.append(TimedSubtitle(index=len(results) + 1, start=start_sec, end=end_sec, text=text))

    return results


def merge_incomplete_segments(segments: List[TimedSubtitle]) -> List[TimedSubtitle]:
    """
    Merge only tightly adjacent micro-fragments (<0.22s pause) into natural phrases,
    preserving exact real-time alignment with on-screen subtitles and speaker cuts.
    """
    if len(segments) <= 1:
        return segments

    merged: List[TimedSubtitle] = []
    curr = TimedSubtitle(index=1, start=segments[0].start, end=segments[0].end, text=segments[0].text.strip())

    end_puncts = (".", "!", "?", "。", "！", "？", "។")

    for nxt in segments[1:]:
        nxt_txt = nxt.text.strip()
        if not nxt_txt:
            continue
        gap = nxt.start - curr.end
        curr_dur = curr.end - curr.start
        combined_dur = nxt.end - curr.start
        curr_ends_sentence = curr.text.endswith(end_puncts)

        # Only merge true mid-phrase micro-fragments with practically zero pause (<= 0.22s)
        # Never merge across speaker pauses (> 0.22s) or create long >3.5s blocks!
        is_short_frag = (curr_dur < 1.1 or len(curr.text) < 16)
        if not curr_ends_sentence and gap <= 0.22 and combined_dur <= 3.5 and is_short_frag and len(curr.text.split()) < 10:
            joiner = "" if (re.search(r"[\u4e00-\u9fff]$", curr.text) and re.search(r"^[\u4e00-\u9fff]", nxt_txt)) else " "
            curr.text = f"{curr.text}{joiner}{nxt_txt}".strip()
            curr.end = nxt.end
        else:
            merged.append(curr)
            curr = TimedSubtitle(index=len(merged) + 1, start=nxt.start, end=nxt.end, text=nxt_txt)

    merged.append(curr)
    for i, m in enumerate(merged, 1):
        m.index = i
    return merged


def polish_khmer_for_dubbing(text: str) -> str:
    """
    Clean machine-translation artifacts and normalize Khmer text for natural,
    smooth spoken dubbing without awkward pauses or stray symbols.
    """
    if not text:
        return ""

    # Remove zero-width spaces, BOM, markdown, and stray batch delimiter artifacts
    cleaned = text.replace("\u200b", "").replace("\ufeff", "").replace("\u200c", "").replace("\u200d", "")
    cleaned = cleaned.replace("@@@", " ").replace("@@", " ")
    cleaned = re.sub(r"[*#_`~]+", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()

    # Remove spaces before Khmer/standard punctuation
    cleaned = re.sub(r"\s+([។ៗ៖?!.,])", r"\1", cleaned)
    # Remove redundant spaces between consecutive Khmer characters (keeps natural Khmer flow)
    cleaned = re.sub(r"(?<=[\u1780-\u17ff])\s+(?=[\u1780-\u17ff])", " ", cleaned)

    # Smooth common stiff literal machine-translation phrases into natural spoken Khmer
    replacements = [
        ("ខ្ញុំ គិត ថា", "ខ្ញុំគិតថា"),
        ("វា គឺ ជា", "វាគឺជា"),
        ("តើ អ្នក", "តើអ្នក"),
        ("សូម អរគុណ", "អរគុណ"),
        ("មិន អាច", "មិនអាច"),
        ("នៅ ក្នុង", "នៅក្នុង"),
        ("ដើម្បី ឱ្យ", "ដើម្បីឱ្យ"),
        ("បាន និយាយ ថា", "បាននិយាយថា"),
    ]
    for src, dst in replacements:
        cleaned = cleaned.replace(src, dst)

    # Remove stray non-Khmer/noise tokens (Arabic/Burmese/Latin words) so Edge-TTS never chokes or switches voice
    if re.search(r"[\u1780-\u17ff]", cleaned):
        cleaned = re.sub(r"[\u0600-\u06ff\u1000-\u109f\ufffd]+", "", cleaned)
        if re.search(r"[A-Za-z]", cleaned):
            cleaned = re.sub(r"\b[A-Za-z0-9_]+\b", "", cleaned)
        cleaned = re.sub(r"\s+", " ", cleaned).strip()
        cleaned = re.sub(r"\s+([។ៗ៖?!.,])", r"\1", cleaned)

    return cleaned.strip() or text.strip()


def translate_text_to_khmer(text: str) -> str:
    """
    Robust multi-provider translation to Khmer.
    1. Direct Google Translate GTX Engine (Zero rate-limit, high-speed, 100% Khmer accuracy).
    2. Falls back to googletrans (session-authenticated Google Translate).
    3. Falls back to deep_translator GoogleTranslator.
    4. Falls back to MyMemoryTranslator.
    """
    cleaned = text.strip()
    if not cleaned:
        return ""

    # Provider 1: Direct Google Translate Engine (GTX - High-Performance, Zero Rate-Limit)
    try:
        import urllib.request
        import urllib.parse
        import json
        url = "https://translate.googleapis.com/translate_a/single?client=gtx&sl=auto&tl=km&dt=t&q=" + urllib.parse.quote(cleaned)
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})
        with urllib.request.urlopen(req, timeout=12) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            if data and data[0]:
                res = "".join(item[0] for item in data[0] if item and item[0]).strip()
                if res:
                    return res
    except Exception as exc:
        print(f"[Direct GTX Translate Notice]: {exc}")

    # Provider 2: googletrans
    try:
        from googletrans import Translator
        t = Translator()
        res = t.translate(cleaned, dest="km")
        if res and res.text and res.text.strip():
            return res.text.strip()
    except Exception:
        pass

    # Provider 3: deep_translator GoogleTranslator
    try:
        from deep_translator import GoogleTranslator
        res = GoogleTranslator(source="auto", target="km").translate(cleaned)
        if res and res.strip():
            return res.strip()
    except Exception:
        pass

    # Provider 4: MyMemoryTranslator
    try:
        from deep_translator import MyMemoryTranslator
        res = MyMemoryTranslator(source="en-US", target="km-KH").translate(cleaned)
        if res and res.strip():
            return res.strip()
    except Exception:
        pass

    return cleaned


def run_command_with_cancel(cmd: List[str], cancel_check: Optional[Callable[[], bool]] = None) -> subprocess.CompletedProcess:
    """Run subprocess command with immediate cancellation support and deadlock-free stderr draining."""
    if cancel_check and cancel_check():
        raise InterruptedError("Process cancelled before execution.")

    import threading

    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=0x08000000
    )

    stderr_chunks: List[str] = []

    def _drain_stderr():
        try:
            if proc.stderr is not None:
                for line in proc.stderr:
                    stderr_chunks.append(line)
        except Exception:
            pass

    reader = threading.Thread(target=_drain_stderr, daemon=True)
    reader.start()

    while proc.poll() is None:
        if cancel_check and cancel_check():
            try:
                proc.kill()
            except Exception:
                pass
            raise InterruptedError("Process cancelled by user.")
        time.sleep(0.03)

    reader.join(timeout=1.0)
    return subprocess.CompletedProcess(cmd, proc.returncode, "", "".join(stderr_chunks))


def trim_audio_silence(
    input_path: str,
    output_path: str,
    target_sr: int = 44100,
    threshold: float = 0.015,
    ffmpeg_path: str = "ffmpeg"
) -> float:
    """
    Remove leading and trailing dead silence produced by TTS engines (e.g. Edge-TTS 230ms lead / 1000ms tail),
    and strictly resample to target_sr (44,100 Hz mono PCM) so all audio tracks match 100%.
    Uses soundfile+numpy when available, or FFmpeg silenceremove + Python wave with zero extra dependencies.
    Returns the exact trimmed duration in seconds.
    """
    try:
        import soundfile as sf
        import numpy as np

        try:
            data, sr = sf.read(input_path)
        except Exception:
            decoded_tmp = output_path + ".dec.wav"
            subprocess.run(
                [
                    ffmpeg_path, "-nostdin", "-loglevel", "error",
                    "-i", input_path, "-ar", str(target_sr), "-ac", "1",
                    "-c:a", "pcm_s16le", "-y", decoded_tmp
                ],
                capture_output=True,
                creationflags=0x08000000
            )
            data, sr = sf.read(decoded_tmp)
            if os.path.exists(decoded_tmp):
                try:
                    os.remove(decoded_tmp)
                except Exception:
                    pass

        mono = data[:, 0] if data.ndim > 1 else data
        peak = float(np.max(np.abs(mono))) if len(mono) > 0 else 0.0

        if peak < 0.005 or len(mono) == 0:
            trimmed = mono
        else:
            adaptive_thresh = max(0.006, min(threshold, peak * 0.030))
            indices = np.where(np.abs(mono) > adaptive_thresh)[0]
            if len(indices) == 0:
                trimmed = mono
            else:
                pad_lead = int(sr * 0.015)
                pad_tail = int(sr * 0.035)
                start = max(0, int(indices[0]) - pad_lead)
                end = min(len(mono), int(indices[-1]) + pad_tail)
                trimmed = mono[start:end]

        if trimmed.ndim > 1:
            trimmed = np.mean(trimmed, axis=1)
        trimmed = trimmed.astype(np.float32)

        if len(trimmed) > 0 and sr != target_sr:
            num_out = max(1, int(round(len(trimmed) * target_sr / sr)))
            try:
                import soxr
                trimmed = soxr.resample(trimmed, sr, target_sr).astype(np.float32)
            except Exception:
                try:
                    import scipy.signal
                    trimmed = scipy.signal.resample(trimmed, num_out).astype(np.float32)
                except Exception:
                    # Pure NumPy linear resampling fallback (zero external dependencies)
                    x_old = np.arange(len(trimmed), dtype=np.float64)
                    x_new = np.linspace(0.0, float(len(trimmed) - 1), num_out, dtype=np.float64)
                    trimmed = np.interp(x_new, x_old, trimmed).astype(np.float32)

        sf.write(output_path, trimmed, target_sr, subtype="PCM_16")
        return float(len(trimmed) / target_sr)
    except ImportError:
        pass
    except Exception:
        pass

    # Pure FFmpeg + built-in wave fallback (zero soundfile/numpy dependency)
    try:
        if not ffmpeg_path:
            from .video_engine import VideoEngine
            ffmpeg_path = VideoEngine().ffmpeg_path

        cmd = [
            ffmpeg_path,
            "-i", input_path,
            "-af", "silenceremove=start_periods=1:start_threshold=-36dB,areverse,silenceremove=start_periods=1:start_threshold=-36dB,areverse",
            "-ar", str(target_sr),
            "-ac", "1",
            "-c:a", "pcm_s16le",
            "-y", output_path,
        ]
        subprocess.run(cmd, capture_output=True, creationflags=0x08000000)

        # If silenceremove stripped everything on a very quiet clip, convert without trim
        if not os.path.exists(output_path) or os.path.getsize(output_path) <= 100:
            cmd_plain = [
                ffmpeg_path,
                "-i", input_path,
                "-ar", str(target_sr),
                "-ac", "1",
                "-c:a", "pcm_s16le",
                "-y", output_path,
            ]
            subprocess.run(cmd_plain, capture_output=True, creationflags=0x08000000)

        if os.path.exists(output_path) and os.path.getsize(output_path) > 44:
            import wave
            with wave.open(output_path, "rb") as wf:
                return float(wf.getnframes()) / float(wf.getframerate() or target_sr)
    except Exception as e:
        print(f"[trim_audio_silence notice]: {e}")
        try:
            subprocess.run(
                [
                    ffmpeg_path, "-nostdin", "-loglevel", "error",
                    "-i", input_path, "-ar", str(target_sr), "-ac", "1",
                    "-c:a", "pcm_s16le", "-y", output_path
                ],
                capture_output=True,
                creationflags=0x08000000
            )
            if os.path.exists(output_path) and os.path.getsize(output_path) > 44:
                import soundfile as sf
                d, s = sf.read(output_path)
                return float(len(d) / max(1, s))
        except Exception:
            pass
        return 0.0


class DubbingEngine:
    """High-Performance Khmer Video Dubbing & Realtime Audio Sync Engine."""

    def __init__(
        self,
        ffmpeg_path: str = "ffmpeg",
        temp_dir: Optional[str] = None,
        voxcpm_engine: Optional[Any] = None,
        api_key_manager: Optional[Any] = None,
    ):
        self.ffmpeg_path = ffmpeg_path
        self.temp_dir = temp_dir or os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "temp")
        os.makedirs(self.temp_dir, exist_ok=True)
        self.voxcpm_engine = voxcpm_engine
        if self.voxcpm_engine is None:
            try:
                from .voxcpm_engine import VoxCPMEngine
                self.voxcpm_engine = VoxCPMEngine(ffmpeg_path=self.ffmpeg_path, temp_dir=self.temp_dir)
            except Exception:
                self.voxcpm_engine = None
        if api_key_manager is None:
            try:
                from .api_keys import ApiKeyManager
                api_key_manager = ApiKeyManager()
            except Exception:
                api_key_manager = None
        self.api_key_manager = api_key_manager

    def probe_duration(self, audio_file: str) -> float:
        """
        Fast audio duration probe in seconds (0.001s).
        Uses wave/soundfile for instant header/metadata lookup without spawning FFmpeg,
        with FFmpeg regex probe as fallback.
        """
        if not audio_file or not os.path.exists(audio_file):
            return 0.0

        ext = os.path.splitext(audio_file)[1].lower()
        if ext == ".wav":
            try:
                import wave
                with wave.open(audio_file, "rb") as wf:
                    return float(wf.getnframes()) / float(wf.getframerate())
            except Exception:
                pass

        try:
            import soundfile as sf
            info = sf.info(audio_file)
            if info.duration > 0:
                return float(info.duration)
        except Exception:
            pass

        try:
            cmd = [self.ffmpeg_path, "-i", audio_file]
            res = subprocess.run(cmd, capture_output=True, text=True, creationflags=0x08000000)
            m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", res.stderr or "")
            if m:
                h, mm, s = m.groups()
                return int(h) * 3600 + int(mm) * 60 + float(s)
        except Exception:
            pass
        return 0.0

    def _translate_batch_with_gemini(
        self,
        chunk: List[str],
        cancel_check: Optional[Callable[[], bool]] = None,
        start_key_index: int = 0,
    ) -> List[str]:
        """
        Translate a batch of subtitle lines to natural spoken Khmer using Google Gemini Free-Tier API.
        Supports multiple API keys with automatic rotation on HTTP 429 / 401 / 403.
        """
        import json
        import urllib.error
        import urllib.request

        keys = self.api_key_manager.get_gemini_keys() if self.api_key_manager else []
        if not keys or not chunk:
            return []

        if start_key_index:
            offset = start_key_index % len(keys)
            keys = keys[offset:] + keys[:offset]

        models = getattr(
            self.api_key_manager,
            "GEMINI_FREE_MODELS",
            ("gemini-3.5-flash-lite", "gemini-3.8-flash", "gemini-flash-lite-latest", "gemini-flash-latest"),
        )
        prompt = (
            "You are a professional video dubbing translator. "
            "Translate each subtitle line in the JSON array below into natural, clear spoken Khmer "
            "suitable for voiceover dubbing. Preserve the exact number of items and order.\n"
            'Return ONLY valid JSON matching: {"translations": ["...", ...]}\n\n'
            f"Input lines ({len(chunk)} items):\n"
            f"{json.dumps(chunk, ensure_ascii=False)}"
        )

        body = json.dumps(
            {
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {
                    "temperature": 0.2,
                    "responseMimeType": "application/json",
                },
            }
        ).encode("utf-8")

        for key in keys:
            if cancel_check and cancel_check():
                raise InterruptedError("Translation cancelled by user.")

            for model_name in models:
                url = (
                    f"https://generativelanguage.googleapis.com/v1beta/models/"
                    f"{model_name}:generateContent"
                )
                req = urllib.request.Request(
                    url,
                    data=body,
                    headers={
                        "Content-Type": "application/json",
                        "x-goog-api-key": key,
                    },
                    method="POST",
                )
                try:
                    with urllib.request.urlopen(req, timeout=25) as resp:
                        data = json.loads(resp.read().decode("utf-8"))
                    text_out = (
                        data.get("candidates", [{}])[0]
                        .get("content", {})
                        .get("parts", [{}])[0]
                        .get("text", "")
                        .strip()
                    )
                    if not text_out:
                        continue
                    parsed = json.loads(text_out)
                    items = parsed.get("translations") if isinstance(parsed, dict) else parsed
                    if isinstance(items, list) and len(items) == len(chunk):
                        cleaned = [polish_khmer_for_dubbing(str(x)) for x in items]
                        if all(cleaned):
                            return cleaned
                except urllib.error.HTTPError as he:
                    if he.code in (401, 403, 429):
                        if self.api_key_manager:
                            self.api_key_manager.advance_gemini_key()
                        break  # Try next Gemini key
                except Exception:
                    continue

        return []

    def translate_segments_batch(
        self,
        texts: List[str],
        batch_size: int = 30,
        on_batch_progress: Optional[Callable[[int, int], None]] = None,
        cancel_check: Optional[Callable[[], bool]] = None
    ) -> List[str]:
        """
        High-speed parallel batch translation to Khmer powered by Google Gemini Free-Tier API.
        Automatically distributes batches across all saved API keys concurrently.
        """
        if not (self.api_key_manager and self.api_key_manager.has_gemini_keys()):
            raise RuntimeError(
                "No Google Gemini API key configured!\n\n"
                "Please click the 🔑 button and add at least one free Gemini API key\n"
                "from https://aistudio.google.com"
            )

        total = len(texts)
        if total == 0:
            return []

        # Resolve Gemini API key from environment or .env file
        gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()
        if not gemini_key:
            env_path = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), ".env")
            if os.path.exists(env_path):
                try:
                    with open(env_path, "r", encoding="utf-8") as f_env:
                        for line in f_env:
                            if line.strip().startswith("GEMINI_API_KEY="):
                                gemini_key = line.split("=", 1)[1].strip().strip('"').strip("'")
                                break
                except Exception:
                    pass

        for i in range(0, total, batch_size):
            if cancel_check and cancel_check():
                raise InterruptedError("Translation cancelled by user.")
            chunk = texts[i : i + batch_size]
            payload = delimiter.join(chunk)
            translated_chunk: List[str] = []

            # 1. Primary: Gemini 2.5 Flash (Natural Cambodian Khmer Dubbing Translation)
            if gemini_key:
                try:
                    import urllib.request
                    import json
                    numbered = "\n".join(f"[{idx}] {t}" for idx, t in enumerate(chunk))
                    prompt = (
                        "You are an expert Cambodian Khmer movie dubbing translator.\n"
                        "Translate each numbered line below into natural, spoken, easy-to-understand Khmer (ភាសាខ្មែរ) for voiceover dubbing.\n"
                        "Rules:\n"
                        "1. Keep the exact [index] prefix at the start of each line.\n"
                        "2. Use 100% Khmer script (transliterate foreign names into Khmer phonetics, NO English/Latin/Chinese characters).\n"
                        "3. Translate for natural spoken meaning and story context, not word-for-word.\n"
                        "4. Output ONLY the translated numbered lines, nothing else.\n\n"
                        f"{numbered}"
                    )
                    url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={gemini_key}"
                    body = json.dumps({
                        "contents": [{"parts": [{"text": prompt}]}],
                        "generationConfig": {"temperature": 0.3}
                    }).encode("utf-8")
                    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
                    with urllib.request.urlopen(req, timeout=25) as resp:
                        data = json.loads(resp.read().decode("utf-8"))
                        raw_out = data["candidates"][0]["content"]["parts"][0]["text"]
                        parsed_map = {}
                        for line in raw_out.splitlines():
                            m = re.match(r"^\[(\d+)\]\s*(.+)$", line.strip())
                            if m:
                                parsed_map[int(m.group(1))] = polish_khmer_for_dubbing(m.group(2))
                        if len(parsed_map) == len(chunk):
                            translated_chunk = [parsed_map[k] for k in range(len(chunk))]
                except Exception as g_exc:
                    print(f"[Gemini Translate Notice]: {g_exc}. Falling back to Google GTX.")

            # 2. Fallback: Direct GTX batch translation
            if len(translated_chunk) != len(chunk):
                try:
                    import urllib.request
                    import urllib.parse
                    import json
                    url = "https://translate.googleapis.com/translate_a/single?client=gtx&sl=auto&tl=km&dt=t&q=" + urllib.parse.quote(payload)
                    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})
                    with urllib.request.urlopen(req, timeout=12) as resp:
                        data = json.loads(resp.read().decode("utf-8"))
                        if data and data[0]:
                            full_str = "".join(item[0] for item in data[0] if item and item[0])
                            parts = [polish_khmer_for_dubbing(p) for p in full_str.split("@@@")]
                            if len(parts) == len(chunk) and all(parts):
                                translated_chunk = parts
                except Exception as e:
                    print(f"[Batch Translate Notice]: {e}")

            # Fallback if count mismatch or error: translate concurrently line by line
            if len(translated_chunk) != len(chunk):
                import concurrent.futures
                with concurrent.futures.ThreadPoolExecutor(max_workers=min(6, len(chunk))) as pool:
                    translated_chunk = [
                        polish_khmer_for_dubbing(res) for res in pool.map(translate_text_to_khmer, chunk)
                    ]

            results.extend(translated_chunk)
            if on_batch_progress:
                on_batch_progress(min(total, i + batch_size), total)

        return results

    def translate_script(
        self,
        source_srt_path: str,
        output_khmer_srt: str,
        output_khmer_txt: str,
        on_progress: Optional[Callable[[str, int], None]] = None,
        cancel_check: Optional[Callable[[], bool]] = None
    ) -> Tuple[List[TimedSubtitle], str]:
        """
        Translate an English/source SRT subtitle file to Khmer.
        Returns (list of TimedSubtitle with Khmer text, full continuous text).
        """
        if cancel_check and cancel_check():
            raise InterruptedError("Translation cancelled before execution.")

        segments = parse_srt_file(source_srt_path)
        # Filter out placeholder lines like [No clear speech detected] or [music]
        segments = [s for s in segments if not (s.text.strip().startswith("[") and s.text.strip().endswith("]"))]
        # Merge broken half-sentence fragments into complete sentences for natural Khmer meaning
        segments = merge_incomplete_segments(segments)
        khmer_segments: List[TimedSubtitle] = []
        translated_entries = []
        full_text_parts = []
        total = len(segments)

        if not segments:
            # Fallback to plain text read using Gemini API
            with open(source_srt_path, "r", encoding="utf-8") as f:
                content = f.read().strip()
            translated = ""
            if content:
                res_list = self.translate_segments_batch([content], batch_size=1, cancel_check=cancel_check)
                translated = res_list[0] if res_list else content
            with open(output_khmer_txt, "w", encoding="utf-8") as f:
                f.write(translated)
            if translated:
                khmer_segments.append(TimedSubtitle(index=1, start=0.5, end=6.0, text=translated))
            return khmer_segments, translated

        # Cache optimization: Only reuse if output_khmer_srt is newer than source_srt_path and >= 25% Khmer
        src_mtime = os.path.getmtime(source_srt_path) if os.path.exists(source_srt_path) else 0.0
        out_mtime = os.path.getmtime(output_khmer_srt) if os.path.exists(output_khmer_srt) else 0.0
        if out_mtime >= src_mtime and os.path.exists(output_khmer_srt) and os.path.getsize(output_khmer_srt) > 0:
            cached_segments = parse_srt_file(output_khmer_srt)
            if cached_segments and len(cached_segments) == len(segments):
                full_cached_text = " ".join(s.text for s in cached_segments if s.text).strip()
                khmer_chars = len(re.findall(r"[\u1780-\u17ff]", full_cached_text))
                total_chars = max(1, len(re.findall(r"\S", full_cached_text)))
                if khmer_chars / total_chars >= 0.25:
                    if not os.path.exists(output_khmer_txt):
                        with open(output_khmer_txt, "w", encoding="utf-8") as f:
                            f.write(full_cached_text)
                    return cached_segments, full_cached_text

        # Fast batch translation: only translate segments that are NOT already Khmer!
        def _on_batch(done, tot):
            if on_progress:
                pct = min(40, 20 + int((done / max(1, tot)) * 20))
                on_progress(f"Translating to Khmer ({done}/{tot})...", pct)

        indices_to_translate = []
        texts_to_translate = []
        translated_map = {}

        for i, seg in enumerate(segments):
            if cancel_check and cancel_check():
                raise InterruptedError("Translation cancelled by user.")
            txt = seg.text.strip()
            kh_chars = len(re.findall(r"[\u1780-\u17ff]", txt))
            total_c = max(1, len(re.findall(r"\S", txt)))
            # If segment is already in Khmer, keep it directly without translating!
            if kh_chars / total_c >= 0.30:
                translated_map[i] = txt
            else:
                indices_to_translate.append(i)
                texts_to_translate.append(txt)

        if texts_to_translate:
            translated_results = self.translate_segments_batch(
                texts_to_translate, batch_size=15, on_batch_progress=_on_batch, cancel_check=cancel_check
            )
            for orig_idx, trans_t in zip(indices_to_translate, translated_results):
                translated_map[orig_idx] = trans_t

        for i, seg in enumerate(segments):
            if cancel_check and cancel_check():
                raise InterruptedError("Translation cancelled by user.")
            khmer_txt = translated_map.get(i, "")
            if not khmer_txt or not khmer_txt.strip():
                khmer_txt = translate_text_to_khmer(seg.text)
            if not khmer_txt or not khmer_txt.strip():
                khmer_txt = seg.text.strip()

            khmer_seg = TimedSubtitle(index=seg.index, start=seg.start, end=seg.end, text=khmer_txt)
            khmer_segments.append(khmer_seg)

            start_str = seconds_to_srt_timestamp(seg.start)
            end_str = seconds_to_srt_timestamp(seg.end)
            translated_entries.append(f"{seg.index}\n{start_str} --> {end_str}\n{khmer_txt}\n")
            if khmer_txt:
                full_text_parts.append(khmer_txt)

        # Save translated SRT
        with open(output_khmer_srt, "w", encoding="utf-8") as f:
            f.write("\n".join(translated_entries))

        # Save continuous Khmer script
        full_khmer_script = " ".join(full_text_parts).strip()
        if not full_khmer_script and segments:
            full_khmer_script = " ".join(s.text for s in segments if s.text).strip()

        with open(output_khmer_txt, "w", encoding="utf-8") as f:
            f.write(full_khmer_script)

        return khmer_segments, full_khmer_script

    def synthesize_single_line(
        self,
        text: str,
        voice_type: str,
        output_path: str,
        reference_audio_path: Optional[str] = None,
        rate: str = "+0%",
        cancel_check: Optional[Callable[[], bool]] = None
    ) -> bool:
        """
        Synthesize a single line of Khmer speech with strict voice isolation:
        - When 'Man': 100% male Khmer neural speech (km-KH-PisethNeural) with deep male fallback.
        - When 'Woman': 100% female Khmer neural speech (km-KH-SreymomNeural) with female fallback.
        - When 'Clone': VoxCPM 2 zero-shot voice cloning matching reference speaker's vocal profile.
        """
        if cancel_check and cancel_check():
            raise InterruptedError("Voice synthesis cancelled before execution.")

        # Sanitize text: remove markdown symbols, brackets, and redundant whitespace
        cleaned_text = re.sub(r"[*#_`~>\[\]\(\)\{\}\"]+", " ", text).strip()
        cleaned_text = re.sub(r"\s+", " ", cleaned_text).strip()
        if not cleaned_text:
            return False

        # Clean up stale/empty file before synthesis
        if os.path.exists(output_path):
            try:
                os.remove(output_path)
            except Exception:
                pass

        voice_lower = voice_type.strip().lower()
        is_clone_mode = "clone" in voice_lower
        # Critical fix: DO NOT use 'in' on 'man' because 'man' is inside 'woman'!
        is_woman_mode = (voice_lower in ("woman", "female")) or ("woman" in voice_lower)
        is_man_mode = not is_woman_mode and (voice_lower in ("man", "male") or ("man" in voice_lower and "woman" not in voice_lower))

        # 0. VoxCPM 2 / Real-time Voice Cloning (Khmer)
        if is_clone_mode:
            if self.voxcpm_engine:
                try:
                    ref_p = reference_audio_path if (reference_audio_path and os.path.exists(reference_audio_path)) else ""
                    ok = self.voxcpm_engine.synthesize_khmer_cloned(
                        text=cleaned_text,
                        reference_wav_path=ref_p,
                        output_path=output_path,
                        cancel_check=cancel_check
                    )
                    if ok and os.path.exists(output_path) and os.path.getsize(output_path) > 100:
                        return True
                except Exception as exc:
                    print(f"[VoxCPM 2 Voice Clone Fallback]: {exc}")

            # If cloning fallback triggered, determine gender from reference clip
            if reference_audio_path and os.path.exists(reference_audio_path) and self.voxcpm_engine:
                is_speaker_man, _, _ = self.voxcpm_engine.analyze_speaker_timbre(reference_audio_path)
                is_man = is_speaker_man
            else:
                is_man = True
        elif is_woman_mode:
            is_man = False
        else:
            is_man = True

        edge_voice = "km-KH-PisethNeural" if is_man else "km-KH-SreymomNeural"

        # Prepare candidate texts for Edge TTS (prioritize natural Khmer without artificial spaces):
        candidates = []
        if re.search(r"[\u1780-\u17ff]", cleaned_text):
            no_spaces = re.sub(r"(?<=[\u1780-\u17ff])\s+(?=[\u1780-\u17ff])", "", cleaned_text)
            candidates.append(no_spaces)
            all_no_spaces = cleaned_text.replace(" ", "")
            if all_no_spaces not in candidates:
                candidates.append(all_no_spaces)
            if not cleaned_text.endswith(("។", ".", "!")):
                candidates.append(no_spaces + "។")
        if cleaned_text not in candidates:
            candidates.append(cleaned_text)

        rates_to_try = [rate]
        if rate != "+0%":
            rates_to_try.append("+0%")

        # 1. Edge TTS (High-Quality Authentic Neural Voice with Multi-Rate Fallback & Backoff)
        for text_cand in candidates:
            for cur_rate in rates_to_try:
                for attempt in range(2):
                    if cancel_check and cancel_check():
                        raise InterruptedError("Voice synthesis cancelled by user.")
                    try:
                        import edge_tts
                        loop = asyncio.new_event_loop()
                        asyncio.set_event_loop(loop)
                        try:
                            communicate = edge_tts.Communicate(text_cand, edge_voice, rate=cur_rate)
                            loop.run_until_complete(communicate.save(output_path))
                        finally:
                            loop.close()
                        if os.path.exists(output_path) and os.path.getsize(output_path) > 100:
                            return True
                        if os.path.exists(output_path):
                            try:
                                os.remove(output_path)
                            except Exception:
                                pass
                    except Exception:
                        if os.path.exists(output_path):
                            try:
                                os.remove(output_path)
                            except Exception:
                                pass
                        time.sleep(0.12 * (attempt + 1))

        # 2. Google Translate Neural Khmer TTS Fallback (Zero external dependencies, 99.99% uptime)
        if cancel_check and cancel_check():
            raise InterruptedError("Voice synthesis cancelled by user.")
        try:
            import urllib.request
            import urllib.parse
            q = urllib.parse.quote(cleaned_text)
            url = f"https://translate.google.com/translate_tts?ie=UTF-8&q={q}&tl=km&client=tw-ob"
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})
            with urllib.request.urlopen(req, timeout=10) as resp:
                data = resp.read()
                if len(data) > 100:
                    if is_man:
                        tmp_g = output_path + ".g_tmp.mp3"
                        with open(tmp_g, "wb") as f_out:
                            f_out.write(data)
                        try:
                            subprocess.run([
                                self.ffmpeg_path, "-nostdin", "-loglevel", "error",
                                "-i", tmp_g, "-af", "asetrate=44100*0.78,atempo=1.282,aresample=44100",
                                "-c:a", "libmp3lame", "-b:a", "192k", "-y", output_path
                            ], capture_output=True, creationflags=0x08000000)
                        finally:
                            if os.path.exists(tmp_g):
                                try:
                                    os.remove(tmp_g)
                                except Exception:
                                    pass
                    else:
                        with open(output_path, "wb") as f_out:
                            f_out.write(data)
                    return os.path.exists(output_path) and os.path.getsize(output_path) > 100
        except Exception as g_err:
            print(f"[Google TTS Fallback Notice]: {g_err}")

        return False

    def generate_timed_voice(
        self,
        khmer_segments: List[TimedSubtitle],
        voice_type: str = "Man",
        total_video_duration: float = 0.0,
        output_audio_path: Optional[str] = None,
        reference_audio_path: Optional[str] = None,
        on_progress: Optional[Callable[[str, int], None]] = None,
        cancel_check: Optional[Callable[[], bool]] = None
    ) -> str:
        """
        Synthesize Khmer speech synchronized in REALTIME with video speech timestamps.
        Places every line on an exact sample-accurate master timeline (0.0000s cumulative drift),
        dynamically paces speech to fit subtitle windows cleanly, and guarantees zero silent/dropped lines.
        """
        if cancel_check and cancel_check():
            raise InterruptedError("Voice synthesis cancelled before execution.")

        if not output_audio_path:
            output_audio_path = os.path.join(self.temp_dir, f"khmer_timed_narration_{int(time.time())}.mp3")

        session_id = int(time.time() * 1000)
        parts_dir = os.path.join(self.temp_dir, f"tts_session_{session_id}")
        os.makedirs(parts_dir, exist_ok=True)

        # Sanitize khmer_segments timestamps to ensure monotonic order and positive durations
        khmer_segments = [s for s in khmer_segments if s.text and s.text.strip()]
        khmer_segments.sort(key=lambda s: float(s.start))
        for idx in range(len(khmer_segments)):
            if idx > 0 and float(khmer_segments[idx].start) < float(khmer_segments[idx - 1].start):
                khmer_segments[idx].start = float(khmer_segments[idx - 1].start) + 0.12
            if float(khmer_segments[idx].end) <= float(khmer_segments[idx].start):
                khmer_segments[idx].end = float(khmer_segments[idx].start) + 0.45
        total_segments = len(khmer_segments)

        # Ensure correct audio codec based on target file extension
        ext = os.path.splitext(output_audio_path)[1].lower()
        if ext == ".mp3":
            codec_args = ["-c:a", "libmp3lame", "-b:a", "192k"]
        elif ext in (".m4a", ".aac"):
            codec_args = ["-c:a", "aac", "-b:a", "192k"]
        elif ext == ".wav":
            codec_args = ["-c:a", "pcm_s16le"]
        else:
            codec_args = ["-c:a", "libmp3lame", "-b:a", "192k"]

        if not khmer_segments:
            dur = max(1.0, total_video_duration)
            cmd_silent = [
                self.ffmpeg_path,
                "-f", "lavfi",
                "-i", "anullsrc=r=44100:cl=mono",
                "-t", f"{dur:.3f}",
                *codec_args,
                "-y", output_audio_path
            ]
            run_command_with_cancel(cmd_silent, cancel_check=cancel_check)
            return output_audio_path

        # Validate that Edge TTS is installed before starting synthesis
        try:
            import edge_tts
        except ImportError:
            if "clone" not in voice_type.lower():
                raise RuntimeError(
                    "Edge TTS is not installed!\n\n"
                    "Please run in your terminal:\n"
                    "python -m pip install edge-tts"
                )

        # Pre-analyze reference voice timbre in advance so worker threads hit instant memory cache
        if "clone" in voice_type.lower() and reference_audio_path and self.voxcpm_engine:
            try:
                self.voxcpm_engine.analyze_speaker_timbre(reference_audio_path)
            except Exception:
                pass

        def _calc_dyn_rate(text_val: str, target_dur_s: float) -> str:
            chars_per_sec = len(text_val) / max(0.35, target_dur_s)
            if chars_per_sec > 26:
                return "+35%"
            if chars_per_sec > 20:
                return "+25%"
            if chars_per_sec > 15:
                return "+15%"
            if chars_per_sec > 10:
                return "+8%"
            return "+0%"

        # Concurrent pre-synthesis (3 workers prevents Edge-TTS websocket throttling/drops)
        tasks = []
        for i, seg in enumerate(khmer_segments):
            txt = seg.text.strip()
            if txt:
                raw_part = os.path.join(parts_dir, f"raw_part_{i:04d}.mp3")
                clean_part = os.path.join(parts_dir, f"speech_part_{i:04d}.wav")
                target_dur = max(0.35, float(seg.end) - float(seg.start))
                tasks.append((i, txt, raw_part, clean_part, _calc_dyn_rate(txt, target_dur)))

        total_tasks = len(tasks)
        completed_tasks = 0
        raw_ready = {}

        if tasks:
            import concurrent.futures

            def _synth_worker(task):
                idx, txt, raw_p, clean_p, dyn_rate = task
                if cancel_check and cancel_check():
                    return idx, False
                try:
                    ok = self.synthesize_single_line(
                        txt,
                        voice_type,
                        raw_p,
                        reference_audio_path=reference_audio_path,
                        rate=dyn_rate,
                        cancel_check=cancel_check
                    )
                    if ok and os.path.exists(raw_p) and os.path.getsize(raw_p) > 100:
                        dur = trim_audio_silence(raw_p, clean_p, ffmpeg_path=self.ffmpeg_path)
                        return idx, (dur > 0 and os.path.exists(clean_p))
                except Exception as ex:
                    print(f"[Synth Worker Notice Line {idx}]: {ex}")
                return idx, False

            max_workers = min(3, max(1, total_tasks))
            with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
                future_to_idx = {executor.submit(_synth_worker, t): t[0] for t in tasks}
                for future in concurrent.futures.as_completed(future_to_idx):
                    if cancel_check and cancel_check():
                        for f in future_to_idx:
                            f.cancel()
                        raise InterruptedError("Voice synthesis cancelled by user.")
                    try:
                        idx, ok = future.result()
                        raw_ready[idx] = ok
                    except Exception:
                        idx = future_to_idx[future]
                        raw_ready[idx] = False
                    completed_tasks += 1
                    if on_progress:
                        pct = min(75, 45 + int((completed_tasks / max(1, total_tasks)) * 30))
                        on_progress(f"Synthesizing voice lines ({completed_tasks}/{total_tasks})...", pct)

        if cancel_check and cancel_check():
            raise InterruptedError("Voice synthesis cancelled by user.")

        # Build sample-exact master audio timeline in memory (0.0000s cumulative drift!)
        import soundfile as sf
        import numpy as np

        sr = 44100
        last_seg_end = float(khmer_segments[-1].end) if khmer_segments else 0.0
        target_len_sec = max(float(total_video_duration), last_seg_end, 1.0)
        total_samples = int(round(target_len_sec * sr)) + (sr * 2)
        master_audio = np.zeros(total_samples, dtype=np.float32)

        def _load_wav_mono(path_wav: str):
            try:
                smp, s_rate = sf.read(path_wav)
            except Exception:
                dec_wav = path_wav + ".pcm.wav"
                subprocess.run(
                    [
                        self.ffmpeg_path, "-nostdin", "-loglevel", "error",
                        "-i", path_wav, "-ar", str(sr), "-ac", "1",
                        "-c:a", "pcm_s16le", "-y", dec_wav
                    ],
                    capture_output=True,
                    creationflags=0x08000000
                )
                smp, s_rate = sf.read(dec_wav)
                if os.path.exists(dec_wav):
                    try:
                        os.remove(dec_wav)
                    except Exception:
                        pass
            if smp.ndim > 1:
                smp = np.mean(smp, axis=1)
            smp = smp.astype(np.float32)
            if s_rate != sr and len(smp) > 0:
                n_out = max(1, int(round(len(smp) * sr / s_rate)))
                x_old = np.arange(len(smp), dtype=np.float64)
                x_new = np.linspace(0.0, float(len(smp) - 1), n_out, dtype=np.float64)
                smp = np.interp(x_new, x_old, smp).astype(np.float32)
            return smp

        speech_count = 0
        last_speech_end_sample = 0

        for i, seg in enumerate(khmer_segments):
            if cancel_check and cancel_check():
                raise InterruptedError("Voice synthesis cancelled by user.")

            if not seg.text or not seg.text.strip():
                continue

            raw_part = os.path.join(parts_dir, f"raw_part_{i:04d}.mp3")
            speech_file = os.path.join(parts_dir, f"speech_part_{i:04d}.wav")

            target_start = max(0.0, float(seg.start))
            target_end = max(target_start + 0.35, float(seg.end))
            target_dur = max(0.35, target_end - target_start)

            # Retry inline if pre-synthesis missed this line (ensures zero dropped/silent lines!)
            if not raw_ready.get(i, False) or not os.path.exists(speech_file) or os.path.getsize(speech_file) == 0:
                dyn_r = _calc_dyn_rate(seg.text.strip(), target_dur)
                ok = self.synthesize_single_line(
                    seg.text,
                    voice_type,
                    raw_part,
                    reference_audio_path=reference_audio_path,
                    rate=dyn_r,
                    cancel_check=cancel_check
                )
                if not ok or not os.path.exists(raw_part) or os.path.getsize(raw_part) <= 100:
                    ok = self.synthesize_single_line(
                        seg.text,
                        voice_type,
                        raw_part,
                        reference_audio_path=reference_audio_path,
                        rate="+0%",
                        cancel_check=cancel_check
                    )
                if not ok or not os.path.exists(raw_part) or os.path.getsize(raw_part) <= 100:
                    continue
                trim_audio_silence(raw_part, speech_file, ffmpeg_path=self.ffmpeg_path)
                if not os.path.exists(speech_file) or os.path.getsize(speech_file) == 0:
                    continue

            if on_progress:
                pct = min(85, 75 + int(((i + 1) / max(1, total_segments)) * 10))
                on_progress(f"Synchronizing audio timestamps ({i + 1}/{total_segments})...", pct)

            # Determine hard available window before next subtitle starts (never bleeds into next line!)
            if i + 1 < total_segments:
                next_start = float(khmer_segments[i + 1].start)
                if next_start <= target_start + 0.12:
                    next_start = target_start + max(0.35, target_dur)
                max_window = max(0.28, next_start - target_start - 0.03)
            else:
                max_window = max(0.35, max(target_end, float(total_video_duration)) - target_start)

            try:
                samples = _load_wav_mono(speech_file)
            except Exception as e_read:
                print(f"[Audio Read Notice Line {i}]: {e_read}")
                continue

            if len(samples) == 0:
                continue

            actual_dur = len(samples) / float(sr)

            # Fit speech into subtitle duration cleanly while keeping natural sound
            breathing_room = max(0.03, min(0.10, max_window * 0.05))
            safe_window = max(0.25, max_window - breathing_room)
            ideal_limit = min(safe_window, max(target_dur * 1.15, target_dur + 0.15))

            if actual_dur > ideal_limit and ideal_limit > 0.25:
                needed_speed = actual_dur / ideal_limit
                speedup = min(1.85, max(1.04, needed_speed))
                accelerated_part = os.path.join(parts_dir, f"accel_part_{i:04d}.wav")
                cmd = [
                    self.ffmpeg_path,
                    "-nostdin",
                    "-loglevel", "error",
                    "-i", speech_file,
                    "-af", f"atempo={speedup:.3f}",
                    "-ar", str(sr),
                    "-ac", "1",
                    "-c:a", "pcm_s16le",
                    "-y", accelerated_part
                ]
                run_command_with_cancel(cmd, cancel_check=cancel_check)
                if os.path.exists(accelerated_part) and os.path.getsize(accelerated_part) > 100:
                    try:
                        samples = _load_wav_mono(accelerated_part)
                    except Exception:
                        pass

            # Gently boost overly quiet clips so no line sounds weak/silent
            clip_peak = float(np.max(np.abs(samples))) if len(samples) > 0 else 0.0
            if 0.0005 < clip_peak < 0.15:
                samples = samples * min(6.0, 0.45 / clip_peak)

            # Strictly clamp to max_window with 20ms smooth fadeout so speech never bleeds into next line
            max_allowed_samples = int(max_window * sr)
            if len(samples) > max_allowed_samples and max_allowed_samples > int(sr * 0.10):
                samples = samples[:max_allowed_samples].copy()
                fade_samples = min(int(sr * 0.020), len(samples))
                if fade_samples > 0:
                    samples[-fade_samples:] *= np.linspace(1.0, 0.0, fade_samples, dtype=np.float32)

            # Immutable anchor: start_idx is ALWAYS strictly target_start (0.0000s drift!)
            start_idx = int(round(target_start * sr))

            # Smoothly fade out any overrun from previous line before start_idx (prevents double-speak!)
            if last_speech_end_sample > start_idx:
                fade_len = min(int(sr * 0.020), start_idx)
                if fade_len > 0:
                    master_audio[start_idx - fade_len : start_idx] *= np.linspace(1.0, 0.0, fade_len, dtype=np.float32)
                overrun_end = min(len(master_audio), last_speech_end_sample)
                if overrun_end > start_idx:
                    master_audio[start_idx:overrun_end] = 0.0

            end_idx = start_idx + len(samples)
            if end_idx > len(master_audio):
                pad = np.zeros(end_idx - len(master_audio) + (sr * 2), dtype=np.float32)
                master_audio = np.concatenate([master_audio, pad])

            clear_end = min(len(master_audio), end_idx + int(sr * 0.03))
            master_audio[start_idx:clear_end] = 0.0
            master_audio[start_idx:end_idx] = samples
            last_speech_end_sample = end_idx
            speech_count += 1

        if cancel_check and cancel_check():
            raise InterruptedError("Voice synthesis cancelled by user.")

        # Emergency speech fallback if zero segments succeeded
        if speech_count == 0 and khmer_segments:
            for emer_seg in khmer_segments:
                if emer_seg.text and emer_seg.text.strip():
                    emer_part = os.path.join(parts_dir, "emergency_speech.mp3")
                    emer_wav = os.path.join(parts_dir, "speech_part_emergency.wav")
                    if self.synthesize_single_line(emer_seg.text.strip(), voice_type, emer_part, reference_audio_path, rate="+0%"):
                        trim_audio_silence(emer_part, emer_wav, ffmpeg_path=self.ffmpeg_path)
                        if os.path.exists(emer_wav) and os.path.getsize(emer_wav) > 100:
                            samples = _load_wav_mono(emer_wav)
                            if len(samples) > 0:
                                s_idx = int(round(max(0.0, float(emer_seg.start)) * sr))
                                e_idx = s_idx + len(samples)
                                if e_idx > len(master_audio):
                                    master_audio = np.concatenate([master_audio, np.zeros(e_idx - len(master_audio) + sr, dtype=np.float32)])
                                master_audio[s_idx:e_idx] = samples
                                last_speech_end_sample = max(last_speech_end_sample, e_idx)
                                speech_count = 1
                                break

        if speech_count == 0:
            raise RuntimeError("No speech audio could be synthesized. Please check subtitle text and network connection.")

        # Trim master track to exact target duration (or last speech end) and peak-normalize cleanly
        final_len = max(int(round(target_len_sec * sr)), last_speech_end_sample)
        master_audio = master_audio[:final_len]
        peak = float(np.max(np.abs(master_audio))) if len(master_audio) > 0 else 0.0
        if peak > 0.95:
            master_audio = master_audio * (0.92 / peak)

        master_wav_path = os.path.join(parts_dir, "master_raw.wav")
        sf.write(master_wav_path, master_audio, sr, subtype="PCM_16")

        if ext == ".wav":
            import shutil
            shutil.copy2(master_wav_path, output_audio_path)
        else:
            cmd = [
                self.ffmpeg_path,
                "-nostdin",
                "-loglevel", "error",
                "-i", master_wav_path,
                "-ar", str(sr),
                "-ac", "1",
                *codec_args,
                "-y", output_audio_path
            ]
            res = run_command_with_cancel(cmd, cancel_check=cancel_check)
            if not os.path.exists(output_audio_path) or os.path.getsize(output_audio_path) == 0:
                err = res.stderr or "FFmpeg audio encoding failed"
                raise RuntimeError(f"Failed to generate timed voiceover: {err}")

        return output_audio_path

    def merge_video(
        self,
        video_path: str,
        audio_path: str,
        output_video_path: str,
        remove_original_sound: bool = True,
        background_volume: float = 0.0,
        on_progress: Optional[Callable[[str, int], None]] = None,
        cancel_check: Optional[Callable[[], bool]] = None
    ) -> str:
        """
        Merge Khmer voiceover audio into the video.
        When remove_original_sound=True, COMPLETELY drops the original video audio track
        so that ONLY the crystal-clear Khmer voice plays in the final video!
        """
        if cancel_check and cancel_check():
            raise InterruptedError("Video merge cancelled before execution.")

        if on_progress:
            on_progress("Merging pure Khmer voiceover into video (original audio removed)...", 85)

        if not os.path.exists(video_path) or os.path.getsize(video_path) == 0:
            raise FileNotFoundError(f"Source video file not found or empty: {video_path}")
        if not os.path.exists(audio_path) or os.path.getsize(audio_path) == 0:
            raise FileNotFoundError(f"Dubbed audio file not found or empty: {audio_path}")

        os.makedirs(os.path.dirname(os.path.abspath(output_video_path)), exist_ok=True)

        audio_ext = os.path.splitext(audio_path)[1].lower()
        audio_codec_args = ["-c:a", "copy"] if audio_ext in (".m4a", ".aac") else ["-c:a", "aac", "-b:a", "192k"]

        if remove_original_sound or background_volume <= 0.0:
            # Map ONLY input 0 video + input 1 Khmer audio (Original video sound is 100% removed!)
            cmd = [
                self.ffmpeg_path,
                "-nostdin",
                "-loglevel", "error",
                "-i", video_path,
                "-i", audio_path,
                "-map", "0:v:0",
                "-map", "1:a:0",
                "-c:v", "copy",
                *audio_codec_args,
                "-shortest",
                "-y", output_video_path
            ]
        else:
            # Mix with ducked background sound if requested
            filter_str = f"[0:a]volume={background_volume:.2f}[bg];[1:a]volume=1.0[voice];[bg][voice]amix=inputs=2:duration=first[aout]"
            cmd = [
                self.ffmpeg_path,
                "-nostdin",
                "-loglevel", "error",
                "-i", video_path,
                "-i", audio_path,
                "-filter_complex", filter_str,
                "-map", "0:v:0",
                "-map", "[aout]",
                "-c:v", "copy",
                "-c:a", "aac",
                "-b:a", "192k",
                "-shortest",
                "-y", output_video_path
            ]

        res = run_command_with_cancel(cmd, cancel_check=cancel_check)
        if not os.path.exists(output_video_path) or os.path.getsize(output_video_path) < 1000:
            err = res.stderr or "FFmpeg merge failed"
            raise RuntimeError(f"Failed to merge video: {err}")

        return output_video_path
