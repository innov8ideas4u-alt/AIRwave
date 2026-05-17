# timemachine.py — RF time machine: record everything, query the past

**Purpose.** Continuously record every rtl_433 packet the SDR sees, then let the operator ask the past anything. "What was broadcasting on 433 MHz at 3pm last Tuesday?" "Show me every device id 75623378 reading since Monday." Forensics, after-the-fact investigation, debugging — the radio history goes from ephemeral to queryable.

**How it works.** Two modes from one script. `record` spawns `ism_scan.py --raw` as a subprocess and tees every packet into a date-stamped rolling JSONL file at `captures/timemachine/YYYY-MM-DD/HH.jsonl`, rolling to a new file every `--rotate-hours` (default 6 → 4 files/day). Live throughput line each minute: `minute 12 — 47 packets — 8 unique devices in last hour`. Ctrl-C finalizes cleanly. `query` scans every JSONL under the capture root, filtering by `--from`/`--to` window, `--model` regex, and `--id` regex in any combination. Default prints matching packets one-per-line (pipe-friendly); `--summary` aggregates per device with first/last seen and Consumption deltas where applicable.

**Try it.** `python timemachine.py query --root tests/timemachine_data --model SCMplus --summary`. Stdlib only, Python 3.13.
