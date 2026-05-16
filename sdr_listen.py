"""sdr_listen.py — capture from SDR, demodulate, transcribe with Whisper.

Usage:
    python sdr_listen.py <freq> <duration_sec> <mode> [--out NAME] [--no-vad] [--keep-wav]

    freq:         e.g. 100.9M, 162425000, 134.2M
    duration_sec: capture window in seconds
    mode:         wbfm | nfm | am
    --out NAME:   base name for output files (default: capture_<freq>_<mode>)
    --no-vad:     disable Whisper VAD filter (try this if VAD rejects valid audio)
    --keep-wav:   keep the WAV file after transcription (default: deleted)

Hardware: RTL-SDR / NESDR series (uses pyrtlsdr).
Whisper:  large-v3 via faster-whisper on CUDA if available.
"""
from __future__ import annotations
import argparse, os, sys, time, wave
from pathlib import Path

import numpy as np
from scipy.signal import decimate, firwin, lfilter as _lfilter
from rtlsdr import RtlSdr

HERE = Path(__file__).resolve().parent
DEFAULT_OUT_DIR = HERE / "captures"
DEFAULT_OUT_DIR.mkdir(exist_ok=True)

WHISPER_PY = r"D:\Dev\Projects\CallTranscriber\venv\Scripts\python.exe"


# ── Frequency parsing ─────────────────────────────────────────────────────────
def parse_freq(s: str) -> int:
    s = s.strip().lower()
    mul = 1
    if s.endswith("m"):
        mul = 1_000_000; s = s[:-1]
    elif s.endswith("k"):
        mul = 1_000; s = s[:-1]
    elif s.endswith("g"):
        mul = 1_000_000_000; s = s[:-1]
    return int(float(s) * mul)


# ── Capture (chunked) ─────────────────────────────────────────────────────────
def capture_iq(freq_hz: int, duration_s: float, fs: int = 1_024_000,
               tune_offset: int = 200_000) -> np.ndarray:
    """Chunked capture with DC-spike avoidance via off-center tune + digital mix."""
    sdr = RtlSdr()
    sdr.sample_rate = fs
    sdr.center_freq = freq_hz - tune_offset
    sdr.gain = "auto"

    total = int(fs * duration_s)
    parts, got = [], 0
    chunk = 256 * 1024
    t0 = time.time()
    while got < total:
        n_this = min(chunk, total - got)
        parts.append(sdr.read_samples(n_this))
        got += n_this
    sdr.close()
    iq = np.concatenate(parts)
    print(f"  capture: {len(iq):,} samples in {time.time()-t0:.1f}s (tuned to {(freq_hz-tune_offset)/1e6:.3f} MHz)")
    # Digital mixer back to baseband
    t = np.arange(len(iq)) / fs
    iq = iq * np.exp(-1j * 2 * np.pi * tune_offset * t)
    return iq


# ── Demodulators ──────────────────────────────────────────────────────────────
def demod_wbfm(iq: np.ndarray, fs: int) -> np.ndarray:
    """Wide FM (broadcast) demod with 75µs de-emphasis."""
    audio_fs = 16000
    phase = np.unwrap(np.angle(iq))
    demod = np.diff(phase)
    demod = np.concatenate([demod, demod[-1:]])
    stage1 = decimate(demod, 4, ftype="fir", zero_phase=True)
    audio = decimate(stage1, 16, ftype="fir", zero_phase=True)
    # 75µs de-emphasis (NA)
    tau = 75e-6
    dt = 1.0 / audio_fs
    alpha = dt / (tau + dt)
    audio = _lfilter([alpha], [1, -(1 - alpha)], audio)
    return audio


def demod_nfm(iq: np.ndarray, fs: int) -> np.ndarray:
    """Narrow FM (voice channels) with channel-filtered IQ."""
    taps = firwin(127, 8000.0, fs=fs)
    iq_real = _lfilter(taps, 1.0, iq.real)
    iq_imag = _lfilter(taps, 1.0, iq.imag)
    iq_filt = iq_real + 1j * iq_imag
    iq_dec = iq_filt[::32]  # 32 kHz IQ
    demod = np.angle(iq_dec[1:] * np.conj(iq_dec[:-1]))
    return decimate(demod, 2, ftype="fir", zero_phase=True)


