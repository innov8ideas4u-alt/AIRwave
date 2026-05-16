"""Wrap rtl_fm raw PCM as WAV, then transcribe with faster-whisper on GPU."""
import sys
import wave
from pathlib import Path

args = [a for a in sys.argv[1:] if not a.startswith("--")]
in_path = Path(args[0])
sample_rate = int(args[1]) if len(args) > 1 else 16000

# If we got a .wav directly, use it; otherwise wrap a raw PCM file as WAV
if in_path.suffix.lower() == ".wav":
    wav_path = in_path
else:
    wav_path = in_path.with_suffix(".wav")
    data = in_path.read_bytes()
    with wave.open(str(wav_path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sample_rate)
        w.writeframes(data)
print(f"WAV: {wav_path} ({wav_path.stat().st_size:,} bytes)")

from faster_whisper import WhisperModel
import torch
device = "cuda" if torch.cuda.is_available() else "cpu"
compute_type = "float16" if device == "cuda" else "int8"
print(f"Loading large-v3 on {device} ({compute_type})...")
model = WhisperModel("large-v3", device=device, compute_type=compute_type)
print("Transcribing...")
vad = "--no-vad" not in sys.argv
segments, info = model.transcribe(str(wav_path), language="en", vad_filter=vad, beam_size=5)
print(f"Detected language: {info.language} (prob {info.language_probability:.2f})")
print("-" * 60)
full = []
for seg in segments:
    line = f"[{seg.start:6.2f} - {seg.end:6.2f}]  {seg.text.strip()}"
    print(line)
    full.append(seg.text.strip())
print("-" * 60)
print("FULL:", " ".join(full))
