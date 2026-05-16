"""Capture and WFM-demodulate using pyrtlsdr (chunked reads) + numpy/scipy.

Outputs 16 kHz mono 16-bit WAV.
"""
import sys, wave, time
import numpy as np
from scipy.signal import decimate, lfilter
from rtlsdr import RtlSdr

freq_hz = float(sys.argv[1])
duration_s = float(sys.argv[2])
out_wav = sys.argv[3]
mode = sys.argv[4] if len(sys.argv) > 4 else "wbfm"  # wbfm | nfm

# Capture (tune OFF-center to dodge RTL-SDR DC spike, then digitally mix back)
fs = 1_024_000
chunk = 256 * 1024
tune_offset = 200_000  # Hz; signal of interest will land at +offset from baseband

sdr = RtlSdr()
sdr.sample_rate = fs
sdr.center_freq = freq_hz - tune_offset  # so target signal is at +200 kHz in IQ
sdr.gain = "auto"

total = int(fs * duration_s)
print(f"Capturing {duration_s}s @ {freq_hz/1e6:.3f} MHz (tuned to {(freq_hz-tune_offset)/1e6:.3f} for DC-spike avoidance)")
t0 = time.time()
parts = []
got = 0
while got < total:
    n_this = min(chunk, total - got)
    parts.append(sdr.read_samples(n_this))
    got += n_this
sdr.close()
iq = np.concatenate(parts)
print(f"Capture: {len(iq)} samples in {time.time()-t0:.1f}s")

# Digital mixer: shift target signal from +200 kHz back to DC
t = np.arange(len(iq)) / fs
iq = iq * np.exp(-1j * 2 * np.pi * tune_offset * t)

audio_fs_target = 16000

if mode == "wbfm":
    # WFM ~200 kHz BW. Demod first, then decimate.
    phase = np.unwrap(np.angle(iq))
    demod = np.diff(phase)
    demod = np.concatenate([demod, demod[-1:]])
    stage1 = decimate(demod, 4, ftype="fir", zero_phase=True)
    audio = decimate(stage1, 16, ftype="fir", zero_phase=True)
    # 75µs de-emphasis
    tau = 75e-6
    dt = 1.0 / audio_fs_target
    alpha = dt / (tau + dt)
    audio = lfilter([alpha], [1, -(1 - alpha)], audio)
elif mode == "nfm":
    # Narrow ~12.5 kHz channel: channel-filter IQ BEFORE demod
    from scipy.signal import firwin, lfilter as _lfilter
    taps = firwin(127, 8000.0, fs=fs)
    iq_real = _lfilter(taps, 1.0, iq.real)
    iq_imag = _lfilter(taps, 1.0, iq.imag)
    iq_filt = iq_real + 1j * iq_imag
    iq_dec = iq_filt[::32]  # 32 kHz
    demod = np.angle(iq_dec[1:] * np.conj(iq_dec[:-1]))
    audio = decimate(demod, 2, ftype="fir", zero_phase=True)
elif mode == "am":
    # AM aviation voice ~6 kHz channel: filter, then envelope detect
    from scipy.signal import firwin, lfilter as _lfilter
    taps = firwin(127, 6000.0, fs=fs)
    iq_real = _lfilter(taps, 1.0, iq.real)
    iq_imag = _lfilter(taps, 1.0, iq.imag)
    iq_filt = iq_real + 1j * iq_imag
    iq_dec = iq_filt[::32]  # 32 kHz
    audio = np.abs(iq_dec)
    audio = audio - np.mean(audio)
    audio = decimate(audio, 2, ftype="fir", zero_phase=True)
else:
    raise ValueError(f"unknown mode {mode}; use wbfm|nfm|am")

# Normalize
audio = audio - np.mean(audio)
peak = np.max(np.abs(audio))
if peak > 0:
    audio = audio * (0.8 * 32767.0 / peak)
audio_i16 = audio.astype(np.int16)

with wave.open(out_wav, "wb") as w:
    w.setnchannels(1); w.setsampwidth(2); w.setframerate(audio_fs_target)
    w.writeframes(audio_i16.tobytes())

print(f"Wrote {out_wav}: {len(audio_i16)} samples = {len(audio_i16)/audio_fs_target:.1f}s @ {audio_fs_target} Hz")
print(f"Audio stats: rms={np.sqrt(np.mean(audio.astype(np.float32)**2)):.0f}, peak={np.max(np.abs(audio_i16))}")
