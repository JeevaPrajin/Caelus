"""Privacy-gated OS-event proactive triggers engine (offline, deterministic)."""

from __future__ import annotations

import itertools
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, List, Optional, Tuple

from caelus.memory.ambient_timeline import AmbientPrivacyFilter

VALID_OS_EVENT_KINDS: frozenset[str] = frozenset(
    {"file_dropped", "clipboard_error", "build_failed", "window_idle"}
)

_PARTIAL_DOWNLOAD_SUFFIXES: frozenset[str] = frozenset({".crdownload", ".part", ".tmp"})
_MAX_SUMMARY_CHARS = 1200
_MAX_SCAN_ENTRIES = 2000

_RUST_ERR_RE = re.compile(r"\berror\[E\d+\]")
_JS_ERR_RE = re.compile(r"\b\w*Error\s*:")
_JS_FRAME_RE = re.compile(r"(?m)^\s*at\s+\S+")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


@dataclass
class OSEvent:
    """Normalized local OS event eligible for proactive rule evaluation."""

    kind: str
    source_app: str
    window_title: str
    summary: str
    payload: dict[str, Any] = field(default_factory=dict)
    timestamp_utc: str = field(default_factory=_utc_now_iso)


@dataclass
class TriggerRule:
    """Deterministic rule mapping an OS event to a companion prompt suggestion."""

    rule_id: str
    name: str
    event_kind: str
    pattern: str = ""
    companion_id: str = "satura"
    role_id: str = "architect"
    prompt_template: str = "{summary}"
    cooldown_seconds: float = 60.0
    enabled: bool = True


@dataclass
class TriggeredAction:
    """Action emitted when an enabled trigger rule matches an allowed OS event."""

    rule_id: str
    rule_name: str
    companion_id: str
    role_id: str
    prompt: str
    event: OSEvent
    timestamp_utc: str = field(default_factory=_utc_now_iso)


def default_proactive_rules() -> List[TriggerRule]:
    """Returns built-in default OS-event proactive trigger rules."""
    return [
        TriggerRule(
            rule_id="clipboard_stacktrace_triage",
            name="Clipboard Stack Trace Triage",
            event_kind="clipboard_error",
            pattern="",
            companion_id="satura",
            role_id="architect",
            prompt_template="Diagnose this copied error trace and suggest a minimal fix:\n{summary}",
            cooldown_seconds=60.0,
            enabled=True,
        ),
        TriggerRule(
            rule_id="downloads_file_drop",
            name="New Downloaded File",
            event_kind="file_dropped",
            pattern="",
            companion_id="thena",
            role_id="scholar",
            prompt_template="A new file arrived; summarize or organize if helpful: {summary}",
            cooldown_seconds=30.0,
            enabled=True,
        ),
        TriggerRule(
            rule_id="build_failure_triage",
            name="Build Failure Triage",
            event_kind="build_failed",
            pattern="",
            companion_id="orbita",
            role_id="architect",
            prompt_template="Investigate this build failure and propose the narrowest fix:\n{summary}",
            cooldown_seconds=90.0,
            enabled=True,
        ),
    ]


def _classify_stack_trace(text: str) -> Optional[str]:
    if "traceback (most recent call last):" in text.lower():
        return "python"
    if "panicked at" in text or _RUST_ERR_RE.search(text):
        return "rust"
    if _JS_ERR_RE.search(text) and _JS_FRAME_RE.search(text):
        return "javascript"
    return None


def detect_clipboard_stack_trace(
    text: str,
    source_app: str = "clipboard",
    window_title: str = "",
    privacy_filter: Optional[AmbientPrivacyFilter] = None,
) -> Optional[OSEvent]:
    """Detects Python, Rust, or JS/TS stack traces in clipboard text after privacy gating."""
    pf = privacy_filter or AmbientPrivacyFilter()
    if pf.is_blocked(source_app, window_title):
        return None
    raw = str(text or "")
    if not raw.strip():
        return None
    lang = _classify_stack_trace(raw)
    if lang is None:
        return None
    redacted_summary = pf.redact(raw.strip())[:_MAX_SUMMARY_CHARS]
    redacted_title = pf.redact(str(window_title or "").strip())
    return OSEvent(
        kind="clipboard_error",
        source_app=str(source_app or "clipboard").strip(),
        window_title=redacted_title,
        summary=redacted_summary,
        payload={"language": lang},
        timestamp_utc=_utc_now_iso(),
    )


_MAX_PATTERN_CHARS = 256
_MAX_TITLE_CHARS = 512
_MAX_APP_CHARS = 128
_PLACEHOLDER_RE = re.compile(r"\{(summary|source_app|window_title|kind)\}")


