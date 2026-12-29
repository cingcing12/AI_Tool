"""
Video Translate & Subtitle Studio
Apple iOS 26 / Liquid Glass Desktop Application powered by PyWebView (Edge WebView2).
"""

from __future__ import annotations

import os
import sys
import json
import time
import shutil
import mimetypes
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Optional

import webview

# Ensure src is in Python path
APP_DIR = os.path.dirname(os.path.abspath(__file__))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from src.core import VideoEngine, ScriptExtractor, DubbingEngine, VoxCPMEngine, AntigravityClient
from src.core.dubbing_engine import parse_srt_file


class _LocalMediaServer:
    """Lightweight Range-capable HTTP server for smooth 60 FPS <video> streaming & seeking."""

    def __init__(self):
        self._lock = threading.Lock()
        self._files: dict[str, str] = {}
        self._counter = 0
        server_ref = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def do_GET(self):
                parsed = urllib.parse.urlparse(self.path)
                qs = urllib.parse.parse_qs(parsed.query)
                fid = qs.get("id", [""])[0]
                with server_ref._lock:
                    fpath = server_ref._files.get(fid)

                if not fpath or not os.path.isfile(fpath):
                    self.send_error(404, "File not found")
                    return

                file_size = os.path.getsize(fpath)
                ctype, _ = mimetypes.guess_type(fpath)
                if not ctype:
                    ctype = "video/mp4"

                range_hdr = self.headers.get("Range")
                start = 0
                end = file_size - 1
                status = 200

                if range_hdr and range_hdr.startswith("bytes="):
                    try:
                        spec = range_hdr.replace("bytes=", "", 1).split(",")[0].strip()
                        parts = spec.split("-")
                        if parts[0]:
                            start = int(parts[0])
                        if len(parts) > 1 and parts[1]:
                            end = int(parts[1])
                        end = min(end, file_size - 1)
                        if start <= end < file_size:
                            status = 206
                    except Exception:
                        start, end, status = 0, file_size - 1, 200

                length = max(0, end - start + 1)
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(length))
                if status == 206:
                    self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()

                try:
                    with open(fpath, "rb") as f:
                        f.seek(start)
                        remaining = length
                        while remaining > 0:
                            chunk = f.read(min(65536, remaining))
                            if not chunk:
                                break
                            self.wfile.write(chunk)
                            remaining -= len(chunk)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    pass

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._port = self._httpd.server_address[1]

        def _serve():
            try:
                self._httpd.serve_forever()
            except OSError:
                pass

        self._thread = threading.Thread(target=_serve, daemon=True)
        self._thread.start()

    def register(self, filepath: str) -> str:
        with self._lock:
            self._counter += 1
            fid = f"v{self._counter}_{int(time.time() * 1000)}"
            self._files[fid] = filepath
        return f"http://127.0.0.1:{self._port}/media?id={fid}"

    def stop(self):
        try:
            self._httpd._BaseServer__shutdown_request = True
        except Exception:
            pass
        try:
            self._httpd.server_close()
        except Exception:
            pass


