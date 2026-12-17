"""Export task input WAVs without regenerating speech or changing the evidence."""
from __future__ import annotations

import json
import re
import shutil
import sys
import unicodedata
from collections import Counter
from contextlib import ExitStack
from pathlib import Path
from zipfile import BadZipFile, ZIP_DEFLATED, ZipFile

from echo_eval.cases.cloud_voice_dataset import archive_cases
from echo_eval.cases.voice_assets import audio_file


def _name(case_id: str, turn: int, names: Counter) -> str:
    # Keep the basename even for multiple sentences in the same spreadsheet round.
    stem = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", case_id).strip(" .") or "case"
    if re.match(r"^(?:con|prn|aux|nul|com[1-9]|lpt[1-9])\.", stem, re.I):
        stem = "_" + stem
    suffix = f"_{turn}.wav"
    stem = stem.encode("utf-8")[:255 - len(suffix)].decode("utf-8", errors="ignore")
    filename = stem + suffix
    key = unicodedata.normalize("NFC", filename).casefold()
    names[key] += 1
    return filename if names[key] == 1 else f"同名音频_{names[key]}/{filename}"


def _metadata(path: Path) -> dict:
    if path.is_symlink():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except (ValueError, OSError):
        return {}


def _turn(value, default: int) -> int:
    return value if type(value) is int and value > 0 else default


def _step_rounds(folder: Path, case: dict) -> dict[int, int]:
    turns = {}
    for i, row in enumerate(case.get("rounds") or [], 1):
        if isinstance(row, dict) and isinstance(row.get("utterances"), list):
            for _ in row["utterances"]:
                turns[len(turns) + 1] = _turn(row.get("round_index"), i)
    steps = case.get("steps") or []
    if not steps or any(not isinstance(s, dict) or not s.get("round_index") for s in steps):
        for i, row in enumerate(_metadata(folder / "timeline.json").get("steps") or [], 1):
            if isinstance(row, dict):
                index = _turn(row.get("index"), i)
                turns[index] = _turn(row.get("round_index"), turns.get(index, index))
    for i, step in enumerate(steps, 1):
        if isinstance(step, dict):
            turns[i] = _turn(step.get("round_index"), turns.get(i, i))
    return turns


def _step_files(folder: Path) -> dict[int, Path]:
    steps = folder / "steps"
    if steps.is_symlink() or not steps.is_dir() or steps.resolve().parent != folder:
        return {}
    files = {}
    for file in sorted(steps.iterdir()):
        match = re.fullmatch(r"step_(\d+)\.wav", file.name, re.I)
        if match and not file.is_symlink() and file.is_file() and file.stat().st_size > 0:
            index = int(match[1])
            if index > 0:
                files.setdefault(index, file)
    return files


def export_audio(cases: list[dict], root: Path, output: Path, package: Path | None = None) -> dict:
    root = root.resolve()
    names = Counter()
    missing = 0
    with ExitStack() as stack:
        # Dialogue uses the submitted question WAVs. The Agent's microphone
        # recordings also contain replies and are not input audio.
        if package is not None:
            source = stack.enter_context(ZipFile(package))
            questions = {(case.case_id, row.turn): audio_file(row, Path(".")).name.casefold()
                         for case in archive_cases(source) for row in case.rounds}
            assets = {Path(info.filename).name.casefold(): info for info in source.infolist()
                      if info.filename.lower().endswith(".wav") and info.file_size > 0}
        archive = stack.enter_context(ZipFile(output, "w", compression=ZIP_DEFLATED, compresslevel=1))
        for row in cases:
            case_id, directory = row["case_id"], row.get("run_dir")
            if not directory:
                continue
            folder = Path(directory).resolve()
            if folder == root or not folder.is_relative_to(root):
                continue
            if package is not None:
                voice = _metadata(folder / "voice.json")
                if not voice or voice.get("case_id", case_id) != case_id:
                    continue
                for i, item in enumerate(voice.get("rounds", [voice]) or [], 1):
                    if not isinstance(item, dict):
                        continue
                    turn = _turn(item.get("turn"), i)
                    entry = assets.get(questions.get((case_id, turn)))
                    if not entry:
                        missing += 1
                        continue
                    with source.open(entry) as src, archive.open(_name(case_id, turn, names), "w") as dst:
                        shutil.copyfileobj(src, dst)
                continue

            case = _metadata(folder / "case.json")
            if case.get("case_id", case_id) != case_id or case.get("input_mode") == "text":
                continue
            rounds = _step_rounds(folder, case)
            files = _step_files(folder)
            missing += len(rounds.keys() - files.keys())
            for index, wav in sorted(files.items()):
                archive.write(wav, _name(case_id, rounds.get(index, index), names))
    return {"count": sum(names.values()), "missing": missing}


if __name__ == "__main__":
    request = json.load(sys.stdin.buffer)
    try:
        print(json.dumps(export_audio(request["cases"], Path(sys.argv[1]), Path(sys.argv[2]),
                                      Path(request["package"]) if request.get("package") else None)))
    except (BadZipFile, ValueError, OSError) as exc:
        print(json.dumps({"error": "音频打包失败，请检查任务文件和可用磁盘空间。"}))
        print(exc, file=sys.stderr)
        sys.exit(1)
