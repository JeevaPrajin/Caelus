"""Pluggable neural TTS provider registry with built-in, optional Piper, and CosyVoice backends."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import math
import re
import shutil
import socket
import subprocess
import sys
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Protocol, runtime_checkable

MAX_AUDIO_BYTES = 10 * 1024 * 1024
MAX_TTS_TEXT_CHARS = 8_000
_DIGITS_RE = re.compile(r"^\d+$")


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        raise ValueError("Redirects are not permitted.")


def _assert_loopback_resolved(host: str, port: int) -> None:
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError(f"Could not resolve CosyVoice host '{host}': {exc}") from exc
    if not infos:
        raise ValueError(f"CosyVoice host '{host}' resolved to no addresses.")
    for info in infos:
        addr = info[4][0]
        if not ipaddress.ip_address(addr.split("%", 1)[0]).is_loopback:
            raise ValueError(f"CosyVoice host '{host}' resolved to non-loopback address '{addr}'.")

_LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})
_DEFAULT_COMPANION_VOICES: Dict[str, str] = {
    "satura": "af_bella",
    "thena": "af_sarah",
    "luna": "af_sky",
    "orbita": "am_michael",
}
_CREATE_NO_WINDOW_FLAG = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)


@dataclass
class TTSVoiceProfile:
    """Per-companion voice routing preference."""

    companion_id: str
    provider: str = "builtin"
    voice_id: str = ""
    speed: float = 1.0
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class TTSSynthesisResult:
    """Normalized synthesis output returned by all TTS providers."""

    audio_bytes: bytes
    mime_type: str
    provider_used: str
    voice_id: str
    fallback_used: bool = False
    detail: str = ""


@runtime_checkable
class BaseTTSProvider(Protocol):
    """Protocol implemented by every pluggable TTS provider."""

    name: str

    def is_available(self) -> bool:
        ...

    def synthesize(self, text: str, voice_id: str = "", speed: float = 1.0) -> TTSSynthesisResult:
        ...


class BuiltinTTSProvider:
    """Adapter wrapping CAELUS's built-in TTS engine or an injectable synthesis function."""

    name = "builtin"

    def __init__(
        self,
        synth_fn: Optional[Callable[[str, str, float], bytes | TTSSynthesisResult]] = None,
        default_voice_id: str = "default",
    ) -> None:
        self._synth_fn = synth_fn
        self.default_voice_id = default_voice_id

    def is_available(self) -> bool:
        if self._synth_fn is not None:
            return True
        try:
            from caelus.speech.tts import TextToSpeech  # noqa: F401

            return True
        except Exception:
            return False

    def synthesize(self, text: str, voice_id: str = "", speed: float = 1.0) -> TTSSynthesisResult:
        clean_text = str(text or "").strip()
        if not clean_text:
            raise ValueError("TTS text must be non-empty.")
        eff_voice = voice_id or self.default_voice_id
        if self._synth_fn is not None:
            raw = self._synth_fn(clean_text, eff_voice, float(speed))
            if isinstance(raw, TTSSynthesisResult):
                return raw
            return TTSSynthesisResult(
                audio_bytes=bytes(raw),
                mime_type="audio/wav",
                provider_used=self.name,
                voice_id=eff_voice,
            )

        from caelus.speech.tts import TextToSpeech

        engine = TextToSpeech()

        async def _collect() -> bytes:
            chunks: List[bytes] = []
            async for chunk in engine.synthesize_stream(clean_text):
                chunks.append(bytes(chunk))
            return b"".join(chunks)

        audio = asyncio.run(_collect())
        return TTSSynthesisResult(
            audio_bytes=audio,
            mime_type="audio/wav",
            provider_used=self.name,
            voice_id=eff_voice,
        )


