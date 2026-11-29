# Testing Procedures & QA Plan (ភាសាខ្មែរ)

ឯកសារនេះរៀបចំឡើងសម្រាប់ការធ្វើ Test លើគម្រោង **Video Translate & Subtitle Studio (`AI_Tool`)** ដោយបែងចែកជា **4 ដំណាក់កាល**៖

1. **Unit Testing**
2. **Module / Integration Testing**
3. **System Testing**
4. **End-User Testing (UAT)**

---

## សង្ខេបដំណាក់កាល Test ទាំង 4

| ល.រ | ប្រភេទ Test | គោលដៅ | អ្នកធ្វើ Test | ចំណុចសំខាន់ក្នុង Project |
| :-: | :--- | :--- | :--- | :--- |
| 1 | **Unit Testing** | Test function ឬ method នីមួយៗដាច់ដោយឡែក | Developer | Helper functions, SRT parser, audio trim, pitch check, UI widgets |
| 2 | **Module / Integration Testing** | Test ការភ្ជាប់គ្នារវាង module 2 ឬច្រើន | Developer | `ScriptExtractor` → `DubbingEngine` → `VoxCPMEngine` |
| 3 | **System Testing** | Test កម្មវិធីទាំងមូលពីដើមដល់ចប់ | Developer / QA | Flow ទាំង 4 step ក្នុង `main.py`, Stop Processing, audio sync |
| 4 | **End-User Testing (UAT)** | Test ការប្រើប្រាស់ជាក់ស្តែង | End User / Tester | Load video, ស្ដាប់ Voice Sample, Review មុនពេលចុច Save Video |

---

## 1. Unit Testing

Test function នីមួយៗដាច់ដោយឡែក ដើម្បីប្រាកដថា logic ខាងក្នុងដើរត្រូវ មុននឹងយកទៅភ្ជាប់ជាមួយផ្នែកផ្សេង។

| Code | File | Function / Class | អ្វីដែលត្រូវ Test និងលទ្ធផល |
| :-: | :--- | :--- | :--- |
| UT-01 | `src/core/dubbing_engine.py` | `srt_timestamp_to_seconds()` / `seconds_to_srt_timestamp()` | បំប្លែង `"00:01:23,456"` ↔ `83.456` ត្រូវតាម format និងការពារកុំឱ្យចេញលេខក្រោម `0`។ |
| UT-02 | `src/core/dubbing_engine.py` | `parse_srt_file()` | អាន file `.srt` ចូលជា list `TimedSubtitle(index, start, end, text)` ហើយបើរក file មិនឃើញ return `[]`។ |
| UT-03 | `src/core/dubbing_engine.py` | `trim_audio_silence()` | កាត់ចន្លោះស្ងាត់ក្បាលនិងកន្ទុយសំឡេងចេញ រួច convert ទៅ **44,100 Hz mono 16-bit PCM WAV** តាម `soxr`។ |
| UT-04 | `src/core/dubbing_engine.py` | `DubbingEngine.probe_duration()` | វាស់រយៈពេលសំឡេងជាវិនាទីតាម `wave` / `soundfile.info` (បើអត់ដើរ fallback ទៅ FFmpeg)។ |
| UT-05 | `src/core/script_extractor.py` | `normalize_word()`, `count_words()`, `remove_duplicate_prefix()` | សម្អាតអក្សរ និងកាត់ពាក្យដែលជាន់គ្នារវាង segment មុននិងក្រោយ។ |
| UT-06 | `src/core/script_extractor.py` | `ScriptExtractor.get_available_engine()` | ឆែក engine ដែលមានក្នុងម៉ាស៊ីនតាមលំដាប់៖ `faster-whisper` → `openai-whisper` → `speech_recognition` → `none`។ |
| UT-07 | `src/core/video_engine.py` | `VideoEngine.format_time_hms()` / `_find_binary()` | បង្ហាញម៉ោងជា `HH:MM:SS` និងស្វែងរក `ffmpeg`/`ffprobe` ក្នុង `bin/`, root ឬ `imageio_ffmpeg`។ |
| UT-08 | `src/core/voxcpm_engine.py` | `VoxCPMEngine._detect_pitch_fast()` | គណនា `(is_man, pitch_hz, pitch_ratio)` ពី file WAV 16 kHz mono ដោយមិន error លើ clip ខ្លី។ |
| UT-09 | `src/ui/widgets.py` | `RoundedButton`, `RoundedProgressBar` | ប្ដូរអក្សរ ពណ៌ state (`DISABLED`/`NORMAL`) និង progress `0–100%` បានត្រឹមត្រូវ។ |

