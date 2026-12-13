"""On-disk TTS utterance library: prebuild wavs, index, runtime lookup."""
from __future__ import annotations

import hashlib
import json
import shutil
import wave
from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from echo_eval.stimulus.tts import (
    CURATED_EDGE_VOICES,
    DEFAULT_EDGE_VOICE,
    TtsError,
    TtsResult,
    synthesize,
    wav_duration_sec,
)
from echo_eval.time_display import beijing_iso

INDEX_NAME = "index.json"
DEFAULT_LIBRARY_DIR = "assets/tts_library"
_TAIL_VERSION = 1
_TAIL_THRESHOLD_DB = -45
_MIN_TAIL_MS = 100
_KEEP_TAIL_MS = 30


def _now() -> str:
    return beijing_iso()


def text_hash(text: str) -> str:
    return hashlib.sha1((text or "").strip().encode("utf-8")).hexdigest()[:12]


def voice_profile(backend: str, voice: str = "") -> str:
    b = (backend or "edge").strip().lower()
    v = (voice or "").strip()
    if b == "edge":
        return f"edge:{(v or DEFAULT_EDGE_VOICE)}"
    if b == "sapi":
        return f"sapi:{(v or 'default')}"
    return f"{b}:{v or 'default'}"


def parse_voice_profile(profile: str) -> tuple[str, str]:
    """Split 'edge:zh-CN-XiaoxiaoNeural' → ('edge', 'zh-CN-XiaoxiaoNeural')."""
    raw = (profile or "").strip()
    if ":" not in raw:
        return "edge", raw or DEFAULT_EDGE_VOICE
    backend, voice = raw.split(":", 1)
    return (backend or "edge").strip().lower(), (voice or "").strip()


def voice_label(profile: str) -> str:
    backend, voice = parse_voice_profile(profile)
    if backend == "edge":
        for v in CURATED_EDGE_VOICES:
            if v.get("id") == voice:
                return str(v.get("label") or voice)
        return voice or profile
    if backend == "sapi":
        return f"本机 SAPI（{voice or 'default'}）"
    return profile


def _safe_token(s: str) -> str:
    out = []
    for ch in (s or ""):
        if ch.isalnum() or ch in ("-", "_", "."):
            out.append(ch)
        else:
            out.append("_")
    return "".join(out)[:80] or "x"


def resolve_library_root(library_dir: str | Path, *, repo_root: Path | None = None) -> Path:
    p = Path(library_dir or DEFAULT_LIBRARY_DIR)
    if not p.is_absolute():
        root = repo_root
        if root is None:
            from echo_eval.config import REPO_ROOT

            root = REPO_ROOT
        p = root / p
    return p.resolve()


def load_index(library_root: Path) -> dict[str, Any]:
    path = library_root / INDEX_NAME
    if not path.is_file():
        return {"version": 1, "entries": [], "updated_at": ""}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {"version": 1, "entries": [], "updated_at": ""}
    if not isinstance(data, dict):
        return {"version": 1, "entries": [], "updated_at": ""}
    data.setdefault("version", 1)
    data.setdefault("entries", [])
    return data


def save_index(library_root: Path, data: dict[str, Any]) -> None:
    library_root.mkdir(parents=True, exist_ok=True)
    data["updated_at"] = _now()
    path = library_root / INDEX_NAME
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def entry_key(
    *,
    case_id: str,
    step_index: int,
    text: str,
    profile: str,
) -> str:
    return f"{profile}|{case_id}|{int(step_index)}|{text_hash(text)}"


def library_file_path(library_root: Path, name: str) -> Path | None:
    if not name:
        return None
    try:
        root = library_root.resolve()
        target = (root / name.replace("\\", "/")).resolve()
    except (OSError, RuntimeError, ValueError):
        return None
    return target if target.is_relative_to(root) else None


