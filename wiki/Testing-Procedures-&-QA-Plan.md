# 🧪 Testing Procedures & Quality Assurance Plan

This document defines the **4 standard software testing procedures** applied to the **Video Translate & Subtitle Studio (`AI_Tool`)** project:

1. **Unit Testing**
2. **Integration Testing (Module Testing)**
3. **System Testing**
4. **Acceptance Testing (End-User Testing / UAT)**

---

## 📊 Testing Pyramid Overview

| Level | Testing Type | Scope | Who Performs It | Primary Target in `AI_Tool` |
| :---: | :--- | :--- | :--- | :--- |
| **1** | **Unit Testing** | Individual functions & methods in isolation | Developers | Helpers, parsers, audio/pitch math, UI widgets |
| **2** | **Integration (Module) Testing** | Interaction between 2+ modules | Developers | `ScriptExtractor` → `DubbingEngine` → `VoxCPMEngine` |
| **3** | **System Testing** | Complete end-to-end application | Developers / QA | `main.py` full 4-step dubbing pipeline & cancellation |
| **4** | **Acceptance (End-User) Testing** | Real-world usability & user requirements | End Users / Evaluators | Video preview, voice sample check, manual **Save Video** |

---

## 1. Unit Testing

**Objective:** Verify that individual functions, classes, and utility methods behave correctly in isolation without depending on the full GUI or external pipelines.

### Test Targets & Cases

| ID | Module / File | Target Function / Class | Test Scenario & Expected Result |
| :---: | :--- | :--- | :--- |
| **UT-01** | `src/core/dubbing_engine.py` | `srt_timestamp_to_seconds()` / `seconds_to_srt_timestamp()` | Converts `"00:01:23,456"` ↔ `83.456` accurately; handles `.` and `,` separators and clamps negative values to `0`. |
| **UT-02** | `src/core/dubbing_engine.py` | `parse_srt_file()` | Parses valid `.srt` blocks into `TimedSubtitle(index, start, end, text)`; returns `[]` if file does not exist. |
| **UT-03** | `src/core/dubbing_engine.py` | `trim_audio_silence()` | Trims leading/trailing silence above threshold and resamples output to **44,100 Hz mono 16-bit PCM WAV** via `soxr`. |
| **UT-04** | `src/core/dubbing_engine.py` | `DubbingEngine.probe_duration()` | Returns exact duration in seconds using `wave` / `soundfile.info` (and FFmpeg fallback). |
| **UT-05** | `src/core/script_extractor.py` | `normalize_word()`, `count_words()`, `remove_duplicate_prefix()` | Strips punctuation/case and removes overlapping words between consecutive sliding-window segments. |
| **UT-06** | `src/core/script_extractor.py` | `ScriptExtractor.get_available_engine()` | Detects installed STT engine in priority order: `faster-whisper` → `openai-whisper` → `speech_recognition` → `none`. |
| **UT-07** | `src/core/video_engine.py` | `VideoEngine.format_time_hms()` / `_find_binary()` | Formats seconds into `HH:MM:SS` and locates `ffmpeg`/`ffprobe` in `bin/`, root, system `PATH`, or `imageio_ffmpeg`. |
| **UT-08** | `src/core/voxcpm_engine.py` | `VoxCPMEngine._detect_pitch_fast()` | Returns `(is_man, pitch_hz, pitch_ratio)` from a 16 kHz mono WAV clip without crashing on silence or short clips. |
| **UT-09** | `src/ui/widgets.py` | `RoundedButton`, `RoundedProgressBar` | Updates text, colors, disabled state, and progress percentage (`0–100%`) cleanly. |

---

## 2. Integration Testing (Module Testing)

**Objective:** Verify that connected modules exchange data, file paths, and events accurately across module boundaries.

### Test Targets & Cases

| ID | Connected Modules | Integration Flow | Expected Result |
| :---: | :--- | :--- | :--- |
| **IT-01** | `VideoEngine` + `ScriptExtractor` | `probe_video_metadata()` + `extract_script_to_srt()` | Video audio is extracted cleanly and transcribed into a valid source `.srt` file with millisecond timestamps. |
| **IT-02** | `ScriptExtractor` + `DubbingEngine` | Source `.srt` → `translate_script()` | Parses source `.srt`, batches lines via `translate_segments_batch()`, and outputs Khmer `.srt` + `.txt` with preserved timestamps. |
| **IT-03** | `DubbingEngine` + `VoxCPMEngine` | `generate_timed_voice(voice_type="Clone")` → `extract_reference_clip()` + `analyze_speaker_timbre()` + `synthesize_khmer_cloned()` | Pre-analyzes speaker pitch profile once, synthesizes Khmer speech lines concurrently, and applies pitch modulation. |
| **IT-04** | `DubbingEngine` (Synthesis + Concat) | Concurrent `synthesize_single_line()` → `trim_audio_silence()` → `atempo` → FFmpeg `concat` | All speech parts (`speech_part_*.wav`) and `wave` silence gaps combine into a single track matching `total_video_duration`. |
| **IT-05** | `YouTubePlayerView` + `VideoEngine` + `WindowsAudioPlayer` | `load_video()` → `start_video_stream()` + `audio_daemon.ps1` | Video frames (RGB24 PPM) and Windows Media Foundation audio stay synchronized during play, pause, and seek. |

