"""Scan YYC airport AM voice channels to find what's transmitting right now."""
import numpy as np
from scipy.signal import welch
from rtlsdr import RtlSdr

# Common YYC frequencies (Canada Aviation Charts)
CHANNELS = {
    "Calgary Tower (E)":     118_400_000,
    "Calgary Tower (W)":     118_700_000,
    "Calgary Ground":        121_900_000,
    "Calgary Ground 2":      121_600_000,
    "Calgary Departure":     119_950_000,
    "Calgary Departure 2":   124_400_000,
    "Calgary Approach":      125_900_000,
    "Calgary Approach 2":    127_100_000,
    "Calgary ATIS":          134_200_000,
    "Edmonton Centre":       133_800_000,
    "Cdn aircraft 121.5 emerg": 121_500_000,
}
fs = 1_024_000
sdr = RtlSdr(); sdr.sample_rate = fs; sdr.gain = "auto"
results = []
for name, f in CHANNELS.items():
    sdr.center_freq = f
    _ = sdr.read_samples(256*1024)
    iq = sdr.read_samples(512*1024)
    freqs, p = welch(iq, fs=fs, return_onesided=False, nperseg=8192)
    freqs = np.fft.fftshift(freqs); p = np.fft.fftshift(p)
    mask = np.abs(freqs) < 15000
    in_ch_peak = 10*np.log10(p[mask].max()+1e-20)
    out_ch_mean = 10*np.log10(p[~mask].mean()+1e-20)
    snr = in_ch_peak - out_ch_mean
    results.append((snr, f, name))
sdr.close()
results.sort(reverse=True)
print("Sorted by SNR (descending):")
for snr, f, name in results:
    flag = " <-- HOT" if snr > 15 else (" <- maybe" if snr > 8 else "")
    print(f"  {f/1e6:7.3f} MHz  SNR={snr:+6.1f} dB  {name}{flag}")
