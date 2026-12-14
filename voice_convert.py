"""Give each Hindi line the original character's voice with OpenVoice V2 (MIT licence).

Runs in the separator environment on D: (SEPARATOR_PYTHON):
    <separator python> voice_convert.py jobs.json
jobs.json: {"jobs": [{"src": hindi_line.wav, "refs": [original_line.wav, ...], "out": out.wav}]}
Only the tone-colour converter is loaded (no text-to-speech part), so OpenVoice's
many language packages are not needed.
"""

import json
import os
import sys
import types
from pathlib import Path

OPENVOICE = Path(os.environ.get("OPENVOICE_DIR", "D:/reel-automation/OpenVoice"))
CHECKPOINT = Path(os.environ.get("OPENVOICE_CKPT", "D:/reel-automation/openvoice-ckpt/converter"))
sys.path.insert(0, str(OPENVOICE))
# api.py imports the text front-end for its TTS class; the converter never uses it.
_text = types.ModuleType("openvoice.text")
_text.text_to_sequence = None
sys.modules["openvoice.text"] = _text
# No audio watermark: a stand-in "wavmark" whose model is None makes the converter skip it.
_wavmark = types.ModuleType("wavmark")
_wavmark.load_model = lambda: types.SimpleNamespace(to=lambda device: None)
sys.modules["wavmark"] = _wavmark

import torch  # noqa: E402
from openvoice.api import ToneColorConverter  # noqa: E402


def main() -> None:
    jobs = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))["jobs"]
    converter = ToneColorConverter(str(CHECKPOINT / "config.json"), device="cpu")
    converter.load_ckpt(str(CHECKPOINT / "checkpoint.pth"))
    targets: dict[str, torch.Tensor] = {}
    for job in jobs:
        key = "|".join(job["refs"])
        if key not in targets:
            targets[key] = converter.extract_se(job["refs"])
        source_se = converter.extract_se([job["src"]])
        converter.convert(audio_src_path=job["src"], src_se=source_se, tgt_se=targets[key],
                          output_path=job["out"], tau=float(job.get("tau", 0.3)))
        print("converted", Path(job["out"]).name, flush=True)


if __name__ == "__main__":
    main()