def find_index_entry(
    data: dict[str, Any],
    *,
    case_id: str,
    step_index: int,
    text: str,
    profile: str,
    available: Callable[[str], bool],
) -> dict[str, Any] | None:
    key = entry_key(case_id=case_id, step_index=step_index, text=text, profile=profile)
    th = text_hash(text)
    step_index = int(step_index)
    case_matches: list[dict[str, Any]] = []
    text_matches: list[dict[str, Any]] = []
    entries = data.get("entries")
    if not isinstance(entries, list):
        return None
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        recorded_backend = str(entry.get("synth_backend") or "")
        if profile.startswith("edge:") and recorded_backend and recorded_backend != "edge":
            continue
        rel = entry.get("rel_path")
        if not isinstance(rel, str) or not rel:
            continue
        if entry.get("key") == key:
            if available(rel):
                return entry
            continue
        if entry.get("voice_profile") != profile or entry.get("text_hash") != th:
            continue
        try:
            same_step = int(entry.get("step_index")) == step_index
        except (TypeError, ValueError, OverflowError):
            same_step = False
        if str(entry.get("case_id") or "") == case_id and same_step:
            case_matches.append(entry)
        else:
            text_matches.append(entry)
    for candidates in (case_matches, text_matches):
        for entry in candidates:
            if available(entry["rel_path"]):
                return entry
    return None


def find_entry(
    library_root: Path,
    *,
    case_id: str,
    step_index: int,
    text: str,
    profile: str,
) -> dict[str, Any] | None:
    def available(name: str) -> bool:
        target = library_file_path(library_root, name)
        return target is not None and target.is_file()

    return find_index_entry(
        load_index(library_root),
        case_id=case_id, step_index=step_index, text=text, profile=profile,
        available=available,
    )

def resolve_wav(
    library_root: Path,
    *,
    case_id: str,
    step_index: int,
    text: str,
    profile: str,
) -> Path | None:
    e = find_entry(
        library_root,
        case_id=case_id,
        step_index=step_index,
        text=text,
        profile=profile,
    )
    if not e:
        return None
    p = library_file_path(library_root, e["rel_path"])
    return p if p is not None and p.is_file() else None


def _upsert_entry(data: dict[str, Any], entry: dict[str, Any]) -> None:
    entries = list(data.get("entries") or [])
    key = entry.get("key")
    out: list[dict[str, Any]] = []
    replaced = False
    for e in entries:
        if isinstance(e, dict) and e.get("key") == key:
            out.append(entry)
            replaced = True
        elif isinstance(e, dict):
            out.append(e)
    if not replaced:
        out.append(entry)
    data["entries"] = out


def _trim_trailing_silence(path: Path) -> tuple[float, float]:
    """Trim a continuous quiet tail from a staged PCM WAV, preserving the source samples."""
    with wave.open(str(path), "rb") as reader:
        params = reader.getparams()
        pcm = reader.readframes(params.nframes)

    width = params.sampwidth
    frame_size = width * params.nchannels
    frames = len(pcm) // frame_size
    threshold = (1 << (8 * width - 1)) * 10 ** (_TAIL_THRESHOLD_DB / 20)
    zero = 128 if width == 1 else 0
    samples = range(len(pcm) - width, -1, -width)
    last_sound = next((offset for offset in samples if abs(
        int.from_bytes(pcm[offset:offset + width], "little", signed=width != 1) - zero
    ) > threshold), None)
    if last_sound is None:
        return frames / params.framerate, 0.0

    quiet_start = last_sound // frame_size + 1
    if (frames - quiet_start) * 1000 < _MIN_TAIL_MS * params.framerate:
        return frames / params.framerate, 0.0

    keep_frames = quiet_start + round(_KEEP_TAIL_MS * params.framerate / 1000)
    with wave.open(str(path), "wb") as writer:
        writer.setnchannels(params.nchannels)
        writer.setsampwidth(width)
        writer.setframerate(params.framerate)
        writer.writeframes(pcm[:keep_frames * frame_size])
    return keep_frames / params.framerate, (frames - keep_frames) * 1000 / params.framerate


