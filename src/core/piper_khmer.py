"""
Khmer TTS Engine (`km_KH-piseth-ep569.onnx` offline + `edge-tts` `km-KH-PisethNeural` online fallback).
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import threading
import uuid
from typing import Dict, List, Optional


class PiperKhmerTTS:
    """Thread-safe Khmer speech synthesizer (offline Piper ONNX with automatic online Edge-TTS fallback)."""

    def __init__(self, model_path: Optional[str] = None, config_path: Optional[str] = None):
        base_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        candidates = [
            model_path,
            os.path.join(base_dir, "models", "piper", "km_KH-piseth-ep569.onnx"),
            os.path.join(os.path.expanduser("~"), "Downloads", "km_KH-piseth-ep569.onnx"),
        ]
        self.model_path = next((p for p in candidates if p and os.path.exists(p)), "")
        self.config_path = config_path or (self.model_path + ".json" if self.model_path else "")
        self._lock = threading.Lock()
        self._infer_lock = threading.Lock()
        self._session = None
        self._config: Dict = {}
        self._id_map: Dict[str, List[int]] = {}
        self._sample_rate: int = 22050
        self._noise_scale: float = 0.667
        self._length_scale: float = 1.0
        self._noise_w: float = 0.8
        local_ffmpeg = os.path.join(base_dir, "bin", "ffmpeg.exe")
        if os.path.exists(local_ffmpeg):
            self._ffmpeg_path = local_ffmpeg
        else:
            try:
                import imageio_ffmpeg
                self._ffmpeg_path = imageio_ffmpeg.get_ffmpeg_exe()
            except Exception:
                self._ffmpeg_path = "ffmpeg"

    @property
    def has_local_model(self) -> bool:
        return bool(self.model_path and os.path.exists(self.model_path) and os.path.exists(self.config_path))

    @property
    def is_available(self) -> bool:
        if self.has_local_model:
            return True
        try:
            import edge_tts  # noqa: F401
            return True
        except Exception:
            return False

    def _ensure_loaded(self) -> None:
        if self._session is not None:
            return
        with self._lock:
            if self._session is not None:
                return
            if not self.is_available:
                raise FileNotFoundError(
                    "Offline Khmer voice model 'km_KH-piseth-ep569.onnx' not found in models/piper/ or Downloads/."
                )
            with open(self.config_path, "r", encoding="utf-8") as f:
                self._config = json.load(f)
            self._id_map = self._config.get("phoneme_id_map", {})
            self._sample_rate = int((self._config.get("audio") or {}).get("sample_rate", 22050))
            inf = self._config.get("inference") or {}
            self._noise_scale = float(inf.get("noise_scale", 0.667))
            self._length_scale = float(inf.get("length_scale", 1.0))
            self._noise_w = float(inf.get("noise_w", 0.8))

            import onnxruntime as ort
            opts = ort.SessionOptions()
            opts.intra_op_num_threads = 2
            self._session = ort.InferenceSession(
                self.model_path,
                sess_options=opts,
                providers=["CPUExecutionProvider"],
            )

    def _text_to_ids(self, text: str) -> List[int]:
        """Convert Khmer text directly to Piper VITS phoneme IDs with intersperse padding."""
        cleaned = re.sub(r"[\u200b\u200c\u200d\ufeff\u00a0]+", "", text or "")
        cleaned = re.sub(r"\s+", " ", cleaned).strip()
        if not cleaned:
            return []

        pad_id = self._id_map.get("_", [0])[0]
        bos_id = self._id_map.get("^", [1])[0]
        eos_id = self._id_map.get("$", [2])[0]

        ids: List[int] = [bos_id, pad_id]
        for ch in cleaned:
            mapped = self._id_map.get(ch)
            if mapped:
                for m_id in mapped:
                    ids.append(int(m_id))
                    ids.append(pad_id)
        ids.append(eos_id)
        return ids

    def _synthesize_online_edge_tts(
        self,
        text: str,
        output_wav_path: str,
        speed_multiplier: float = 1.0,
    ) -> bool:
        """Online fallback using Microsoft Edge-TTS (km-KH-PisethNeural) when local ONNX is absent."""
        import edge_tts

        cleaned = re.sub(r"[\u200b\u200c\u200d\ufeff\u00a0]+", "", text or "")
        cleaned = re.sub(r"\s+", " ", cleaned).strip()
        if not cleaned:
            return False

        pct = int(round((max(0.6, min(1.8, float(speed_multiplier))) - 1.0) * 100))
        rate_str = f"{pct:+d}%"

        os.makedirs(os.path.dirname(os.path.abspath(output_wav_path)), exist_ok=True)
        tmp_mp3 = f"{output_wav_path}.{uuid.uuid4().hex[:8]}.mp3"

        async def _run_tts():
            comm = edge_tts.Communicate(cleaned, voice="km-KH-PisethNeural", rate=rate_str)
            await comm.save(tmp_mp3)

        try:
            try:
                asyncio.get_running_loop()
                has_loop = True
            except RuntimeError:
                has_loop = False

            if has_loop:
                err_holder = []
                def _runner():
                    try:
                        asyncio.run(_run_tts())
                    except Exception as exc:
                        err_holder.append(exc)
                t = threading.Thread(target=_runner, daemon=True)
                t.start()
                t.join(timeout=45)
                if err_holder:
                    raise err_holder[0]
            else:
                asyncio.run(_run_tts())

            if not os.path.exists(tmp_mp3) or os.path.getsize(tmp_mp3) < 100:
                return False

            cmd = [
                self._ffmpeg_path, "-nostdin", "-loglevel", "error",
                "-i", tmp_mp3, "-ar", "22050", "-ac", "1", "-c:a", "pcm_s16le",
                "-y", output_wav_path,
            ]
            subprocess.run(cmd, capture_output=True, creationflags=0x08000000)
            return os.path.exists(output_wav_path) and os.path.getsize(output_wav_path) > 100
        finally:
            if os.path.exists(tmp_mp3):
                try:
                    os.remove(tmp_mp3)
                except Exception:
                    pass

    def synthesize_to_wav(
        self,
        text: str,
        output_wav_path: str,
        speed_multiplier: float = 1.0,
    ) -> bool:
        """Synthesize Khmer text to a WAV file (offline Piseth ONNX if present, else online Edge-TTS Piseth)."""
        if not self.has_local_model:
            return self._synthesize_online_edge_tts(text, output_wav_path, speed_multiplier=speed_multiplier)

        self._ensure_loaded()
        phoneme_ids = self._text_to_ids(text)
        if len(phoneme_ids) <= 3:
            return False

        import numpy as np
        import soundfile as sf

        eff_length_scale = max(0.55, min(1.5, self._length_scale / max(0.5, float(speed_multiplier))))
        x = np.expand_dims(np.array(phoneme_ids, dtype=np.int64), 0)
        x_lengths = np.array([len(phoneme_ids)], dtype=np.int64)
        scales = np.array([self._noise_scale, eff_length_scale, self._noise_w], dtype=np.float32)

        inputs = {
            "input": x,
            "input_lengths": x_lengths,
            "scales": scales,
        }
        input_names = {inp.name for inp in self._session.get_inputs()}
        if "sid" in input_names:
            inputs["sid"] = np.array([0], dtype=np.int64)

        with self._infer_lock:
            audio = self._session.run(None, inputs)[0]

        wav = np.squeeze(audio).astype(np.float32)
        if wav.size < 100:
            return False

        os.makedirs(os.path.dirname(os.path.abspath(output_wav_path)), exist_ok=True)
        sf.write(output_wav_path, wav, self._sample_rate, subtype="PCM_16")
        return os.path.exists(output_wav_path) and os.path.getsize(output_wav_path) > 100