---

## 2. Module / Integration Testing

Test ពេលយក module ចាប់ពី 2 ឡើងទៅមកធ្វើការជាមួយគ្នា មើលថាវាបញ្ជូន data និង file path ឱ្យគ្នាត្រូវឬអត់។

| Code | Modules | Flow ដែលត្រូវ Test | លទ្ធផលរំពឹងទុក |
| :-: | :--- | :--- | :--- |
| IT-01 | `VideoEngine` + `ScriptExtractor` | `probe_video_metadata()` + `extract_script_to_srt()` | ទាញសំឡេងពី video រួចបង្កើត file `.srt` ដើមដែលមាន timestamp ច្បាស់លាស់។ |
| IT-02 | `ScriptExtractor` + `DubbingEngine` | Source `.srt` → `translate_script()` | អាន `.srt` ដើម បកប្រែតាម `translate_segments_batch()` ហើយបង្កើត `.srt` និង `.txt` ជាខ្មែរដោយរក្សា timestamp ដដែល។ |
| IT-03 | `DubbingEngine` + `VoxCPMEngine` | `generate_timed_voice(voice_type="Clone")` → `extract_reference_clip()` + `analyze_speaker_timbre()` + `synthesize_khmer_cloned()` | វិភាគ pitch របស់សំឡេងគំរូទុកមុន បង្កើតសំឡេងខ្មែរព្រមៗគ្នា និងសម្រួល pitch ឱ្យស៊ីនឹងសំឡេងដើម។ |
| IT-04 | `DubbingEngine` (TTS + FFmpeg Concat) | `synthesize_single_line()` → `trim_audio_silence()` → `atempo` → FFmpeg `concat` | ផ្គុំ `speech_part_*.wav` និង `silence_*.wav` បញ្ចូលគ្នាបានរយៈពេលស្មើនឹង `total_video_duration`។ |
| IT-05 | `YouTubePlayerView` + `VideoEngine` + `WindowsAudioPlayer` | `load_video()` → `start_video_stream()` + `audio_daemon.ps1` | រូបភាព video និងសំឡេងដើរទន្ទឹមគ្នា ពេលចុច Play, Pause, ឬអូស Seek។ |

---

## 3. System Testing

Test កម្មវិធីទាំងមូល (`python main.py`) ដូចពេលប្រើប្រាស់ពិត ដើម្បីឆែកមើល flow, ល្បឿន, sync និងការដោះស្រាយ error។