def demod_am(iq: np.ndarray, fs: int) -> np.ndarray:
    """AM (aviation, shortwave) via envelope detection on channel-filtered IQ."""
    taps = firwin(127, 6000.0, fs=fs)
    iq_real = _lfilter(taps, 1.0, iq.real)
    iq_imag = _lfilter(taps, 1.0, iq.imag)
    iq_filt = iq_real + 1j * iq_imag
    iq_dec = iq_filt[::32]
    audio = np.abs(iq_dec)
    audio = audio - np.mean(audio)
    return decimate(audio, 2, ftype="fir", zero_phase=True)


DEMODS = {"wbfm": demod_wbfm, "nfm": demod_nfm, "am": demod_am}


# ── WAV writer ────────────────────────────────────────────────────────────────
def write_wav(audio: np.ndarray, path: Path, sr: int = 16000) -> None:
    audio = audio - np.mean(audio)
    peak = float(np.max(np.abs(audio))) or 1.0
    audio_i16 = (audio * (0.8 * 32767.0 / peak)).astype(np.int16)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(sr)
        w.writeframes(audio_i16.tobytes())


# ── Whisper (subprocess: CallTranscriber venv has CUDA torch + faster-whisper) ─
def transcribe(wav_path: Path, no_vad: bool = False) -> str:
    """Run Whisper large-v3 on a WAV via the CallTranscriber venv. Returns transcript text."""
    import subprocess
    script = r"""
import sys, os
from faster_whisper import WhisperModel
import torch
device = 'cuda' if torch.cuda.is_available() else 'cpu'
compute_type = 'float16' if device == 'cuda' else 'int8'
model = WhisperModel('large-v3', device=device, compute_type=compute_type)
vad = sys.argv[2] != '--no-vad'
segments, info = model.transcribe(sys.argv[1], language='en', vad_filter=vad, beam_size=5)
for s in segments:
    print(f'[{s.start:6.2f}-{s.end:6.2f}] {s.text.strip()}')
"""
    args = [WHISPER_PY, "-c", script, str(wav_path), "--no-vad" if no_vad else "--vad"]
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    proc = subprocess.run(args, env=env, capture_output=True, text=True, timeout=300)
    if proc.returncode != 0:
        print("[whisper stderr]", proc.stderr[-500:])
    return proc.stdout.strip()


# ── Main ──────────────────────────────────────────────────────────────────────
def main():
    p = argparse.ArgumentParser()
    p.add_argument("freq", help="e.g. 100.9M, 162425000, 134.2M")
    p.add_argument("duration", type=float)
    p.add_argument("mode", choices=list(DEMODS))
    p.add_argument("--out", default=None)
    p.add_argument("--no-vad", action="store_true")
    p.add_argument("--keep-wav", action="store_true")
    args = p.parse_args()

    freq_hz = parse_freq(args.freq)
    stem = args.out or f"capture_{int(freq_hz/1000)}kHz_{args.mode}"
    wav_path = DEFAULT_OUT_DIR / f"{stem}.wav"

    print(f">> SDR LISTEN  {freq_hz/1e6:.3f} MHz / {args.mode} / {args.duration:.0f}s")
    iq = capture_iq(freq_hz, args.duration)
    audio = DEMODS[args.mode](iq, fs=1_024_000)
    write_wav(audio, wav_path)
    rms_float = float(np.sqrt(np.mean(audio.astype(np.float64) ** 2)))
    print(f"  wav: {wav_path}  (audio rms={rms_float:.4f})")

    print(">> WHISPER large-v3 transcribing...")
    text = transcribe(wav_path, no_vad=args.no_vad)
    if text:
        print("-" * 60)
        print(text)
        print("-" * 60)
    else:
        print("  (no transcript -- try --no-vad, or the signal isn't speech right now)")

    transcript_path = DEFAULT_OUT_DIR / f"{stem}.txt"
    transcript_path.write_text(text or "", encoding="utf-8")
    print(f"  transcript: {transcript_path}")

    if not args.keep_wav:
        wav_path.unlink()
        print(f"  (wav deleted; pass --keep-wav to keep)")


if __name__ == "__main__":
    main()
