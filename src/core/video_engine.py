"""
Core Video Engine: Handles FFmpeg streaming, frame extraction, audio extraction, and media probing.
"""

import os
import re
import json
import shutil
import subprocess
import time


class VideoEngine:
    """Provides methods to probe and process video files using local or system FFmpeg."""

    def __init__(self, base_dir=None):
        if base_dir is None:
            base_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        self.base_dir = base_dir

        self.ffmpeg_path = self._find_binary("ffmpeg.exe", "ffmpeg")
        self.ffprobe_path = self._find_binary("ffprobe.exe", "ffprobe")
        self.temp_dir = os.path.join(self.base_dir, "temp")
        os.makedirs(self.temp_dir, exist_ok=True)

    def _can_execute(self, path):
        """Verify binary exists AND is not blocked by Windows Smart App Control (WinError 4551)."""
        if not path:
            return False
        try:
            res = subprocess.run(
                [path, "-version"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=4,
                creationflags=0x08000000,
            )
            return res.returncode == 0
        except Exception:
            return False

    def _find_binary(self, filename, cmd_name):
        candidates = []

        # 1. Check in bin/
        local_bin = os.path.join(self.base_dir, "bin", filename)
        if os.path.exists(local_bin):
            candidates.append(local_bin)

        # 2. Check in root
        root_bin = os.path.join(self.base_dir, filename)
        if os.path.exists(root_bin):
            candidates.append(root_bin)

        # 3. Check system PATH
        for name in (cmd_name, filename):
            which_path = shutil.which(name)
            if which_path and which_path not in candidates:
                candidates.append(which_path)

        # 4. Fallback to imageio_ffmpeg if looking for ffmpeg
        if "ffmpeg" in cmd_name.lower():
            try:
                import imageio_ffmpeg
                exe = imageio_ffmpeg.get_ffmpeg_exe()
                if exe and os.path.exists(exe) and exe not in candidates:
                    candidates.append(exe)
            except Exception:
                pass

        for candidate in candidates:
            if self._can_execute(candidate):
                return candidate

        return cmd_name

    def _has_binary(self, path):
        if not path:
            return False
        if os.path.isabs(path) or os.sep in path or "/" in path:
            return os.path.exists(path)
        return shutil.which(path) is not None

    def format_time_hms(self, seconds):
        s = int(seconds)
        h = s // 3600
        m = (s % 3600) // 60
        sec = s % 60
        return f"{h:02d}:{m:02d}:{sec:02d}"

    def probe_video_metadata(self, filepath):
        """
        Probe duration, width, height, and audio stream existence.
        Uses ffprobe if available, and seamlessly falls back to ffmpeg -i parsing.
        Returns dict: {'duration': float, 'width': int, 'height': int, 'has_audio': bool}
        """
        result = {
            "duration": 0.0,
            "width": 640,
            "height": 360,
            "has_audio": False
        }
        if not os.path.exists(filepath):
            return result

        # 1. Try ffprobe if available
        if self._has_binary(self.ffprobe_path):
            try:
                cmd = [
                    self.ffprobe_path,
                    "-v", "error",
                    "-show_entries", "stream=codec_type,width,height,duration:format=duration",
                    "-of", "json",
                    filepath
                ]
                res = subprocess.run(cmd, capture_output=True, text=True, creationflags=0x08000000)
                if res.stdout:
                    data = json.loads(res.stdout)
                    # Duration from format
                    if "format" in data and "duration" in data["format"]:
                        try:
                            result["duration"] = float(data["format"]["duration"])
                        except Exception:
                            pass

                    # Streams
                    for s in data.get("streams", []):
                        if s.get("codec_type") == "video":
                            if "width" in s and "height" in s:
                                result["width"] = int(s["width"])
                                result["height"] = int(s["height"])
                            if result["duration"] <= 0 and "duration" in s:
                                try:
                                    result["duration"] = float(s["duration"])
                                except Exception:
                                    pass
                        elif s.get("codec_type") == "audio":
                            result["has_audio"] = True
            except Exception:
                pass

        # 2. Fallback to parsing ffmpeg -i output if ffprobe is missing or incomplete
        if (result["duration"] <= 0 or result["width"] == 640) and self._has_binary(self.ffmpeg_path):
            try:
                cmd = [self.ffmpeg_path, "-i", filepath]
                res = subprocess.run(cmd, capture_output=True, text=True, creationflags=0x08000000)
                out = res.stderr or ""

                # Parse Duration: HH:MM:SS.ms
                dur_match = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", out)
                if dur_match:
                    h, m, s = dur_match.groups()
                    result["duration"] = int(h) * 3600 + int(m) * 60 + float(s)

                # Parse Video resolution: e.g. 1280x720
                vid_match = re.search(r"Video:.*?,.*?(\d{2,5})x(\d{2,5})", out)
                if vid_match:
                    result["width"] = int(vid_match.group(1))
                    result["height"] = int(vid_match.group(2))

                # Check for audio stream
                if re.search(r"Stream.*Audio:", out):
                    result["has_audio"] = True
            except Exception:
                pass

        # 3. Last-resort fallback based on file size if both tools fail
        if result["duration"] <= 0:
            size_mb = os.path.getsize(filepath) / (1024 * 1024)
            result["duration"] = max(60.0, min(600.0, size_mb * 15.0))

        return result

    def probe_duration(self, filepath):
        """Extract exact duration in seconds."""
        meta = self.probe_video_metadata(filepath)
        return meta["duration"]

    def extract_frame_ppm(self, filepath, timestamp, target_w, target_h):
        """
        Fast single-frame extraction directly into memory as PPM bytes (P6 format).
        Zero disk I/O, instantaneous rendering in Tkinter PhotoImage.
        """
        if not os.path.exists(filepath) or not self._has_binary(self.ffmpeg_path):
            return None

        # Ensure even dimensions for FFmpeg
        target_w = target_w - (target_w % 2)
        target_h = target_h - (target_h % 2)
        if target_w <= 0 or target_h <= 0:
            return None

        time_str = f"{timestamp:.3f}"
        try:
            cmd = [
                self.ffmpeg_path,
                "-ss", time_str,
                "-i", filepath,
                "-vframes", "1",
                "-f", "rawvideo",
                "-pix_fmt", "rgb24",
                "-vf", f"scale={target_w}:{target_h}",
                "-an", "-sn",
                "-y",
                "-"
            ]
            res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, creationflags=0x08000000)
            expected_size = target_w * target_h * 3
            if len(res.stdout) >= expected_size:
                raw_bytes = res.stdout[:expected_size]
                header = f"P6\n{target_w} {target_h}\n255\n".encode("ascii")
                return header + raw_bytes
        except Exception:
            pass
        return None

    def start_video_stream(self, filepath, start_time, target_w, target_h, fps=25):
        """
        Start continuous FFmpeg streaming process piping raw RGB24 frames to stdout.
        Yields ultra-smooth 25 FPS video playback with zero process startup overhead.
        """
        if not os.path.exists(filepath) or not self._has_binary(self.ffmpeg_path):
            return None

        target_w = target_w - (target_w % 2)
        target_h = target_h - (target_h % 2)
        if target_w <= 0 or target_h <= 0:
            return None

        time_str = f"{start_time:.3f}"
        cmd = [
            self.ffmpeg_path,
            "-ss", time_str,
            "-i", filepath,
            "-f", "rawvideo",
            "-pix_fmt", "rgb24",
            "-vf", f"scale={target_w}:{target_h}",
            "-r", str(fps),
            "-an", "-sn",
            "-"
        ]
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                bufsize=target_w * target_h * 3 * 2,
                creationflags=0x08000000
            )
            return proc, target_w, target_h
        except Exception:
            return None

    def create_video_stream(self, filepath, start_time, target_w, target_h, fps=25):
        """
        Backward compatible alias returning just the streaming subprocess.
        """
        res = self.start_video_stream(filepath, start_time, target_w, target_h, fps)
        if res:
            return res[0]
        return None

    def extract_audio(self, filepath, output_wav=None, enhance_speech=False, cancel_check=None):
        """Extract audio track as standard 16kHz mono WAV for dubbing or transcription."""
        if not os.path.exists(filepath) or not self._has_binary(self.ffmpeg_path):
            return None

        if cancel_check and cancel_check():
            raise InterruptedError("Audio extraction cancelled before execution.")

        if output_wav is None:
            output_wav = os.path.join(self.temp_dir, "extracted_audio.wav")

        try:
            cmd = [
                self.ffmpeg_path,
                "-i", filepath,
                "-vn",
                "-acodec", "pcm_s16le",
                "-ar", "16000",
                "-ac", "1",
            ]
            if enhance_speech:
                cmd.extend(["-af", "highpass=f=100,lowpass=f=3800,afftdn=nf=-20,dynaudnorm=f=150:g=15"])
            cmd.extend(["-y", output_wav])

            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=0x08000000
            )
            while proc.poll() is None:
                if cancel_check and cancel_check():
                    try:
                        proc.kill()
                    except Exception:
                        pass
                    raise InterruptedError("Audio extraction cancelled by user.")
                time.sleep(0.04)

            if os.path.exists(output_wav) and os.path.getsize(output_wav) > 0:
                return output_wav
        except InterruptedError:
            raise
        except Exception:
            pass
        return None