class PiperTTSProvider:
    """Optional local Piper CLI neural TTS backend with Windows CREATE_NO_WINDOW hygiene."""

    name = "piper"

    def __init__(
        self,
        binary_path: str = "piper",
        model_path: str = "",
        speaker_id: Optional[str | int] = None,
        timeout_s: float = 30.0,
        runner: Optional[Callable[..., subprocess.CompletedProcess[bytes]]] = None,
    ) -> None:
        self.binary_path = str(binary_path or "piper")
        self.model_path = str(model_path or "")
        self.speaker_id = speaker_id
        self.timeout_s = max(1.0, float(timeout_s))
        self._runner = runner

    def _resolve_binary(self) -> Optional[str]:
        candidate = Path(self.binary_path)
        if candidate.is_file():
            return str(candidate)
        return shutil.which(self.binary_path)

    def is_available(self) -> bool:
        if not self.model_path or not Path(self.model_path).is_file():
            return False
        return self._resolve_binary() is not None

    def synthesize(self, text: str, voice_id: str = "", speed: float = 1.0) -> TTSSynthesisResult:
        clean_text = str(text or "").strip()
        if not clean_text:
            raise ValueError("TTS text must be non-empty.")
        if len(clean_text) > MAX_TTS_TEXT_CHARS:
            raise ValueError(f"TTS text exceeds maximum length ({MAX_TTS_TEXT_CHARS} chars).")
        speed_f = float(speed)
        if not math.isfinite(speed_f) or not (0.25 <= speed_f <= 4.0):
            raise ValueError(f"Piper speed must be finite and in [0.25, 4.0], got {speed!r}.")
        resolved = self._resolve_binary()
        if resolved is None:
            raise FileNotFoundError(f"Piper binary not found: {self.binary_path!r}")
        if not self.model_path or not Path(self.model_path).is_file():
            raise FileNotFoundError(f"Piper model file not found: {self.model_path!r}")

        cmd = [resolved, "--model", self.model_path, "--output_file", "-"]
        effective_speaker = voice_id if voice_id else (str(self.speaker_id) if self.speaker_id is not None else "")
        if effective_speaker:
            if not _DIGITS_RE.match(effective_speaker):
                raise ValueError(f"Piper speaker ID must be numeric digits, got {effective_speaker!r}.")
            cmd.extend(["--speaker", effective_speaker])
        if abs(speed_f - 1.0) > 1e-3:
            cmd.extend(["--length_scale", f"{1.0 / speed_f:.3f}"])

        run_kwargs: Dict[str, Any] = {
            "input": clean_text.encode("utf-8"),
            "capture_output": True,
            "timeout": self.timeout_s,
            "check": False,
        }
        if sys.platform == "win32":
            run_kwargs["creationflags"] = _CREATE_NO_WINDOW_FLAG

        runner = self._runner or subprocess.run
        proc = runner(cmd, **run_kwargs)
        if proc.returncode != 0:
            err = (proc.stderr or b"").decode("utf-8", errors="replace").strip()[:500]
            raise RuntimeError(f"Piper exited with code {proc.returncode}: {err}")
        raw_out = proc.stdout or b""
        if len(raw_out) > MAX_AUDIO_BYTES:
            raise RuntimeError(f"Piper audio output exceeds maximum size ({MAX_AUDIO_BYTES} bytes).")
        audio = bytes(raw_out)
        if not audio:
            raise RuntimeError("Piper produced empty audio output.")
        return TTSSynthesisResult(
            audio_bytes=audio,
            mime_type="audio/wav",
            provider_used=self.name,
            voice_id=effective_speaker or Path(self.model_path).stem,
        )


def _normalize_host(host: str) -> str:
    raw = str(host or "").strip().lower()
    if raw.startswith("[") and raw.endswith("]"):
        raw = raw[1:-1]
    return raw


class CosyVoiceTTSProvider:
    """Optional loopback-only HTTP backend for a local CosyVoice inference server."""

    name = "cosyvoice"

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 50000,
        endpoint: str = "/inference_sft",
        default_speaker: str = "satura",
        timeout_s: float = 30.0,
        allow_remote: bool = False,
        transport: Optional[Callable[[str, str, Optional[bytes], float], Any]] = None,
    ) -> None:
        norm_host = _normalize_host(host)
        if not norm_host:
            raise ValueError("CosyVoice host must be non-empty.")
        if not allow_remote and norm_host not in _LOOPBACK_HOSTS:
            raise ValueError(
                f"CosyVoice host '{host}' is non-loopback; set allow_remote=True to permit remote endpoints."
            )
        port_num = int(port)
        if not (1 <= port_num <= 65535):
            raise ValueError(f"CosyVoice port out of range: {port}")

        ep_raw = str(endpoint or "")
        if any(ch in ep_raw for ch in ("?", "#")) or any(ch.isspace() for ch in ep_raw):
            raise ValueError(f"Invalid CosyVoice endpoint: {endpoint!r}")
        self.host = norm_host
        self.port = port_num
        self.endpoint = ep_raw if ep_raw.startswith("/") else f"/{ep_raw}"
        self.default_speaker = str(default_speaker or "satura")
        self.timeout_s = max(1.0, float(timeout_s))
        self.allow_remote = bool(allow_remote)
        self._transport = transport

    @property
    def base_url(self) -> str:
        host_fmt = f"[{self.host}]" if ":" in self.host else self.host
        return f"http://{host_fmt}:{self.port}"

    def is_available(self) -> bool:
        if self._transport is not None:
            try:
                res = self._transport("GET", f"{self.base_url}/", None, min(self.timeout_s, 2.0))
                if isinstance(res, bool):
                    return res
                if isinstance(res, tuple) and len(res) >= 1:
                    return int(res[0]) < 500
                return bool(res)
            except Exception:
                return False
        try:
            with socket.create_connection((self.host, self.port), timeout=1.0):
                return True
        except OSError:
            return False

    def synthesize(self, text: str, voice_id: str = "", speed: float = 1.0) -> TTSSynthesisResult:
        clean_text = str(text or "").strip()
        if not clean_text:
            raise ValueError("TTS text must be non-empty.")
        if len(clean_text) > MAX_TTS_TEXT_CHARS:
            raise ValueError(f"TTS text exceeds maximum length ({MAX_TTS_TEXT_CHARS} chars).")
        speed_f = float(speed)
        if not math.isfinite(speed_f) or not (0.25 <= speed_f <= 4.0):
            raise ValueError(f"CosyVoice speed must be finite and in [0.25, 4.0], got {speed!r}.")
        speaker = voice_id or self.default_speaker
        payload = json.dumps(
            {
                "tts_text": clean_text,
                "spk_id": speaker,
                "speed": speed_f,
            },
            allow_nan=False,
        ).encode("utf-8")
        url = f"{self.base_url}{self.endpoint}"

        if self._transport is not None:
            res = self._transport("POST", url, payload, self.timeout_s)
            if isinstance(res, tuple) and len(res) >= 2:
                status, body = int(res[0]), bytes(res[1])
                if status >= 400:
                    raise RuntimeError(f"CosyVoice HTTP {status}")
                audio = body
            else:
                audio = bytes(res)
            if len(audio) > MAX_AUDIO_BYTES:
                raise RuntimeError(f"CosyVoice audio output exceeds maximum size ({MAX_AUDIO_BYTES} bytes).")
        else:
            if not self.allow_remote:
                _assert_loopback_resolved(self.host, self.port)
            req = urllib.request.Request(
                url,
                data=payload,
                method="POST",
                headers={"Content-Type": "application/json"},
            )
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirectHandler())
            with opener.open(req, timeout=self.timeout_s) as resp:
                raw_data = resp.read(MAX_AUDIO_BYTES + 1)
                if len(raw_data) > MAX_AUDIO_BYTES:
                    raise RuntimeError(f"CosyVoice audio output exceeds maximum size ({MAX_AUDIO_BYTES} bytes).")
                audio = bytes(raw_data)

        if not audio:
            raise RuntimeError("CosyVoice produced empty audio output.")
        return TTSSynthesisResult(
            audio_bytes=audio,
            mime_type="audio/wav",
            provider_used=self.name,
            voice_id=speaker,
        )


