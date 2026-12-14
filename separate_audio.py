"""Split a clip's sound into voice and background (music + effects) with Demucs.

Runs in its own environment (SEPARATOR_PYTHON in .env, on drive D: because PyTorch is
large):  <separator python> separate_audio.py INPUT.wav OUT_DIR
Writes OUT_DIR/vocals.wav and OUT_DIR/background.wav (44.1 kHz stereo).
"""

import sys
from pathlib import Path

import numpy as np
import soundfile as sf
import torch
from demucs.apply import apply_model
from demucs.pretrained import get_model


def main() -> None:
    source, out_dir = Path(sys.argv[1]), Path(sys.argv[2])
    out_dir.mkdir(parents=True, exist_ok=True)
    torch.set_num_threads(max(1, (torch.get_num_threads() or 2)))
    model = get_model("htdemucs")
    model.eval()
    audio, rate = sf.read(str(source), dtype="float32", always_2d=True)
    if rate != model.samplerate:
        raise SystemExit(f"Expected {model.samplerate} Hz input, got {rate}")
    wav = torch.from_numpy(audio.T.copy())
    if wav.shape[0] == 1:
        wav = wav.repeat(2, 1)
    ref = wav.mean(0)
    mean, std = ref.mean(), ref.std() + 1e-8
    with torch.no_grad():
        stems = apply_model(model, ((wav - mean) / std)[None], device="cpu", split=True, overlap=0.25)[0]
    stems = stems * std + mean
    names = list(model.sources)
    vocals = stems[names.index("vocals")]
    background = sum(stems[i] for i, name in enumerate(names) if name != "vocals")
    sf.write(str(out_dir / "vocals.wav"), vocals.T.numpy(), model.samplerate)
    sf.write(str(out_dir / "background.wav"), np.asarray(background.T.numpy()), model.samplerate)


if __name__ == "__main__":
    main()
