# census.py — RF neighborhood demographic scan

**Purpose.** The fastest "wow demo" in the SDRLLM-tools kit: point an RTL-SDR at the air, wait sixty seconds, get back a one-line summary of how many homes, cars, and weather stations are quietly broadcasting around you.

**How it works.** `census.py` either spawns `ism_scan.py` as a subprocess (default: 60 s, max 600 s) or replays an existing JSONL capture via `--input`. It walks every `rtl_433` packet, classifies the `model` field into demographic buckets (smart-meter, TPMS, remote starter, weather sensor, fridge monitor), and tallies unique IDs. Approximate occupied units = unique smart-meter IDs ÷ 1.5, since most homes broadcast both a water and a gas meter on the ISM bands.

**Output.** A demo-friendly one-liner first (`[CENSUS @ 23:34 in 60s] ~7 units · 3 cars · 5 weather sensors · …`), then a marketing sentence, then a structured Markdown report saved to `captures/census_<timestamp>.md` with model breakdown and full unique-ID lists.

**Try it.** `python census.py --input tests/census_sample.jsonl`. Stdlib only, Python 3.13.