| Code | ចំណុច Test | របៀប Test | លទ្ធផលរំពឹងទុក |
| :-: | :--- | :--- | :--- |
| ST-01 | **Dubbing ពេញលេញ (Man / Woman)** | Load video → រើស `Voice: Man` ឬ `Voice: Woman` → ចុច **Start Dubbing**។ | រត់ពី Step 1/4 ដល់ 4/4 ចប់ `100%` បិទសំឡេងដើម 100% ហើយបើក preview video ក្នុង player។ |
| ST-02 | **Dubbing ជាមួយ Clone (VoxCPM 2)** | រើស `Voice: Clone (VoxCPM 2)` ប្រើ Video Audio ឬ file គំរូ (`.mp3`/`.wav`) → ចុច **Start Dubbing**។ | កាត់សំឡេងគំរូ (ចាប់ពី `0.0s` បើ file ខ្លី) បង្កើតសំឡេងបានលឿន និងគ្មាន error ពេលបង្កើតសំឡេង។ |
| ST-03 | **Audio-Video Sync** | ធៀបរយៈពេល video ដើម ជាមួយ `khmer_*.mp3` និង `preview_*.mp4`។ | រយៈពេលសំឡេងត្រូវនឹង video (`±0.05s`) មិនយឺត ឬរត់ខុសម៉ោង។ |
| ST-04 | **Stop / Cancel Processing** | ចុច **Start Dubbing** រួចចុច **Stop Processing** ពេលកំពុងដំណើរការ។ | `_cancel_event` បញ្ឈប់ FFmpeg/TTS ភ្លាមៗតាម `run_command_with_cancel()` ដោយមិនគាំងកម្មវិធី។ |
| ST-05 | **Voice Sample Preview** | ចុច **Sample** ក្នុង mode `Man`, `Woman`, `Clone` និង right-click ក្នុង mode `Clone`។ | ចាក់សំឡេងគំរូភ្លាមៗ ហើយពេល right-click បើកផ្ទាំងរើស file គំរូថ្មី។ |
| ST-06 | **Error Handling** | ចុច **Start Dubbing** ពេលមិនទាន់ Load video ឬពេល output file ខូច (`< 1000` bytes)។ | បង្ហាញ popup (`Dubbing Error`) ច្បាស់លាស់ និងបើកប៊ូតុងឱ្យប្រើវិញធម្មតា។ |

---

## 4. End-User Testing (UAT)

ឱ្យអ្នកប្រើប្រាស់សាកល្បងប្រើកម្មវិធីដោយផ្ទាល់ ដើម្បីដឹងថាងាយស្រួលប្រើ និងត្រូវតាមតម្រូវការឬអត់ មុនពេលដាក់ប្រើ ឬប្រគល់គម្រោង។

| Code | សកម្មភាពអ្នកប្រើ | អ្វីដែលត្រូវពិនិត្យ | ស្ថានភាព |
| :-: | :--- | :--- | :-: |
| UAT-01 | **បើកកម្មវិធី និង Load Video** | បើកតាម `run.bat` ឬ `python main.py` រើស video 16:9 ឬ 9:16 មកបង្ហាញក្នុង player មិនខូចរាង។ | ☐ |
| UAT-02 | **បញ្ជា Player** | Play/Pause, អូស timeline, double-click ឆ្វេង/ស្តាំ ដើម្បីថយ/ទៅមុខ `10s`, និងបិទបើកសំឡេងបានធម្មតា។ | ☐ |
| UAT-03 | **ដោត ឬដកកាសពេលចាក់ Video** | ដក ឬដោតកាសពេល video កំពុងលេង សំឡេងប្តូរឧបករណ៍ដោយស្វ័យប្រវត្តិ មិនគាំង `WindowsAudioPlayer`។ | ☐ |
| UAT-04 | **ស្ដាប់គុណភាពសំឡេងខ្មែរ** | សំឡេងខ្មែរច្បាស់ ស្រួលស្ដាប់ ត្រូវតាមភេទ ឬសំឡេង Clone ហើយនិយាយទាន់តាមវីដេអូ។ | ☐ |
| UAT-05 | **Review មុន Save (មិន Auto-Save)** | ពេល dubbing ចប់ វីដេអូរក្សាទុកក្នុង `temp/dubbing_preview` សិន មិនទាន់ save ចូល folder ក្រៅទេ ទាល់តែចុច **Save Video**។ | ☐ |
| UAT-06 | **ចុច Save Video** | ចុច **Save Video** ហើយ export file `.mp4`, `_khmer.srt` និង audio ទៅទីតាំងដែលចង់បានជោគជ័យ។ | ☐ |

---

## កំណត់ត្រា Sign-Off

| អ្នកធ្វើ Test / តួនាទី | ថ្ងៃខែឆ្នាំ | Branch | លទ្ធផល | កំណត់ចំណាំ |
| :--- | :--- | :--- | :-: | :--- |
| Developer / QA | | `reaksa_newFeature` | ☐ Pass / ☐ Fail | |
| End User / Reviewer | | `reaksa_newFeature` | ☐ Pass / ☐ Fail | |
