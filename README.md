# AIRwave

> *"Tonight's RF landscape is quiet, with only a few meters and a weather sensor keeping the airwaves alive. The Oregon-THGR810 thermometer reports a frigid -25°C outside, but its battery is critically low—its final whispers may be fading."*
> — AIRwave, narrating live RF data from a $30 SDR via a local LLM

**An edge-AI radio toolkit: listen to the wireless world around you, identify every device, and let an LLM narrate what's happening in plain English.**

Capture from an RTL-SDR, demodulate, transcribe voice with Whisper, decode smart meters / TPMS / weather sensors with rtl_433, then feed it all to a local LLM (Ollama) for a vivid plain-English narrative. Or query any of the 11 specialized tools individually — security audit, vacancy detection, anomaly alerting, queryable RF history, and more.

```powershell
python sdr_listen.py 100.9M 30 wbfm        # FM broadcast -> transcript
python sdr_listen.py 162.425M 30 nfm       # NFM voice (weatheradio, public safety, business)
python sdr_listen.py 134.2M 30 am          # Aviation AM (ATIS, tower)
```

Tested against a **Nooelec NESDR SMArt v5** (RTL2832U + R820T/2 tuner) on Windows, but should work on any librtlsdr-compatible dongle. Transcription uses [faster-whisper](https://github.com/SYSTRAN/faster-whisper) `large-v3` on CUDA (offloaded to a separate venv to avoid CUDA/CPU torch conflicts in the SDR venv — see `requirements.txt`).

The 11 tools (all stdlib-only, all consuming the same `rtl_433` JSONL format):
- **`narrate.py`** — the AIRwave narrator. Feed SDR scan data to a local LLM (Ollama), get a plain-English paragraph describing what's happening on the air. Supports one-shot or `--watch` continuous mode with memory of prior narrations.
- `walkthrough.py` — "walk through any room with the SDR, get a wireless device inventory" — markdown report with device labels, purposes, anomaly flags
- `vacancy.py` — analyze 1-2 scan logs to classify smart meters as ACTIVE / SILENT / RARE (vacancy detection via consumption deltas)
- `census.py` — 60-second neighborhood demographic summary: "~N units, M cars, K weather sensors" — fastest demo
- `rf_audit.py` — RF security audit: per-device LOW/MEDIUM/HIGH/CRITICAL risk rating with reasons + remediation hints, executive summary, optional approved-device list
- `anomaly.py` — baseline + alert: snapshot a "normal" period as a baseline, then alert on NEW devices, MISSING devices, or anomalous behavior in subsequent scans
- `timemachine.py` — continuous record + queryable replay. "What was on the air at 3pm last Tuesday?" Records to rolling per-hour JSONL files, queries by time / model / id with --summary mode
- `ism_scan.py` — scan the 315/433/915 MHz ISM bands for smart meters, weather stations, TPMS, doorbells, garage openers, any 433/915 MHz IoT device in your neighborhood. Wraps `rtl_433` with hopping + pretty summary + JSONL log.
- `find_chatter.py` — sweep 24 likely voice frequencies (2m/70cm ham, MURS, railroad, UHF business, FRS/GMRS) and rank by voice-activity score
- `scan_aviation.py`, `scan_wx.py` — sweep multiple known frequencies, rank by in-channel SNR
- `diagnose_channel.py` — inspect a single frequency: is there a carrier? modulation? voice-shaped audio?
- `patches/aetherlink-find-binary-windows.patch` — fix for [AetherLink-SDR-MCP](https://github.com/N-Erickson/AetherLink-SDR-MCP) so its `find_binary()` resolves `dump1090.exe` / `rtl_433.exe` on Windows when launched via Claude Code MCP

### The narrator (`narrate.py`) — the marquee demo

Capture-and-narrate in one command: runs an ISM scan, aggregates everything detected into a structured state JSON, asks a local LLM to narrate the environment in plain English. **Fully edge / no cloud required** (Ollama on a local host).

```powershell
python narrate.py                                  # 2-min scan + narrate
python narrate.py --duration 300                   # 5-min scan
python narrate.py --input captures/ism_x.jsonl     # skip scan, narrate existing log
python narrate.py --model qwen2.5:14b-instruct     # different LLM
python narrate.py --location "Apt 3B, downtown"    # geographic context
```

Real example output (qwen3:14b, 15-min capture):

> *"Tonight's RF landscape is quiet, with only a few meters and a weather sensor keeping the airwaves alive. The Oregon-THGR810 thermometer reports a frigid -25°C outside, but its battery is critically low—its final whispers may be fading. Water and gas meters hum steadily, their readings unchanged since last week, while three other weather sensors remain silent, their signals too faint to decode. No cars, no remotes, just the slow pulse of utility infrastructure and a frostbitten sensor holding on."*

Requires Ollama running locally with a chat model (e.g., `ollama pull qwen3:14b`).

### Smart-meter / IoT scanning (`ism_scan.py`)

Walking proof: from a basement suite in SE Calgary, a 5-minute scan caught **two unencrypted Itron SCM+ smart meters** broadcasting on 915 MHz — water and gas consumption readings transmitted in the clear, no authentication. See `captures/sample_ism_detections.jsonl` (redacted) for the packet format.

```powershell
python ism_scan.py                     # 5-min hop across 315/433/915 MHz
python ism_scan.py --duration 3600     # 1-hour log
python ism_scan.py --duration 0        # run until Ctrl-C
python ism_scan.py --bands 433 915     # only specific bands
python ism_scan.py --raw               # print every packet (not summary)
```

This is **legal** to receive in Canada/US — it's broadcast on a public ISM band — but the data can identify when specific properties are occupied / active. The included gitignore excludes raw JSONL captures by default so you don't accidentally publish your neighbors' usage patterns.

Requires `rtl_433.exe` installed. See https://github.com/merbanan/rtl_433.

## Install

```powershell
git clone git@github.com:innov8ideas4u-alt/AIRwave.git
cd AIRwave
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

For transcription you need a *second* Python environment with `torch` (CUDA) + `faster-whisper`. The `WHISPER_PY` constant near the top of `sdr_listen.py` points to that environment's interpreter — edit it for your setup. (Reason for the split: torch-cu128 is ~3 GB and overlapping numpy pins with rtl-ml caused conflicts.)

You'll also need [Zadig](https://zadig.akeo.ie/) to replace the default Windows RTL2832U driver with WinUSB.

## What works, what doesn't

- **Works:** WBFM (broadcast), demonstrated end-to-end with real lyric capture from 100.9 MHz.
- **Mostly works:** NFM (narrow voice). Captures clean audio when the channel is actually broadcasting; many NFM channels are bursty or now digital/encrypted.
- **Demod present but not battle-tested:** AM. Aviation ATIS can produce noise-shaped output during between-loop silences. Needs more validation; PRs welcome.

## Earlier history (the personal workspace this grew out of)

The rest of this README documents the development context, kept in case it helps someone else troubleshoot. The original workspace also held two cloned third-party repos (`aetherlink/` and `rtl-ml/`) that are **not** included in this repo — install them separately if you want them.

---

## What's installed

- **`aetherlink/`** — [AetherLink-SDR-MCP](https://github.com/N-Erickson/AetherLink-SDR-MCP) v0.1.3. 26 MCP tools (sdr_*, aviation_*, pager_*, marine_*, satellite_*, spectrum_*, recording_*, audio_*, ism_*). Editable install. HackRF extras skipped (no hardware yet).
- **`rtl-ml/`** — [TrevTron/rtl-ml](https://github.com/TrevTron/rtl-ml). 96.9% accurate Random Forest classifier across 7 signal types (FM, NOAA wx, APRS, ISM, FRS/GMRS, pager, noise). Pretrained model at `rtl-ml/models/rtl_classifier_validated.pkl`.
- **`.venv/`** — Python 3.13. numpy 1.26 (pinned <2 for rtl-ml). Bundled librtlsdr via `pyrtlsdrlib` (avoids the Windows DLL-search-path break in Python 3.8+).
- **`.mcp.json`** — Claude Code MCP config wiring AetherLink as project-scoped server. Includes `D:\Tools\dump1090-prebuilt\...`, `D:\Tools\rtl_433`, and `D:\Tools\rtl-sdr\x64` on PATH so AetherLink's subprocess decoders find their binaries.

## Quick smoke tests

```powershell
# Activate venv
.\.venv\Scripts\Activate.ps1

# pyrtlsdr round-trip (reads 8K IQ samples @ 100 MHz)
python -c "from rtlsdr import RtlSdr; s=RtlSdr(); s.center_freq=100e6; s.sample_rate=2.4e6; s.gain='auto'; print(len(s.read_samples(8192)), 'samples'); s.close()"

# rtl-ml live classify (set UTF-8 first for emoji output)
$env:PYTHONIOENCODING='utf-8'
python rtl-ml\src\classify_live.py --freq 98.7e6

# Verified result 2026-05-15: 98.7 MHz -> FM_broadcast, 94% confidence
```

## Hardware notes

- EEPROM says `Bias Tee always on: yes` — the v5 SMArt has a built-in bias-tee. Earlier "skipped bias-tee" assumption was wrong.
- NOT an RTL-SDR Blog V4 (V4 has R828D tuner, this has R820T/2). V4 was the planned next purchase.
- Existing tools at `D:\Tools\`: `rtl-sdr/x64/`, `dump1090-prebuilt/`, `rtl_433/`, `sdrpp_windows_x64/`, `sdrsharp/`, `VirtualRadar/`. Zadig WinUSB driver already installed.

## Known gaps

- **multimon-ng** (POCSAG pager decoder) needs WSL build on Windows — `pager_*` tools in AetherLink will fail until that's set up.
- **SatDump** (Meteor LRPT) not installed — `satellite_decode_meteor` will fail until added.
- **HackRF**: no hardware, extras skipped.

## Whisper transcription pipeline (NEW 2026-05-16)

End-to-end SDR -> Whisper large-v3 on RTX 4070 Ti. Borrows the CallTranscriber venv for the GPU-CUDA torch + faster-whisper stack.

```powershell
# Anything-talks: capture + transcribe in one shot
python sdr_listen.py 100.9M 30 wbfm           # FM broadcast
python sdr_listen.py 162.425M 30 nfm          # NFM voice (weatheradio, public safety, business)
python sdr_listen.py 134.2M 30 am             # Aviation AM (ATIS, tower, approach)
python sdr_listen.py 98.7M 60 wbfm --no-vad   # Disable VAD if signal is intermittent
python sdr_listen.py 100.9M 30 wbfm --keep-wav  # Keep the WAV for review
```

**Verified working 2026-05-16:** `python sdr_listen.py 100.9M 20 wbfm` captured "Cause a crown" (lyric fragment from 100.9 FM music). Earlier capture from 100.9 transcribed "Everyone's got opinions, nothing but words." End-to-end SDR -> demod -> Whisper -> text confirmed.

**Architecture (sdr_listen.py):**
1. Capture chunked IQ at 1.024 MS/s via pyrtlsdr (256K-sample reads to avoid USB timeout)
2. Tune 200 kHz off-target then digitally mix back (dodges RTL-SDR DC spike)
3. Demodulate: WBFM (phase derivative + 75µs de-emphasis), NFM (channel-filtered phase derivative), or AM (envelope detect)
4. Decimate to 16 kHz mono int16 WAV
5. Shell out to CallTranscriber venv -> faster-whisper large-v3 on CUDA

**Findings:**
- Pipeline is sound. Output quality depends entirely on signal quality + content. Most "no transcript" results are because the captured channel is playing music, on a carrier-only loop, or below SNR threshold.
- Antenna position matters a lot. Earlier session saw 162.475 MHz weatheradio at SNR +37 dB; same channel later night was barely +6 dB. Suspect physical antenna disturbance.
- Best targets for guaranteed-voice tests: CBC Radio One 99.1 MHz during news/talk segments, ATIS 134.2 MHz during peak airport hours, any UHF business channel with active dispatch (460.8-461.5 MHz).

## Files

- `sdr_listen.py` — the main CLI (capture + demod + transcribe)
- `scan_aviation.py` / `scan_wx.py` — band sweep utilities for finding hot channels
- `diagnose_channel.py` — measure SNR + modulation at a single frequency
- `capture_wfm.py` — earlier standalone capture script (superseded by sdr_listen.py)
- `transcribe.py` — earlier standalone transcribe script (superseded by sdr_listen.py)
- `captures/` — WAVs + transcripts
- `captures/sample_fm1009_lyric.wav` — the original "Everyone's got opinions, nothing but words." capture

## Earlier session: live recon (2026-05-15)

Confirmed live aircraft tracking via `dump1090.exe` directly: 5 aircraft in 30s including C-GFDG at 6,675 ft. AetherLink's `find_binary` is patched to look in `D:\Tools\dump1090-prebuilt\Dump1090-windows-exe-main\` etc. — restart Claude Code once to pick this up and the `aviation_track_aircraft` MCP tool will work directly.
