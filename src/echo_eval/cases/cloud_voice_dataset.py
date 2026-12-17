"""Validate an uploaded voice package with the same parser used for capture."""
import json
import sys
from io import TextIOWrapper
from zipfile import ZipFile
from pathlib import Path
from tempfile import TemporaryDirectory

from echo_eval.cases.dialogue_cases import load_dialogue_cases, load_dialogue_csv
from echo_eval.cases.voice_archive import MAX_BYTES, unpack
from echo_eval.cases.voice_assets import validate_assets


def archive_cases(archive: ZipFile):
    """Read the manifest of the validated task snapshot without extracting its WAVs."""
    entries = [f for f in archive.infolist() if Path(f.filename).name.casefold() == "cases.csv"]
    if len(entries) != 1 or entries[0].file_size > MAX_BYTES:
        raise ValueError("语音数据集需要唯一有效的 cases.csv")
    with archive.open(entries[0]) as data, TextIOWrapper(data, encoding="utf-8-sig", newline="") as csv_file:
        return load_dialogue_csv(csv_file, entries[0].filename)


def case_ids(package, selection=""):
    with ZipFile(package) as archive:
        cases = archive_cases(archive)
    wanted = {s.strip() for s in selection.split(",") if s.strip()}
    return [case.case_id for case in cases if not wanted or case.case_id in wanted]


def prepare(package, dest):
    count = unpack(package, dest)
    cases = load_dialogue_cases(dest / "dataset.csv")
    assets = validate_assets(cases, dest / "audio")
    if len(assets) != count:
        raise ValueError("存在未被用例引用的 WAV 文件")
    return dict(caseCount=len(cases), roundCount=sum(len(c.rounds) for c in cases), audioCount=count)


if __name__ == "__main__":
    with TemporaryDirectory() as tmp:
        print(json.dumps(prepare(Path(sys.argv[1]), Path(tmp))))
