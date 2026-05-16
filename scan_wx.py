"""Scan all 7 Canadian Weatheradio channels, report which is alive."""
import numpy as np
from scipy.signal import welch
from rtlsdr import RtlSdr

CHANNELS_HZ = [162_400_000, 162_425_000, 162_450_000, 162_475_000,
               162_500_000, 162_525_000, 162_550_000]
fs = 1_024_000
sdr = RtlSdr(); sdr.sample_rate = fs; sdr.gain = "auto"
for f in CHANNELS_HZ:
    sdr.center_freq = f
    _ = sdr.read_samples(256*1024)  # flush after retune
    iq = sdr.read_samples(512*1024)
    # power in ±15 kHz of center vs full band
    freqs, p = welch(iq, fs=fs, return_onesided=False, nperseg=8192)
    freqs = np.fft.fftshift(freqs); p = np.fft.fftshift(p)
    mask = np.abs(freqs) < 15000
    in_ch_peak = 10*np.log10(p[mask].max()+1e-20)
    in_ch_mean = 10*np.log10(p[mask].mean()+1e-20)
    out_ch_mean = 10*np.log10(p[~mask].mean()+1e-20)
    snr = in_ch_peak - out_ch_mean
    flag = " <-- HOT" if snr > 10 else ""
    print(f"{f/1e6:7.3f} MHz: in-ch peak={in_ch_peak:6.1f} dBFS  noise={out_ch_mean:6.1f} dBFS  SNR={snr:+5.1f} dB{flag}")
sdr.close()
