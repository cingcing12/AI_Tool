"""
API Key Manager for Free-Tier Groq (Whisper Transcript) & Google Gemini (Translation).
Supports multiple API keys per provider with automatic rotation on rate limits (HTTP 429)
and persists keys locally in `.api_keys.json` (git-ignored).
"""

from __future__ import annotations

import json
import os
import re
import threading
from typing import Dict, List, Optional


def parse_api_keys(raw_text: str) -> List[str]:
    """Parse one or more API keys separated by newlines, commas, or semicolons."""
    if not raw_text:
        return []
    tokens = re.split(r"[\r\n,;]+", raw_text)
    keys: List[str] = []
    seen = set()
    for token in tokens:
        cleaned = token.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            keys.append(cleaned)
    return keys


class ApiKeyManager:
    """Thread-safe manager for multi-key Groq & Gemini free-tier API credentials."""

    GROQ_FREE_MODELS = ("whisper-large-v3-turbo", "whisper-large-v3")
    GEMINI_FREE_MODELS = (
        "gemini-3.5-flash-lite",
        "gemini-3.8-flash",
        "gemini-flash-lite-latest",
        "gemini-flash-latest",
    )

    def __init__(self, config_path: Optional[str] = None):
        if config_path is None:
            base_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
            config_path = os.path.join(base_dir, ".api_keys.json")
        self.config_path = config_path
        self._lock = threading.Lock()
        self._groq_keys: List[str] = []
        self._gemini_keys: List[str] = []
        self._groq_index = 0
        self._gemini_index = 0
        self.load()

    def load(self) -> None:
        """Load saved keys from disk if present."""
        with self._lock:
            self._groq_keys = []
            self._gemini_keys = []
            if os.path.exists(self.config_path):
                try:
                    with open(self.config_path, "r", encoding="utf-8") as f:
                        data: Dict = json.load(f)
                    if isinstance(data, dict):
                        self._groq_keys = parse_api_keys("\n".join(data.get("groq_keys", [])))
                        self._gemini_keys = parse_api_keys("\n".join(data.get("gemini_keys", [])))
                except Exception:
                    pass

    def save(self, groq_keys: List[str], gemini_keys: List[str]) -> None:
        """Save cleaned multi-key lists to `.api_keys.json`."""
        cleaned_groq = parse_api_keys("\n".join(groq_keys))
        cleaned_gemini = parse_api_keys("\n".join(gemini_keys))
        with self._lock:
            self._groq_keys = cleaned_groq
            self._gemini_keys = cleaned_gemini
            self._groq_index = 0
            self._gemini_index = 0
            os.makedirs(os.path.dirname(os.path.abspath(self.config_path)), exist_ok=True)
            with open(self.config_path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "groq_keys": self._groq_keys,
                        "gemini_keys": self._gemini_keys,
                    },
                    f,
                    indent=2,
                )

    def get_groq_keys(self) -> List[str]:
        """Return Groq keys ordered starting from the current rotation index."""
        with self._lock:
            if not self._groq_keys:
                return []
            idx = self._groq_index % len(self._groq_keys)
            return self._groq_keys[idx:] + self._groq_keys[:idx]

    def get_gemini_keys(self) -> List[str]:
        """Return Gemini keys ordered starting from the current rotation index."""
        with self._lock:
            if not self._gemini_keys:
                return []
            idx = self._gemini_index % len(self._gemini_keys)
            return self._gemini_keys[idx:] + self._gemini_keys[:idx]

    def advance_groq_key(self) -> None:
        """Rotate to the next Groq key after a rate-limit or auth failure."""
        with self._lock:
            if self._groq_keys:
                self._groq_index = (self._groq_index + 1) % len(self._groq_keys)

    def advance_gemini_key(self) -> None:
        """Rotate to the next Gemini key after a rate-limit or auth failure."""
        with self._lock:
            if self._gemini_keys:
                self._gemini_index = (self._gemini_index + 1) % len(self._gemini_keys)

    def has_groq_keys(self) -> bool:
        with self._lock:
            return len(self._groq_keys) > 0

    def has_gemini_keys(self) -> bool:
        with self._lock:
            return len(self._gemini_keys) > 0

    def has_any_keys(self) -> bool:
        with self._lock:
            return bool(self._groq_keys or self._gemini_keys)

    def get_status_summary(self) -> str:
        with self._lock:
            return f"Groq: {len(self._groq_keys)} | Gemini: {len(self._gemini_keys)}"
