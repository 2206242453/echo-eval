"""Run from the VoxTest environment. Export a new package without changing its DB."""
import argparse
import csv
import hashlib
import io
import sqlite3
import tempfile
import wave
import zipfile
from pathlib import Path


def export(root, set_id, target):
    from voxtest.auto_alignment import AlignmentWorker

    if len(set_id) != 32 or not all(c in "0123456789abcdef" for c in set_id):
        raise ValueError("用例集 ID 无效")
    with sqlite3.connect((root/"tasks.sqlite3").resolve().as_uri()+"?mode=ro", uri=True) as db:
        db.row_factory = sqlite3.Row
        info = db.execute("SELECT * FROM case_sets WHERE id=? AND deleted_at IS NULL", (set_id,)).fetchone()
        rows = list(db.execute("SELECT * FROM case_rows WHERE set_id=? ORDER BY sheet_row", (set_id,)))
    if not info or not rows or info["case_count"] != len(rows) or not info["language"].startswith("zh"):
        raise ValueError("请选择完整中文用例集")
    manifest = io.StringIO()
    writer = csv.writer(manifest)
    writer.writerow(["id","turn","audio_path","expected_text","language","speechOnsetMs","speechOffsetMs",
                     "speechAnnotationMethod","expected_answer","reference_voice","source_audio_path","audio_sha256"])
    with tempfile.TemporaryDirectory(dir=target.parent) as folder:
        tmp = Path(folder)
        archive = tmp / "dialogue.zip"
        aligned = _write(root, set_id, manifest, writer, rows, info, tmp, archive, AlignmentWorker)
        target.hardlink_to(archive)
    print(f"{len(set(r['case_id'] for r in rows))} cases, {len(rows)} turns, Qwen reused {len(rows)-aligned}, computed {aligned}")


def _write(root, set_id, manifest, writer, rows, info, tmp, target, worker_type):
    seen = set()
    aligned = 0
    with worker_type() as worker, \
            zipfile.ZipFile(root/"case-files"/(set_id+".zip")) as source, \
            zipfile.ZipFile(target,"x",zipfile.ZIP_DEFLATED) as dest:
        for row in rows:
            key = row["case_id"], row["turn_number"]
            if key in seen or not row["reference_text"] or not row["transcript_reliable"]:
                raise ValueError(f"重复轮次或无可靠台词 {key}")
            seen.add(key)
            audio = source.read(row["audio_path"])
            with wave.open(io.BytesIO(audio)) as w:
                duration = w.getnframes()*1000/w.getframerate()
            start, end = row["speech_onset_ms"], row["speech_offset_ms"]
            if (row["speech_annotation_method"] != "qwen_forced_aligner" or not
                    (start is not None and end is not None and 0 <= start < end <= duration)):
                path = Path(tmp)/"input.wav"
                path.write_bytes(audio)
                start, end = worker.align(path, row["reference_text"], info["language"])
                aligned += 1
            if not (0 <= start < end <= duration):
                raise ValueError(f"标注越界 {key}")
            name = f"ZH_{len(seen):05d}.wav"
            dest.writestr(name,audio)
            writer.writerow([*key,name,row["reference_text"],info["language"],start,end,"qwen_forced_aligner",
                             row["expected_answer"],row["speaker_id"],row["audio_path"],hashlib.sha256(audio).hexdigest()])
        dest.writestr("cases.csv",manifest.getvalue().encode("utf-8-sig"))
    return aligned


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root",type=Path,help="VoxTest var directory")
    parser.add_argument("set_id")
    parser.add_argument("target",type=Path)
    args = parser.parse_args()
    export(args.root,args.set_id,args.target)