def add_utterance(
    library_root: Path,
    *,
    text: str,
    case_id: str = "",
    step_index: int = 0,
    backend: str = "edge",
    voice: str = "",
    rate: int = 0,
    ffmpeg_path: str = "",
    fallback_sapi: bool = True,
    source: str = "custom",
    force: bool = False,
) -> dict[str, Any]:
    """Prepare one tail-trimmed utterance and publish it in the library."""
    text = (text or "").strip()
    if not text:
        raise TtsError("语音库文本为空")
    library_root = Path(library_root)
    library_root.mkdir(parents=True, exist_ok=True)
    profile = voice_profile(backend, voice)
    cid = (case_id or "").strip() or f"custom_{text_hash(text)}"
    step = int(step_index)

    existing = find_entry(
        library_root, case_id=cid, step_index=step, text=text, profile=profile
    )
    existing_path = library_file_path(library_root, existing["rel_path"]) if existing and not force else None
    if existing_path and not existing_path.is_file():
        existing_path = None
    if existing_path and existing.get("tail_trim_version") == _TAIL_VERSION:
        return {"status": "exists", "entry": existing, "path": str(existing_path)}

    # Publish to a new name so an already running Agent can still read the old
    # index and a fresh task downloads the processed WAV rather than an old copy.
    original_rel = existing_path.relative_to(library_root.resolve()) if existing_path else (
        Path(_safe_token(profile.replace(":", "_"))) / f"{_safe_token(cid)}_{step:02d}_{text_hash(text)}.wav"
    )
    rel_path = original_rel.with_stem(f"{original_rel.stem}_tail_v{_TAIL_VERSION}")
    out_wav = library_root / rel_path
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    entry = dict(existing) if existing_path else {
        "key": entry_key(case_id=cid, step_index=step, text=text, profile=profile),
        "case_id": cid,
        "step_index": step,
        "text": text,
        "text_hash": text_hash(text),
        "voice_profile": profile,
        "source": source,
    }
    with TemporaryDirectory(prefix=".tts-", dir=out_wav.parent) as staging:
        wav = Path(staging) / "audio.wav"
        if existing_path:
            shutil.copyfile(existing_path, wav)
        else:
            result = synthesize(
                text, wav, backend=backend, voice=voice, rate=rate, ffmpeg_path=ffmpeg_path,
                fallback_sapi=fallback_sapi and backend.strip().lower() != "edge",
                case_id=cid, step_index=max(1, step),
            )
            entry["synth_backend"] = result.backend
        try:
            duration, trimmed = _trim_trailing_silence(wav)
        except (wave.Error, EOFError) as exc:
            raise TtsError(f"语音库 WAV 无法裁剪尾部静音: {exc}") from exc
        wav.replace(out_wav)

    entry.update(rel_path=rel_path.as_posix(), duration_sec=round(duration, 3), updated_at=_now(),
                 tail_trim_version=_TAIL_VERSION, tail_trimmed_ms=round(trimmed, 3))
    data = load_index(library_root)
    _upsert_entry(data, entry)
    save_index(library_root, data)
    return {"status": "created", "entry": entry, "path": str(out_wav.resolve())}


def _emit_prebuild_progress(payload: dict[str, Any]) -> None:
    """One NDJSON progress line for streaming console UI."""
    print(json.dumps(payload, ensure_ascii=False), flush=True)