class TTSProviderRegistry:
    """Registry managing TTS providers, per-companion profiles, and graceful fallback."""

    def __init__(
        self,
        providers: Optional[List[BaseTTSProvider]] = None,
        profiles: Optional[Dict[str, TTSVoiceProfile]] = None,
    ) -> None:
        self._providers: Dict[str, BaseTTSProvider] = {}
        self._profiles: Dict[str, TTSVoiceProfile] = {
            cid: TTSVoiceProfile(companion_id=cid, provider="builtin", voice_id=vid)
            for cid, vid in _DEFAULT_COMPANION_VOICES.items()
        }
        if providers:
            for provider in providers:
                self.register(provider)
        if profiles:
            for prof in profiles.values():
                self.set_profile(prof)

    def register(self, provider: BaseTTSProvider) -> None:
        self._providers[provider.name] = provider

    def get_provider(self, name: str) -> Optional[BaseTTSProvider]:
        return self._providers.get(str(name or "").strip().lower())

    def set_profile(self, profile: TTSVoiceProfile) -> None:
        cid = profile.companion_id.strip().lower()
        self._profiles[cid] = TTSVoiceProfile(
            companion_id=cid,
            provider=profile.provider.strip().lower() or "builtin",
            voice_id=profile.voice_id,
            speed=float(profile.speed),
            extra=dict(profile.extra),
        )

    def get_profile(self, companion_id: str) -> TTSVoiceProfile:
        cid = str(companion_id or "satura").strip().lower()
        if cid in self._profiles:
            return self._profiles[cid]
        return TTSVoiceProfile(
            companion_id=cid,
            provider="builtin",
            voice_id=_DEFAULT_COMPANION_VOICES.get("satura", "default"),
        )

    def list_providers(self) -> list[dict[str, Any]]:
        return [
            {"name": name, "available": bool(provider.is_available())}
            for name, provider in self._providers.items()
        ]

    def synthesize_for_companion(
        self,
        companion_id: str,
        text: str,
        preferred_provider: Optional[str] = None,
    ) -> TTSSynthesisResult:
        profile = self.get_profile(companion_id)
        target_name = str(preferred_provider or profile.provider or "builtin").strip().lower()
        target = self.get_provider(target_name)
        fallback_reason = ""

        if target_name != "builtin":
            if target is None:
                fallback_reason = f"Provider '{target_name}' is not registered; fell back to builtin."
            elif not target.is_available():
                fallback_reason = f"Provider '{target_name}' is unavailable; fell back to builtin."
            else:
                try:
                    return target.synthesize(text, voice_id=profile.voice_id, speed=profile.speed)
                except Exception as exc:
                    fallback_reason = f"Provider '{target_name}' failed ({type(exc).__name__}: {exc}); fell back to builtin."

        builtin = self.get_provider("builtin")
        if builtin is None:
            raise RuntimeError(fallback_reason or "No 'builtin' fallback TTS provider is registered.")
        res = builtin.synthesize(text, voice_id=profile.voice_id, speed=profile.speed)
        if fallback_reason:
            return TTSSynthesisResult(
                audio_bytes=res.audio_bytes,
                mime_type=res.mime_type,
                provider_used=res.provider_used,
                voice_id=res.voice_id,
                fallback_used=True,
                detail=fallback_reason,
            )
        return res
