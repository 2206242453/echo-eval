"""Extract only dedicated VoxTest references needed by one S50 dialogue manifest."""
import argparse
import os
import tempfile
import wave
from pathlib import Path
from zipfile import ZipFile

from echo_eval.cases.cloud_voice_dataset import archive_cases
from echo_eval.runner.voiceprint import FRAMES, samples, speaker


def normalize(source):
    with wave.open(source, "rb") as wav:
        rate, channels = wav.getframerate(), wav.getnchannels()
        if rate not in (16000, 24000, 48000) or channels not in (1, 2) or wav.getsampwidth() != 2:
            raise ValueError("参考录音须为 16/24/48 kHz、单声道或双声道、16 bit PCM")
        frames = min(wav.getnframes(), rate * 11)
        data = wav.readframes(frames)
    if len(data) != frames * channels * 2 or frames < 8 * rate:
        raise ValueError("参考录音不足 8 秒或数据不完整")
    if (rate, channels) != (16000, 1):
        import numpy as np
        import soxr
        audio = np.frombuffer(data, dtype="<i2").reshape(-1, channels).mean(axis=1)
        if rate != 16000:
            audio = soxr.resample(audio, rate, 16000)
        data = np.clip(np.rint(audio), -32768, 32767).astype("<i2").tobytes()
    return data[:FRAMES * 2]


def export(dataset, source, target):
    with ZipFile(dataset) as package:
        cases = archive_cases(package)
    target = Path(target)
    target.mkdir(parents=True, exist_ok=True, mode=0o700)
    with ZipFile(source) as z, tempfile.TemporaryDirectory(dir=target) as tmp:
        ready = Path(tmp)
        for name in dict.fromkeys(map(speaker, cases)):
            expected = {f"voiceprints/{name}.wav", f"voiceprints/{name}_orig_v1.wav"}
            matches = [f for f in z.infolist() if f.filename in expected]
            if len(matches) != 1 or matches[0].file_size > 32 * 1024 * 1024:
                raise ValueError(f"{name} 的专用参考音缺失、重名或过大")
            with z.open(matches[0]) as f:
                data = normalize(f)
            path = ready / (name + ".wav")
            with path.open("xb") as raw, wave.open(raw, "wb") as w:
                w.setparams((1, 2, 16000, 0, "NONE", ""))
                w.writeframes(data)
            path.chmod(0o600)
        profiles = samples(cases, ready)
        for path in ready.iterdir():
            dest = target / path.name
            if dest.is_symlink() or (dest.exists() and dest.read_bytes() != path.read_bytes()):
                raise ValueError(f"{path.name} 已有不同参考音，请核对后再导入")
        for path in ready.iterdir():
            dest = target / path.name
            if not dest.exists():
                os.link(path, dest)
    return len(profiles)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dataset", type=Path, help="S50 测试集 ZIP")
    parser.add_argument("source", type=Path, help="含 voiceprints/ 的原始 ZIP")
    parser.add_argument("target", type=Path, help="现场 Agent 的 artifacts/voiceprints 目录")
    args = parser.parse_args()
    print("已核对专用参考音人数", export(args.dataset, args.source, args.target))