---

## 3. System Testing

**Objective:** Test the complete, integrated desktop application (`python main.py`) from start to finish against all functional, performance, and reliability requirements.

### Functional & Non-Functional System Tests

| ID | Test Area | Procedure | Expected System Behavior |
| :---: | :--- | :--- | :--- |
| **ST-01** | **Full Dubbing Pipeline (Man / Woman)** | Load a video → Select `Voice: Man` or `Voice: Woman` → Click **Start Dubbing**. | Completes Steps 1/4 to 4/4, reaches `100%`, removes 100% of original audio, and loads preview video. |
| **ST-02** | **Full Dubbing Pipeline (VoxCPM 2 Clone)** | Select `Voice: Clone (VoxCPM 2)` with either Video Audio or custom file (e.g., `.mp3`/`.wav`) → Click **Start Dubbing**. | Extracts reference clip (starting at `0.0s` for short clips), synthesizes concurrently, and finishes without synthesis errors. |
| **ST-03** | **Timeline Synchronization (Zero Drift)** | Compare original video duration with generated `khmer_*.mp3` and `preview_*.mp4`. | Output audio duration matches video duration (`±0.05s`) with no cumulative delay or slow-motion stretch. |
| **ST-04** | **Stop / Cancel Processing** | Click **Start Dubbing**, then click **Stop Processing** mid-run. | `_cancel_event` interrupts active FFmpeg/TTS tasks via `run_command_with_cancel()`, resets UI, and leaves no crash. |
| **ST-05** | **Voice Sample Preview Speed** | Click **Sample** button in `Man`, `Woman`, and `Clone` modes; right-click in `Clone` mode. | Plays pre-warmed/reference audio immediately; right-click opens reference file selector. |
| **ST-06** | **Error Handling & Guards** | Click **Start Dubbing** with no video loaded, or test corrupt output `< 1000` bytes. | Displays clear warning/error dialog (`Dubbing Error`) and re-enables controls safely. |

---

## 4. Acceptance Testing (End-User Testing / UAT)

**Objective:** Validate the application with real users in realistic usage scenarios to confirm usability, output quality, and readiness before final submission or release.

### User Acceptance Checklist

| ID | User Story / Scenario | Acceptance Criteria | Status |
| :---: | :--- | :--- | :---: |
| **UAT-01** | **Easy Launch & Video Loading** | User launches via `run.bat` / `python main.py`, loads 16:9 or 9:16 `.mp4`, and sees clean centered preview without stretching. | ☐ |
| **UAT-02** | **Interactive Playback Review** | User can play/pause, drag the timeline scrubber, double-click left/right for `-10s` / `+10s` skip, and adjust volume/mute. | ☐ |
| **UAT-03** | **Hardware Audio Switching** | Plugging in or unplugging headphones during playback switches output device cleanly without crashing `WindowsAudioPlayer`. | ☐ |
| **UAT-04** | **Khmer Voice Quality & Sync** | User listens to the dubbed preview and confirms natural Khmer pronunciation, clear voice cloning/gender match, and synced dialogue. | ☐ |
| **UAT-05** | **Review Before Save (No Auto-Save)** | Dubbing finishes into `temp/dubbing_preview` only; files are **not** saved to user's output folder until user reviews and clicks **Save Video**. | ☐ |
| **UAT-06** | **Manual Export** | Clicking **Save Video** saves the final `.mp4` along with `_khmer.srt` and audio track to the chosen destination. | ☐ |

---

## 🧾 UAT Sign-Off Record

| Tester Name / Role | Date | Build / Branch | Result | Notes |
| :--- | :--- | :--- | :---: | :--- |
| *Developer / QA* | | `reaksa_newFeature` | ☐ Pass / ☐ Fail | |
| *End User / Reviewer* | | `reaksa_newFeature` | ☐ Pass / ☐ Fail | |