class LiquidGlassApp:
    """Main Application Controller & JS-Python Bridge for Video Translate & Subtitle Studio."""

    def __init__(self):
        self._load_env_keys()
        self.engine = VideoEngine(base_dir=APP_DIR)
        self.antigravity_client = AntigravityClient(auth_path=os.path.join(APP_DIR, ".antigravity_auth.json"))
        self.script_extractor = ScriptExtractor(
            model_size="base",
            antigravity_client=self.antigravity_client,
        )
        self.voxcpm_engine = VoxCPMEngine(
            ffmpeg_path=self.engine.ffmpeg_path,
            temp_dir=self.engine.temp_dir,
            colab_config_path=os.path.join(APP_DIR, ".colab_config.json"),
        )
        self.dubbing_engine = DubbingEngine(
            ffmpeg_path=self.engine.ffmpeg_path,
            temp_dir=self.engine.temp_dir,
            voxcpm_engine=self.voxcpm_engine,
            antigravity_client=self.antigravity_client,
        )
        self._media_server = _LocalMediaServer()
        self._window: Optional[webview.Window] = None

        default_downloads = os.path.join(os.path.expanduser("~"), "Downloads")
        self.output_folder = default_downloads if os.path.exists(default_downloads) else os.path.expanduser("~")

        self._voice_prefs_path = os.path.join(APP_DIR, ".voice_prefs.json")
        self.current_video_path: str = ""
        self.original_video_path: Optional[str] = None
        self.voice_type: str = "Normal"
        self.custom_reference_audio: Optional[str] = None
        self._load_voice_prefs()
        self.is_processing: bool = False
        self._cancel_event = threading.Event()
        self._is_maximized: bool = False

        self.last_dubbed_video: Optional[str] = None
        self.last_dubbed_srt: Optional[str] = None
        self.last_dubbed_audio: Optional[str] = None

    def _load_voice_prefs(self):
        try:
            if os.path.exists(self._voice_prefs_path):
                with open(self._voice_prefs_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                vt = str(data.get("voice_type", "Normal"))
                self.voice_type = "Clone" if vt.lower() == "clone" else "Normal"
                ref = data.get("custom_reference_audio")
                self.custom_reference_audio = ref if (ref and os.path.exists(ref)) else None
        except Exception:
            pass

    def _save_voice_prefs(self):
        try:
            with open(self._voice_prefs_path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "voice_type": self.voice_type,
                        "custom_reference_audio": self.custom_reference_audio,
                    },
                    f,
                    indent=2,
                )
        except Exception:
            pass

    def _load_env_keys(self):
        """Load API keys from .env file in project root into os.environ."""
        env_path = os.path.join(APP_DIR, ".env")
        if not os.path.exists(env_path):
            return
        try:
            with open(env_path, "r", encoding="utf-8") as f:
                for line in f:
                    s = line.strip()
                    if not s or s.startswith("#") or "=" not in s:
                        continue
                    k, v = s.split("=", 1)
                    k = k.strip()
                    v = v.strip().strip('"').strip("'")
                    if k and v:
                        os.environ[k] = v
        except Exception:
            pass

    def _js(self, script: str):
        """Safely execute JavaScript on the Liquid Glass WebView."""
        if not self._window:
            return
        try:
            self._window.evaluate_js(script)
        except Exception:
            pass

    def _log(self, tag: str, msg: str):
        try:
            ts = time.strftime("%H:%M:%S")
            print(f"[{ts}] [{tag}] {msg}", flush=True)
        except Exception:
            pass

    def _set_status(self, msg: str):
        if msg:
            self._log("STATUS", msg)
        self._js(f"setStatus({json.dumps(msg)})")

    def _set_progress(self, msg: str, pct: int):
        if msg:
            self._log("PROGRESS", f"{int(pct)}% | {msg}")
            self._js(f"setStatus({json.dumps(msg)})")
        self._js(f"setProgress({int(pct)})")

    def _toast(self, msg: str):
        self._js(f"showToast({json.dumps(msg)})")

    def _load_srt_into_player(self, srt_path: str):
        try:
            segs = parse_srt_file(srt_path)
            payload = [{"start": float(s.start), "end": float(s.end), "text": s.text} for s in segs]
            self._js(f"setSubtitles({json.dumps(payload, ensure_ascii=False)})")
        except Exception:
            self._js("clearSubtitles()")

    # ==========================================
    # Window Controls & Rounded Corners
    # ==========================================
    def apply_rounded_corners(self):
        """Apply native anti-aliased Windows 11 rounded corners via DWM (avoids SetWindowRgn black corners)."""
        try:
            import ctypes
            if not self._window:
                return
            hwnd = ctypes.windll.user32.FindWindowW(None, self._window.title)
            if not hwnd:
                return
            # DWMWA_WINDOW_CORNER_PREFERENCE = 33; DWMWCP_DONOTROUND = 1, DWMWCP_ROUND = 2
            DWMWA_WINDOW_CORNER_PREFERENCE = 33
            pref = ctypes.c_int(1 if self._is_maximized else 2)
            ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, DWMWA_WINDOW_CORNER_PREFERENCE, ctypes.byref(pref), ctypes.sizeof(pref))
            ico_path = os.path.join(APP_DIR, "assets", "app_logo.ico")
            if os.path.exists(ico_path):
                hicon = ctypes.windll.user32.LoadImageW(None, ico_path, 1, 0, 0, 0x00000010 | 0x00000040)
                if hicon:
                    ctypes.windll.user32.SendMessageW(hwnd, 0x0080, 0, hicon)
                    ctypes.windll.user32.SendMessageW(hwnd, 0x0080, 1, hicon)
        except Exception:
            pass

    def minimize_window(self):
        if self._window:
            self._window.minimize()

    def toggle_maximize(self):
        if not self._window:
            return False
        if self._is_maximized:
            self._window.restore()
            self._is_maximized = False
        else:
            self._window.maximize()
            self._is_maximized = True
        threading.Timer(0.08, self.apply_rounded_corners).start()
        return self._is_maximized

    def _on_closed(self):
        if self.is_processing:
            self._cancel_event.set()
        self._media_server.stop()

    def close_window(self):
        if self.is_processing:
            self._cancel_event.set()
        if self._window:
            try:
                self._window.destroy()
            except Exception:
                pass
        self._media_server.stop()

    # ==========================================
    # Initial State & API Keys
    # ==========================================
    def get_initial_state(self):
        def _prewarm():
            try:
                self.script_extractor.warmup()
            except Exception:
                pass
        threading.Thread(target=_prewarm, daemon=True).start()
        has_ready = self.antigravity_client.is_connected()
        return {
            "has_keys": has_ready,
            "voice_type": self.voice_type,
            "antigravity": self.antigravity_client.get_status(),
        }

    def get_api_keys(self):
        return {
            "antigravity": self.antigravity_client.get_status(),
            "colab_url": self.voxcpm_engine.get_colab_url(),
        }

    def save_colab_url(self, url: str):
        cleaned = self.voxcpm_engine.set_colab_url(url)
        if not cleaned:
            self._set_status("Colab T4 GPU disconnected")
            return {"ok": False, "url": "", "cleared": True}
        res = self.voxcpm_engine.test_colab_connection(cleaned)
        if res.get("ok"):
            self._set_status(f"Colab GPU Ready: {res.get('gpu', 'T4')}")
        else:
            self._set_status(f"Colab URL saved (offline: {res.get('error', '')})")
        return res

    def connect_antigravity(self):
        def _worker():
            try:
                self._set_status("Waiting for Gmail sign-in in browser...")
                status = self.antigravity_client.login_interactive()
                connected = status.get("connected", False)
                self._js(f"setApiKeyBadge({json.dumps(connected)})")
                self._js(f"updateAntigravityUI({json.dumps(status)})")
                email = status.get("email") or "Gmail Account"
                self._set_status(f"Gmail connected ({email})")
                self._toast(f"Gmail Connected: {email}")
            except Exception as exc:
                self._set_status(f"Gmail sign-in error: {exc}")
                self._toast(f"Sign-in failed: {exc}")
        threading.Thread(target=_worker, daemon=True).start()
        return {"started": True}

    def toggle_gmail_account(self, email: str, enabled: bool):
        status = self.antigravity_client.toggle_account(email, enabled)
        self._js(f"setApiKeyBadge({json.dumps(status.get('connected', False))})")
        self._js(f"updateAntigravityUI({json.dumps(status)})")
        return status

    def remove_gmail_account(self, email: str):
        status = self.antigravity_client.remove_account(email)
        self._js(f"setApiKeyBadge({json.dumps(status.get('connected', False))})")
        self._js(f"updateAntigravityUI({json.dumps(status)})")
        return status

    def refresh_gmail_quota(self, email: Optional[str] = None, force: bool = True):
        def _worker():
            status = self.antigravity_client.refresh_quota(email=email, force=bool(force))
            self._js(f"setApiKeyBadge({json.dumps(status.get('connected', False))})")
            self._js(f"updateAntigravityUI({json.dumps(status)})")
        threading.Thread(target=_worker, daemon=True).start()
        return {"started": True}

    def disconnect_antigravity(self):
        self.antigravity_client.disconnect()
        status = self.antigravity_client.get_status()
        self._js("setApiKeyBadge(false)")
        self._js(f"updateAntigravityUI({json.dumps(status)})")
        self._set_status("All Gmail accounts disconnected")
        return status

    # ==========================================
    # Video, Output Folder, Voice & Cache Actions
    # ==========================================
    def _open_file_dialog(self, title: str, file_types: tuple[str, ...]):
        dlg_type = getattr(webview, "FileDialog", None)
        mode = dlg_type.OPEN if dlg_type else webview.OPEN_DIALOG
        res = self._window.create_file_dialog(mode, allow_multiple=False, file_types=file_types)
        if res and len(res) > 0:
            return res[0]
        return None

    def load_video(self):
        selected = self._open_file_dialog(
            "Select Video to Load",
            ("Video Files (*.mp4;*.mkv;*.avi;*.mov;*.wmv;*.flv;*.webm)", "All files (*.*)"),
        )
        if not selected or not os.path.exists(selected):
            return

        self.current_video_path = selected
        self.original_video_path = selected
        self.last_dubbed_video = None
        self.last_dubbed_srt = None
        self.last_dubbed_audio = None

        url = self._media_server.register(selected)
        self._js(f"setVideoSource({json.dumps(url)})")

        base_name = os.path.splitext(os.path.basename(selected))[0]
        video_dir = os.path.dirname(os.path.abspath(selected))
        preview_dir = os.path.join(self.engine.temp_dir, "dubbing_preview")
        srt_candidates = [
            os.path.join(preview_dir, f"{base_name}_khmer.srt"),
            os.path.join(self.output_folder, f"{base_name}_khmer.srt"),
            os.path.join(video_dir, f"{base_name}_khmer.srt"),
            os.path.join(video_dir, f"{base_name}.srt"),
            os.path.join(self.output_folder, f"{base_name}_subtitles.srt"),
        ]
        loaded_srt = next((p for p in srt_candidates if os.path.exists(p) and os.path.getsize(p) > 10), None)
        if loaded_srt:
            self._load_srt_into_player(loaded_srt)
            self._set_status("Ready (Cached CC Subtitles Loaded)")
        else:
            self._js("clearSubtitles()")
            self._set_status("Ready")

    def _auto_live_cc_worker(self, filepath: str):
        """Automatic live subtitle & Khmer CC generator on Load Video (reuses cache if available)."""
        try:
            base_name = os.path.splitext(os.path.basename(filepath))[0]
            preview_dir = os.path.join(self.engine.temp_dir, "dubbing_preview")
            os.makedirs(preview_dir, exist_ok=True)
            src_srt = os.path.join(preview_dir, f"{base_name}_subtitles.srt")
            khmer_srt = os.path.join(preview_dir, f"{base_name}_khmer.srt")

            def _stale() -> bool:
                return self.current_video_path != filepath or self.is_processing

            if _stale():
                return

            if os.path.exists(khmer_srt) and os.path.getsize(khmer_srt) > 10:
                self._load_srt_into_player(khmer_srt)
                self._set_progress("Live Khmer CC Ready (Cached)", 100)
                return

            if not (os.path.exists(src_srt) and os.path.getsize(src_srt) > 10):
                self._set_progress("Live CC: Transcribing speech...", 8)
                self.script_extractor.extract_script_to_srt(
                    video_path=filepath,
                    output_srt_path=src_srt,
                    on_progress=lambda m, p: not _stale() and self._set_progress(f"Live CC: {m}", max(8, min(50, int(p * 0.5)))),
                    cancel_check=_stale,
                )
            else:
                self._set_progress("Live CC: Reusing cached transcript...", 50)
            if _stale():
                return

            self._load_srt_into_player(src_srt)

            if self.antigravity_client.is_connected():
                trans_lbl = "Live CC: Translating to Khmer..."
                self._set_progress(trans_lbl, 55)
                self.dubbing_engine.translate_script(
                    source_srt_path=src_srt,
                    output_khmer_srt=khmer_srt,
                    output_khmer_txt=None,
                    on_progress=lambda m, p: not _stale() and self._set_progress(trans_lbl, max(55, min(96, 52 + int(p * 0.44)))),
                    cancel_check=_stale,
                )
                if _stale():
                    return
                if os.path.exists(khmer_srt) and os.path.getsize(khmer_srt) > 0:
                    self._load_srt_into_player(khmer_srt)
                    self._set_progress("Live Khmer CC Ready (Click CC on video to toggle)", 100)
                    return

            self._set_progress("Live CC Ready (Click CC on video to toggle)", 100)
        except InterruptedError:
            pass
        except Exception as exc:
            print(f"[Auto Live CC Error]: {exc}")

    def browse_output_folder(self):
        dlg_type = getattr(webview, "FileDialog", None)
        mode = dlg_type.FOLDER if dlg_type else webview.FOLDER_DIALOG
        res = self._window.create_file_dialog(mode, directory=self.output_folder)
        if res and len(res) > 0:
            selected_dir = res[0]
            self.output_folder = selected_dir
            folder_name = os.path.basename(os.path.abspath(selected_dir)) or selected_dir
            if len(folder_name) > 14:
                folder_name = folder_name[:11] + "..."
            self._js(f"setBrowseText({json.dumps(f'Save To: {folder_name}')})")
            self._set_status(f"Save location: {selected_dir}")

    def toggle_voice(self):
        if self.voice_type == "Normal":
            self.voice_type = "Clone"
            self._js("setVoiceUI('Clone')")
            self._js("openCloneModal()")
        else:
            self.voice_type = "Normal"
            self._js("setVoiceUI('Normal')")
            self._set_status("Voice: Normal")
            self._save_voice_prefs()

    def handle_clone_choice(self, choice):
        if choice is True:
            self.custom_reference_audio = None
            self._set_status("Voice Clone: Video Audio")
            self._save_voice_prefs()
        elif choice is False:
            selected = self._open_file_dialog(
                "Select Reference Voice File",
                ("Media Files (*.ogg;*.opus;*.mp3;*.wav;*.m4a;*.aac;*.flac;*.mp4;*.mov;*.mkv;*.webm;*.avi)", "All files (*.*)"),
            )
            if selected and os.path.exists(selected):
                self.custom_reference_audio = selected
                self._set_status(f"Voice Clone: {os.path.basename(selected)}")
                self._save_voice_prefs()
            else:
                self.voice_type = "Normal"
                self._js("setVoiceUI('Normal')")
                self._set_status("Voice: Normal")
                self._save_voice_prefs()
        else:
            self.voice_type = "Normal"
            self._js("setVoiceUI('Normal')")
            self._set_status("Voice: Normal")
            self._save_voice_prefs()

    def clear_video_cache(self):
        if self.is_processing:
            return
        self._js("stopVideoPlayback()")

        temp_dir = self.engine.temp_dir
        removed_count = 0
        freed_bytes = 0

        preview_dir = os.path.join(temp_dir, "dubbing_preview")
        if os.path.exists(preview_dir):
            for name in os.listdir(preview_dir):
                fpath = os.path.join(preview_dir, name)
                try:
                    if os.path.isfile(fpath):
                        sz = os.path.getsize(fpath)
                        os.remove(fpath)
                        removed_count += 1
                        freed_bytes += sz
                except Exception:
                    pass

        if os.path.exists(temp_dir):
            for name in os.listdir(temp_dir):
                full_p = os.path.join(temp_dir, name)
                if name.startswith("tts_session_") and os.path.isdir(full_p):
                    try:
                        for sub in os.listdir(full_p):
                            sp = os.path.join(full_p, sub)
                            if os.path.isfile(sp):
                                freed_bytes += os.path.getsize(sp)
                        shutil.rmtree(full_p, ignore_errors=True)
                        removed_count += 1
                    except Exception:
                        pass
                elif name.startswith(("transcribe_", "embedded_sub_", "probe_", "base_tts_")) and os.path.isfile(full_p):
                    try:
                        freed_bytes += os.path.getsize(full_p)
                        os.remove(full_p)
                        removed_count += 1
                    except Exception:
                        pass

        self.last_dubbed_video = None
        self.last_dubbed_srt = None
        self.last_dubbed_audio = None

        if self.original_video_path and os.path.exists(self.original_video_path):
            url = self._media_server.register(self.original_video_path)
            self._js(f"setVideoSource({json.dumps(url)})")

        freed_mb = freed_bytes / (1024 * 1024)
        self._set_status(f"Cache cleared ({removed_count} items, {freed_mb:.1f} MB freed)")
        self._toast(f"Cache Cleared: {removed_count} items ({freed_mb:.1f} MB freed)")

    # ==========================================
    # Dubbing Pipeline (Start / Stop Toggle)
    # ==========================================
    def toggle_start_stop(self):
        if self.is_processing:
            self.cancel_processing()
        else:
            self.start_dubbing()

    def cancel_processing(self):
        if self.is_processing:
            self._cancel_event.set()
            self._set_status("Cancelling... stopping current step...")

    def start_dubbing(self):
        filepath = self.original_video_path or self.current_video_path
        if not filepath:
            self._toast("Please click 'Load Video' first!")
            return
        if self.is_processing:
            return

        self._js("stopVideoPlayback()")
        self.is_processing = True
        self._cancel_event.clear()
        self._js("setProcessingState(true)")
        self._set_progress("Starting dubbing...", 0)

        base_name = os.path.splitext(os.path.basename(filepath))[0]
        voice_tag = "cloned" if "clone" in self.voice_type.lower() else self.voice_type.lower()
        preview_dir = os.path.join(self.engine.temp_dir, "dubbing_preview")
        os.makedirs(preview_dir, exist_ok=True)

        preview_video_path = os.path.join(preview_dir, f"{base_name}_preview_{voice_tag}.mp4")
        preview_srt_path = os.path.join(preview_dir, f"{base_name}_khmer.srt")
        preview_audio_path = os.path.join(preview_dir, f"{base_name}_khmer_{voice_tag}.m4a")
        source_srt_path = os.path.join(preview_dir, f"{base_name}_subtitles.srt")

        threading.Thread(
            target=self._dubbing_worker,
            args=(filepath, self.voice_type, preview_dir, preview_video_path, preview_srt_path, preview_audio_path, source_srt_path),
            daemon=True,
        ).start()

    def _dubbing_worker(
        self,
        filepath: str,
        voice: str,
        preview_dir: str,
        preview_video_path: str,
        preview_srt_path: str,
        preview_audio_path: str,
        source_srt_path: str,
    ):
        base_name = os.path.splitext(os.path.basename(filepath))[0]
        voice_tag = "cloned" if "clone" in voice.lower() else voice.lower()

        def cancel_check():
            return self._cancel_event.is_set()

        def on_progress(msg, pct):
            if cancel_check():
                raise InterruptedError("Dubbing cancelled by user.")
            self._set_progress(msg, int(pct))

        try:
            if cancel_check():
                raise InterruptedError("Dubbing cancelled by user.")

            meta = self.engine.probe_video_metadata(filepath)
            video_duration = meta.get("duration", 0.0)

            needs_extraction = True
            if os.path.exists(source_srt_path):
                try:
                    parsed_test = parse_srt_file(source_srt_path)
                    if parsed_test and any(
                        p.text and len(p.text.strip()) > 1 and not (p.text.strip().startswith("[") and p.text.strip().endswith("]"))
                        for p in parsed_test
                    ):
                        is_truncated = video_duration > 15.0 and max(s.end for s in parsed_test) < (video_duration * 0.65)
                        if not is_truncated:
                            needs_extraction = False
                except Exception:
                    needs_extraction = True

            if needs_extraction:
                if os.path.exists(preview_srt_path):
                    try:
                        os.remove(preview_srt_path)
                    except Exception:
                        pass
                self._set_progress("Step 1/4: Extracting spoken script...", 10)
                self.script_extractor.extract_script_to_srt(
                    video_path=filepath,
                    output_srt_path=source_srt_path,
                    on_progress=lambda m, p: on_progress(f"Step 1/4: {m}", min(25, int(p * 0.25))),
                    cancel_check=cancel_check,
                )

            if cancel_check():
                raise InterruptedError("Dubbing cancelled by user.")

            # Step 2: Reuse cached Khmer SRT if already translated (e.g. by Live CC), otherwise translate
            khmer_segments = []
            full_khmer_script = ""
            if not needs_extraction and os.path.exists(preview_srt_path) and os.path.getsize(preview_srt_path) > 10:
                try:
                    cached_km = parse_srt_file(preview_srt_path)
                    if cached_km and any(seg.text and seg.text.strip() for seg in cached_km):
                        khmer_segments = cached_km
                        full_khmer_script = "\n".join(seg.text.strip() for seg in cached_km if seg.text.strip())
                        self._set_progress("Step 2/4: Reusing cached Khmer subtitles...", 42)
                except Exception:
                    khmer_segments = []
                    full_khmer_script = ""

            if not khmer_segments:
                self._set_progress("Step 2/4: Translating subtitles to Khmer...", 30)
                khmer_segments, full_khmer_script = self.dubbing_engine.translate_script(
                    source_srt_path=source_srt_path,
                    output_khmer_srt=preview_srt_path,
                    output_khmer_txt=None,
                    on_progress=on_progress,
                    cancel_check=cancel_check,
                )

            if cancel_check():
                raise InterruptedError("Dubbing cancelled by user.")

            if not full_khmer_script or not full_khmer_script.strip():
                raise RuntimeError("No dialogue or speech could be recognized from the video.")

            ref_sample_path = None
            is_clone = "clone" in voice.lower()
            if is_clone:
                if self.custom_reference_audio and os.path.exists(self.custom_reference_audio):
                    ref_sample_path = os.path.join(preview_dir, f"{base_name}_custom_speaker_sample.wav")
                    if not (os.path.exists(ref_sample_path) and os.path.getsize(ref_sample_path) > 1000):
                        self.voxcpm_engine.extract_reference_clip(
                            video_or_audio_path=self.custom_reference_audio,
                            output_wav_path=ref_sample_path,
                            start_sec=0.0,
                            duration_sec=6.0,
                            cancel_check=cancel_check,
                        )
                else:
                    ref_sample_path = os.path.join(preview_dir, f"{base_name}_speaker_sample.wav")
                    if not (os.path.exists(ref_sample_path) and os.path.getsize(ref_sample_path) > 1000):
                        self._set_progress("Step 2.5/4: Extracting speaker sample for VoxCPM 2...", 45)
                        start_s = khmer_segments[0].start if khmer_segments else 1.0
                        self.voxcpm_engine.extract_reference_clip(
                            video_or_audio_path=filepath,
                            output_wav_path=ref_sample_path,
                            start_sec=start_s,
                            duration_sec=6.0,
                            cancel_check=cancel_check,
                        )
                if self.voxcpm_engine._model is None and self.voxcpm_engine.is_available:
                    self._set_progress("Step 2.8/4: Initializing VoxCPM 2 AI...", 48)
                    self.voxcpm_engine.load_model()

            if cancel_check():
                raise InterruptedError("Dubbing cancelled by user.")

            v_desc = "VoxCPM 2 Cloned" if is_clone else voice
            self._set_progress(f"Step 3/4: Generating Khmer {v_desc} voice...", 50)
            generated_audio = self.dubbing_engine.generate_timed_voice(
                khmer_segments=khmer_segments,
                voice_type=voice,
                total_video_duration=video_duration,
                output_audio_path=preview_audio_path,
                reference_audio_path=ref_sample_path,
                on_progress=on_progress,
                cancel_check=cancel_check,
            )

            if cancel_check():
                raise InterruptedError("Dubbing cancelled by user.")

            self._set_progress("Step 4/4: Merging Khmer voice into video...", 85)
            self.dubbing_engine.merge_video(
                video_path=filepath,
                audio_path=generated_audio,
                output_video_path=preview_video_path,
                remove_original_sound=True,
                background_volume=0.0,
                on_progress=on_progress,
                cancel_check=cancel_check,
            )

            if cancel_check():
                raise InterruptedError("Dubbing cancelled by user.")

            os.makedirs(self.output_folder, exist_ok=True)
            final_video_path = os.path.join(self.output_folder, f"{base_name}_dubbed_{voice_tag}.mp4")

            shutil.copy2(preview_video_path, final_video_path)

            self.last_dubbed_video = final_video_path
            self.last_dubbed_srt = preview_srt_path if os.path.exists(preview_srt_path) else None
            self.last_dubbed_audio = None

            self._set_progress("Dubbing Complete", 100)
            url = self._media_server.register(final_video_path)
            self._js(f"setVideoSource({json.dumps(url)})")
            if os.path.exists(preview_srt_path):
                self._load_srt_into_player(preview_srt_path)
            self._set_status(f"Saved to: {os.path.basename(final_video_path)}")
            self._toast(f"Dubbing Complete! Saved: {os.path.basename(final_video_path)}")

        except InterruptedError:
            self._set_progress("Dubbing was cancelled.", 0)
            self._toast("Dubbing cancelled")
            for f in (preview_video_path, preview_audio_path):
                if os.path.exists(f):
                    try:
                        os.remove(f)
                    except Exception:
                        pass
        except Exception as e:
            self._set_progress(f"Error: {e}", 0)
            self._toast(f"Error: {e}")
        finally:
            self.is_processing = False
            self._js("setProcessingState(false)")


