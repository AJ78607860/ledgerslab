"""Quadrahelm voice on ElevenLabs, ported from Caliber CFO's voice gateway.

Speech in and speech out only: what is said becomes text here, the page sends
that text to the Quadrahelm command endpoint exactly as if it were typed, and the
answer's text is turned back into speech here. ElevenLabs never decides
anything and never sees credentials or the ledger, only the words said and
the words answered. The key stays on the server.

Settings (all optional except the key):
  ELEVENLABS_API_KEY        the key; without it the page uses the browser's own speech
  QUADRAHELM_VOICE=off          switch ElevenLabs off even with a key
  QUADRAHELM_VOICE_ID           default George (JBFqnCBsd6RMkjVDRZzb), a warm British voice
  QUADRAHELM_VOICE_TTS_MODEL    default eleven_flash_v2_5 (low latency)
  QUADRAHELM_VOICE_STT_MODEL    default scribe_v2
  QUADRAHELM_VOICE_DAILY_LIMIT  requests per day (default 500)
"""
from __future__ import annotations

import json
import logging
import os
import re
import secrets
import time

log = logging.getLogger("ledgerslab.quadrahelm.voice")

API = "https://api.elevenlabs.io/v1"
DEFAULT_VOICE = "JBFqnCBsd6RMkjVDRZzb"
MAX_TEXT = 1200
MAX_AUDIO = 10 * 1024 * 1024
AUDIO_TYPES = ("audio/webm", "audio/ogg", "audio/mp4", "audio/mpeg", "audio/wav", "audio/x-wav", "audio/aac")