def scan_directory_drops(
    directory: Path | str,
    known_files: set[str],
    extensions: Optional[Iterable[str]] = None,
) -> Tuple[List[OSEvent], set[str]]:
    """Detects newly completed files dropped into a directory, ignoring partial temp files."""
    dir_path = Path(directory)
    updated_known = set(known_files)
    if not dir_path.is_dir():
        return [], updated_known

    allowed_exts: Optional[frozenset[str]] = None
    if extensions is not None:
        allowed_exts = frozenset(
            ext.lower() if ext.startswith(".") else f".{ext.lower()}"
            for ext in (str(e).strip() for e in extensions)
            if ext
        )

    events: List[OSEvent] = []
    entries = sorted(itertools.islice(dir_path.iterdir(), _MAX_SCAN_ENTRIES), key=lambda p: p.name)
    for entry in entries:
        if entry.is_symlink() or not entry.is_file():
            continue
        suffix = entry.suffix.lower()
        if suffix in _PARTIAL_DOWNLOAD_SUFFIXES:
            continue
        name = entry.name
        if name in updated_known:
            continue
        updated_known.add(name)
        if allowed_exts is not None and suffix not in allowed_exts:
            continue
        events.append(
            OSEvent(
                kind="file_dropped",
                source_app="filesystem",
                window_title=str(dir_path),
                summary=f"New file dropped: {name}",
                payload={"path": str(entry), "filename": name, "extension": suffix},
                timestamp_utc=_utc_now_iso(),
            )
        )
    return events, updated_known


def _matches_pattern(pattern: str, text: str) -> bool:
    pat = (pattern or "").strip()[:_MAX_PATTERN_CHARS]
    if not pat:
        return True
    try:
        return re.search(pat, text, re.IGNORECASE) is not None
    except re.error:
        return pat.lower() in text.lower()


def _render_prompt_template(template: str, fields: Dict[str, str]) -> str:
    return _PLACEHOLDER_RE.sub(lambda m: fields[m.group(1)], str(template or ""))


class EventTriggerEngine:
    """Evaluates privacy-filtered OS events against cooldown-protected trigger rules."""

    def __init__(
        self,
        rules: Optional[List[TriggerRule]] = None,
        privacy_filter: Optional[AmbientPrivacyFilter] = None,
        on_trigger: Optional[Callable[[TriggeredAction], Any]] = None,
        clock: Optional[Callable[[], float]] = None,
    ) -> None:
        self.rules: List[TriggerRule] = list(rules) if rules is not None else default_proactive_rules()
        self.privacy_filter = privacy_filter or AmbientPrivacyFilter()
        self._on_trigger = on_trigger
        self._clock = clock or time.monotonic
        self._last_fired: dict[str, float] = {}
        self._lock = threading.Lock()

    def evaluate(self, event: OSEvent) -> List[TriggeredAction]:
        """Evaluates an OS event and returns/dispatches all non-cooldown matching actions."""
        if event.kind not in VALID_OS_EVENT_KINDS:
            raise ValueError(
                f"Unsupported OS event kind '{event.kind}'. Expected one of {sorted(VALID_OS_EVENT_KINDS)}."
            )
        if self.privacy_filter.is_blocked(event.source_app, event.window_title):
            return []

        clean_app = self.privacy_filter.redact(str(event.source_app or "")[:_MAX_APP_CHARS])
        clean_title = self.privacy_filter.redact(str(event.window_title or "")[:_MAX_TITLE_CHARS])
        clean_summary = self.privacy_filter.redact(str(event.summary or "")[:_MAX_SUMMARY_CHARS])
        clean_event = OSEvent(
            kind=event.kind,
            source_app=clean_app,
            window_title=clean_title,
            summary=clean_summary,
            payload=self.privacy_filter.scrub_metadata(event.payload),
            timestamp_utc=event.timestamp_utc,
        )
        match_haystack = f"{clean_event.source_app} {clean_title} {clean_summary}"
        fields = {
            "summary": clean_summary,
            "source_app": clean_event.source_app,
            "window_title": clean_title,
            "kind": clean_event.kind,
        }
        actions: List[TriggeredAction] = []
        with self._lock:
            now = float(self._clock())
            for rule in self.rules:
                if not rule.enabled or rule.event_kind != clean_event.kind:
                    continue
                if not _matches_pattern(rule.pattern, match_haystack):
                    continue
                cooldown = max(0.0, float(rule.cooldown_seconds))
                last = self._last_fired.get(rule.rule_id)
                if last is not None and (now - last) < cooldown:
                    continue
                prompt = _render_prompt_template(rule.prompt_template, fields)
                self._last_fired[rule.rule_id] = now
                action = TriggeredAction(
                    rule_id=rule.rule_id,
                    rule_name=rule.name,
                    companion_id=rule.companion_id,
                    role_id=rule.role_id,
                    prompt=prompt,
                    event=clean_event,
                    timestamp_utc=_utc_now_iso(),
                )
                actions.append(action)

        if self._on_trigger is not None:
            for action in actions:
                self._on_trigger(action)

        return actions
