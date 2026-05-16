"""Diagnose what's at a frequency: is there a carrier? Modulation? Voice-like spectrum?"""
import sys
import numpy as np
from scipy.signal import welch
from rtlsdr import RtlSdr

freq_hz = float(sys.argv[1])
fs = 1_024_000
sdr = RtlSdr(); sdr.sample_rate = fs; sdr.center_freq = freq_hz; sdr.gain = "auto"
# 3 second snapshot, chunked
parts = []; need = fs * 3
while sum(len(p) for p in parts) < need:
    parts.append(sdr.read_samples(256*1024))
sdr.close()
iq = np.concatenate(parts)[:need]

# IQ power spectrum (centered on tune freq)
f, p = welch(iq, fs=fs, return_onesided=False, nperseg=8192)
f = np.fft.fftshift(f); p = np.fft.fftshift(p)
# Peak in the channel (±15 kHz from center)
mask = np.abs(f) < 15000
p_chan = p[mask]; f_chan = f[mask]
print(f"Tune freq: {freq_hz/1e6:.3f} MHz")
print(f"In-channel (±15 kHz) peak power: {10*np.log10(p_chan.max()+1e-20):.1f} dBFS")
print(f"In-channel power vs out-of-band: ratio {p_chan.mean()/p.mean():.1f}")
# Where is the peak relative to tune freq?
idx = np.argmax(p_chan)
print(f"Peak offset from center: {f_chan[idx]:+.0f} Hz (negative = below tune freq)")

# Demod a brief sample (with channel filter), check audio variance over time
from scipy.signal import firwin, lfilter
taps = firwin(127, 8000.0, fs=fs)
iq_lp = lfilter(taps, 1.0, iq.real) + 1j*lfilter(taps, 1.0, iq.imag)
iq_dec = iq_lp[::32]
demod = np.angle(iq_dec[1:] * np.conj(iq_dec[:-1]))
# Variance over 100ms windows
audio_fs = fs/32
win = int(audio_fs * 0.1)
var = np.array([np.var(demod[i:i+win]) for i in range(0, len(demod)-win, win)])
print(f"Demod audio variance over 100ms windows: min={var.min():.6f}, max={var.max():.6f}, std={var.std():.6f}")
print(f"  (low std = constant audio, high std = varying/voice)")
# Spectral content of demod
freqs, psd = welch(demod, fs=audio_fs, nperseg=2048)
# Top peaks (skip DC)
order = np.argsort(psd)[::-1]
print("Top 5 demod-audio spectral peaks:")
for i in order[:5]:
    print(f"  {freqs[i]:7.1f} Hz : {10*np.log10(psd[i]+1e-20):+.1f} dB")