class VoiceError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def speakable(text: str) -> str:
    t = str(text or "")
    t = re.sub(r"```.*?```", " ", t, flags=re.S)
    t = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", t)
    t = re.sub(r"https?://\S+", "", t)
    t = re.sub(r"#(\d+)", r"number \1", t)
    t = re.sub(r"[*_`#>|]+", "", t)
    t = re.sub(r"^\s*[-•]\s+", "", t, flags=re.M)
    t = t.replace("’", "'").replace("−", "minus ")
    t = re.sub(r"\s+", " ", t).strip()
    if len(t) > MAX_TEXT:
        cut = t[:MAX_TEXT]
        end = max(cut.rfind(". "), cut.rfind("? "), cut.rfind("! "))
        t = (cut[: end + 1] if end > MAX_TEXT // 2 else cut).strip() + " The rest is on screen."
    return t


CACHE_ENTRIES = 200            # recent phrases kept so a repeat costs nothing
CACHE_BYTES = 24 * 1024 * 1024


class Voice:
    def __init__(self, transport, env=os.environ, clock=time.time):
        self.transport, self.env, self.clock = transport, env, clock
        self.used = {}
        self.chars = {}            # day -> characters sent to ElevenLabs (what it bills)
        self.cache_hits = {}       # day -> replies served from the cache
        self._cache: dict = {}     # (voice, model, text) -> audio, oldest first

    def _day(self):
        return time.strftime("%Y-%m-%d", time.gmtime(self.clock()))

    def usage(self) -> dict:
        """Today's voice use, for the spend meter: requests, billed characters
        and repeats served from the cache (which cost nothing)."""
        day = self._day()
        return {"calls": self.used.get(day, 0), "chars": self.chars.get(day, 0),
                "cached": self.cache_hits.get(day, 0),
                "limit": int(self._env("QUADRAHELM_VOICE_DAILY_LIMIT", "500"))}

    def _env(self, name, default=""):
        return (self.env.get(name) or "").strip() or default

    def enabled(self) -> bool:
        return bool(self._env("ELEVENLABS_API_KEY")) and \
            self._env("QUADRAHELM_VOICE", "on").lower() not in ("off", "0", "false", "no")

    def status(self):
        on = self.enabled()
        return {"provider": "elevenlabs" if on else "browser",
                "speak_model": self._env("QUADRAHELM_VOICE_TTS_MODEL", "eleven_flash_v2_5") if on else None,
                "listen_model": self._env("QUADRAHELM_VOICE_STT_MODEL", "scribe_v2") if on else None,
                "language": "en-GB", "max_text": MAX_TEXT}

    def _spend(self):
        day = time.strftime("%Y-%m-%d", time.gmtime(self.clock()))
        if self.used.get(day, 0) >= int(self._env("QUADRAHELM_VOICE_DAILY_LIMIT", "500")):
            raise VoiceError(429, "Voice has reached today's limit. Typing still works.")
        self.used = {day: self.used.get(day, 0) + 1}

    def _upstream(self, where, status):
        log.warning("voice %s failed: HTTP %s", where, status)
        if status in (401, 403):
            return VoiceError(502, "ElevenLabs refused the key. Check ELEVENLABS_API_KEY on the host.")
        if status == 429:
            return VoiceError(503, "ElevenLabs is busy or out of credit. Typing still works.")
        return VoiceError(502, "ElevenLabs didn't answer. Typing still works.")

    def speak(self, text) -> bytes:
        if not self.enabled():
            raise VoiceError(409, "ElevenLabs voice is not set up on this server")
        text = speakable(text)
        if not text:
            raise VoiceError(400, "nothing to say")
        voice = self._env("QUADRAHELM_VOICE_ID", DEFAULT_VOICE)
        if not re.fullmatch(r"[A-Za-z0-9]{8,40}", voice):
            raise VoiceError(500, "QUADRAHELM_VOICE_ID is not a voice id")
        model = self._env("QUADRAHELM_VOICE_TTS_MODEL", "eleven_flash_v2_5")
        key = (voice, model, text)
        if key in self._cache:
            # A phrase said before (a greeting, "Working on it"): replay it free.
            audio = self._cache.pop(key)
            self._cache[key] = audio
            day = self._day()
            self.cache_hits = {day: self.cache_hits.get(day, 0) + 1}
            return audio
        self._spend()
        payload = {"text": text, "model_id": model,
                   "voice_settings": {"stability": 0.55, "similarity_boost": 0.8, "style": 0.15}}
        if "flash" in model or "turbo" in model:
            payload["language_code"] = "en"
        status, raw = self.transport(
            "POST", f"{API}/text-to-speech/{voice}/stream?output_format=mp3_44100_64",
            {"xi-api-key": self._env("ELEVENLABS_API_KEY"), "Accept": "audio/mpeg",
             "Content-Type": "application/json"}, json.dumps(payload).encode(), 30.0)
        if status != 200:
            raise self._upstream("speak", status)
        day = self._day()
        self.chars = {day: self.chars.get(day, 0) + len(text)}
        self._cache[key] = raw
        while self._cache and (len(self._cache) > CACHE_ENTRIES
                               or sum(map(len, self._cache.values())) > CACHE_BYTES):
            self._cache.pop(next(iter(self._cache)))
        return raw

    def transcribe(self, content_type, data: bytes) -> str:
        if not self.enabled():
            raise VoiceError(409, "ElevenLabs voice is not set up on this server")
        kind = (content_type or "").split(";")[0].strip().lower()
        if kind not in AUDIO_TYPES:
            raise VoiceError(415, "send an audio clip")
        if len(data) > MAX_AUDIO:
            raise VoiceError(413, "That clip is too long.")
        if len(data) < 1000:
            return ""
        self._spend()
        ext = {"audio/webm": "webm", "audio/ogg": "ogg", "audio/mp4": "m4a", "audio/mpeg": "mp3",
               "audio/aac": "aac"}.get(kind, "wav")
        boundary = "quadrahelm" + secrets.token_hex(12)
        fields = {"model_id": self._env("QUADRAHELM_VOICE_STT_MODEL", "scribe_v2"),
                  "tag_audio_events": "false", "language_code": "en", "timestamps_granularity": "none"}
        parts = []
        for name, value in fields.items():
            parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n"
                         f"{value}\r\n".encode())
        parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
                     f"filename=\"command.{ext}\"\r\nContent-Type: {kind}\r\n\r\n".encode() + data + b"\r\n")
        parts.append(f"--{boundary}--\r\n".encode())
        status, raw = self.transport(
            "POST", f"{API}/speech-to-text",
            {"xi-api-key": self._env("ELEVENLABS_API_KEY"),
             "Content-Type": f"multipart/form-data; boundary={boundary}"}, b"".join(parts), 30.0)
        if status != 200:
            raise self._upstream("transcribe", status)
        try:
            text = str(json.loads(raw).get("text") or "")
        except (ValueError, AttributeError):
            raise VoiceError(502, "ElevenLabs sent something Quadrahelm couldn't read.") from None
        return re.sub(r"\s+", " ", re.sub(r"\([^)]*\)|\[[^\]]*\]", " ", text)).strip()