def prebuild_from_excel(
    excel_path: str | Path,
    library_root: Path,
    *,
    backend: str = "edge",
    voice: str = "",
    rate: int = 0,
    ffmpeg_path: str = "",
    fallback_sapi: bool = True,
    wake_text: str = "",
    force: bool = False,
    default_wait_sec: float = 3.0,
    progress: bool = False,
) -> dict[str, Any]:
    """Pre-synthesize all case steps (+ optional wake) into the library.

    force=False reuses and trims legacy WAVs; force=True synthesizes the audio again.
    When progress=True, prints NDJSON lines: progress / done.
    """
    from echo_eval.cases.excel_cases import load_cases

    cases = load_cases(excel_path, default_wait_sec=float(default_wait_sec))
    created = 0
    exists = 0
    errors: list[dict[str, str]] = []

    jobs: list[dict[str, Any]] = []
    wake = (wake_text or "").strip()
    if wake:
        jobs.append(
            {
                "text": wake,
                "case_id": "_wake_",
                "step_index": 0,
                "source": "wake",
                "label": f"唤醒「{wake}」",
            }
        )
    for case in cases:
        for i, step in enumerate(case.steps, 1):
            jobs.append(
                {
                    "text": step.text,
                    "case_id": case.case_id,
                    "step_index": i,
                    "source": "dataset",
                    "label": f"{case.case_id}#{i}",
                }
            )

    total = len(jobs)
    if progress:
        _emit_prebuild_progress(
            {
                "type": "start",
                "total": total,
                "backend": backend,
                "voice": voice,
                "force": bool(force),
                "wake_text": wake,
                "wake_included": bool(wake),
            }
        )

    for done_i, job in enumerate(jobs, 1):
        try:
            r = add_utterance(
                library_root,
                text=str(job["text"]),
                case_id=str(job["case_id"]),
                step_index=int(job["step_index"]),
                backend=backend,
                voice=voice,
                rate=rate,
                ffmpeg_path=ffmpeg_path,
                fallback_sapi=fallback_sapi,
                source=str(job["source"]),
                force=force,
            )
            status = str(r.get("status") or "")
            if status == "created":
                created += 1
            else:
                exists += 1
            if progress:
                _emit_prebuild_progress(
                    {
                        "type": "progress",
                        "done": done_i,
                        "total": total,
                        "percent": round(100.0 * done_i / float(total), 1) if total else 100.0,
                        "status": status or "ok",
                        "case_id": job["case_id"],
                        "step": str(job["step_index"]),
                        "label": job["label"],
                        "created": created,
                        "exists": exists,
                        "errors": len(errors),
                    }
                )
        except Exception as e:
            errors.append(
                {
                    "case_id": str(job["case_id"]),
                    "step": str(job["step_index"]),
                    "error": str(e),
                }
            )
            if progress:
                _emit_prebuild_progress(
                    {
                        "type": "progress",
                        "done": done_i,
                        "total": total,
                        "percent": round(100.0 * done_i / float(total), 1) if total else 100.0,
                        "status": "error",
                        "case_id": job["case_id"],
                        "step": str(job["step_index"]),
                        "label": job["label"],
                        "error": str(e),
                        "created": created,
                        "exists": exists,
                        "errors": len(errors),
                    }
                )

    data = load_index(library_root)
    result = {
        "type": "done",
        "library_root": str(library_root),
        "total": total,
        "created": created,
        "exists": exists,
        "errors": errors,
        "entry_count": len(data.get("entries") or []),
        "updated_at": data.get("updated_at") or "",
        "wake_included": bool(wake),
        "wake_text": wake,
        "backend": backend,
        "voice": voice,
        "force": bool(force),
    }
    if progress:
        _emit_prebuild_progress(result)
    return result


def list_library_voices(library_root: Path) -> list[dict[str, Any]]:
    """Aggregate usable voices already present in the library (by voice_profile)."""
    root = Path(library_root)
    data = load_index(root)
    counts: dict[str, int] = {}
    samples: dict[str, str] = {}
    for e in data.get("entries") or []:
        if not isinstance(e, dict):
            continue
        profile = str(e.get("voice_profile") or "").strip()
        if not profile:
            continue
        recorded_backend = str(e.get("synth_backend") or "")
        if profile.startswith("edge:") and recorded_backend and recorded_backend != "edge":
            continue
        rel = str(e.get("rel_path") or "")
        if not rel or not (root / rel).is_file():
            continue
        counts[profile] = counts.get(profile, 0) + 1
        if profile not in samples:
            samples[profile] = rel.replace("\\", "/")
    out: list[dict[str, Any]] = []
    for profile, count in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])):
        backend, voice = parse_voice_profile(profile)
        out.append(
            {
                "profile": profile,
                "backend": backend,
                "voice": voice,
                "label": voice_label(profile),
                "count": count,
                "sample_rel_path": samples.get(profile) or "",
            }
        )
    return out


def library_status(library_root: Path) -> dict[str, Any]:
    root = Path(library_root)
    data = load_index(root)
    entries = [e for e in (data.get("entries") or []) if isinstance(e, dict)]
    missing = 0
    for e in entries:
        rel = str(e.get("rel_path") or "")
        if not rel or not (root / rel).is_file():
            missing += 1
    voices = list_library_voices(root)
    return {
        "library_root": str(root),
        "exists": root.is_dir(),
        "entry_count": len(entries),
        "missing_files": missing,
        "updated_at": data.get("updated_at") or "",
        "voices": voices,
        "entries": entries[-50:],  # tail for UI
    }


def copy_library_wav_to(out_path: Path, src: Path) -> TtsResult:
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, out_path)
    return TtsResult(
        path=str(out_path.resolve()),
        backend="library",
        text="",
        duration_sec=round(wav_duration_sec(out_path), 3),
        voice="library",
    )