# Backward compatibility alias
VideoTranslateApp = LiquidGlassApp
VideoDubbingApp = LiquidGlassApp


def main():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    print("[APP] Starting Video Translate & Subtitle Studio...", flush=True)
    app = LiquidGlassApp()
    ag = app.antigravity_client.get_status()
    accts = ag.get("accounts", [])
    active_cnt = sum(1 for a in accts if a.get("enabled"))
    app._log("AUTH", f"Gmail accounts: {active_cnt}/{len(accts)} active")
    app._log("VOICE", f"Mode: {app.voice_type}" + (f" (ref: {os.path.basename(app.custom_reference_audio)})" if app.custom_reference_audio else ""))
    app._log("COLAB", app.voxcpm_engine.get_colab_url() or "No Colab URL (will auto-use HF Cloud / local)")
    app._log("SAVE", f"Export folder: {app.output_folder}")
    html_path = os.path.join(APP_DIR, "src", "ui", "liquid_glass.html")
    win = webview.create_window(
        title="Video Translate & Subtitle Studio",
        url=html_path,
        js_api=app,
        width=980,
        height=620,
        min_size=(760, 480),
        frameless=True,
        easy_drag=False,
        hidden=True,
        background_color="#e8f3ff",
    )
    app._window = win

    def _on_loaded():
        app.apply_rounded_corners()
        win.show()
        app._log("UI", "Window ready")

    win.events.loaded += _on_loaded
    win.events.resized += lambda w, h: app.apply_rounded_corners()
    win.events.closed += app._on_closed
    icon_path = os.path.join(APP_DIR, "assets", "app_logo.ico")
    webview.start(debug=False, icon=icon_path if os.path.exists(icon_path) else None)
    app._on_closed()
    os._exit(0)


if __name__ == "__main__":
    main()


