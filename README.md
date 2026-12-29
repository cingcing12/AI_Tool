<p align="center">
  <img src="assets/app_logo.png" width="128" alt="Video Translate & Subtitle Studio Logo" />
</p>

# Video Translate & Subtitle Studio (Khmer AI Dubbing)

A sleek Apple Liquid Glass desktop app for automatic video speech transcription, natural Khmer translation, karaoke-style CC subtitles, and Khmer AI voice dubbing (Normal & VoxCPM 2 Voice Cloning).

---

## 1. Quick Start

```bash
pip install -r requirements.txt
python main.py
```

1. Click the **Key (`🔑`)** button in the top bar and sign in with one or more **Gmail** accounts (used for speech transcription & Khmer translation).
2. Click **Load Video**, choose your **Voice** mode (`Normal` or `Clone (VoxCPM 2)`), and click **Start Dubbing**.
3. The finished `.mp4` video is automatically exported to your `Downloads` (or chosen **Save To**) folder.

---

## 2. Normal Khmer Voice Setup (2 Choices for Teammates)

To keep the repository lightweight, the local `.onnx` voice model is **not** pushed to GitHub (`models/` is in `.gitignore`). You have **2 choices** to run `Voice: Normal`:

### Choice 1: Ask LIHOUR for the Offline Model (Fastest, 100% Offline)
1. Ask **LIHOUR** for these two files:
   - `km_KH-piseth-ep569.onnx`
   - `km_KH-piseth-ep569.onnx.json`
2. Place both files into:
   ```text
   models/piper/km_KH-piseth-ep569.onnx
   models/piper/km_KH-piseth-ep569.onnx.json
   ```
3. Run `python main.py` — `Voice: Normal` will work immediately offline.

### Choice 2: Automatic Online `edge-tts` (`km-KH-PisethNeural`) — Works Out-of-the-Box!
If `models/piper/km_KH-piseth-ep569.onnx` is not present, `src/core/piper_khmer.py` **automatically falls back** to online Microsoft Edge-TTS (`km-KH-PisethNeural`) as long as `edge-tts` is installed (`pip install -r requirements.txt`). No manual code changes required!

---

## 3. Voice Cloning (`Voice: Clone (VoxCPM 2)`)

- **Google Colab T4 GPU (Recommended):** Upload `colab/VoxCPM2_Colab_Server.ipynb` to Google Colab, select **Runtime -> T4 GPU -> Run all**, copy the `https://....trycloudflare.com` URL, and paste it into `🔑` -> **Colab T4 GPU**.
- **Auto Cloud Demo:** If no Colab URL is set, the app automatically tries the public OpenBMB VoxCPM 2 Cloud Demo (`openbmb/VoxCPM-Demo`) when available, with local fallback.
