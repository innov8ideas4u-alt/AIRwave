# anomaly.py — brief

`anomaly.py` is a two-phase RF drift detector over the JSONL produced by
`ism_scan.py`. Phase one (`baseline`) walks a long "normal" scan and
fingerprints each `(model, id)` device — packet count, packets-per-hour,
fields seen, consumption range, battery state — into a JSON file. Phase
two (`check`) compares a new scan against that baseline and emits three
alert types: **NEW** (device not in baseline — critical if the model is
unrecognized, flagging potential rogue/drop-box transmitters), **MISSING**
(baseline device absent in new scan — sensor down, dead battery, removed
equipment), and **ANOMALY** (same device with packet-rate ratio outside
`--rate-tol` 0.5x–2x, consumption-delta beyond `--delta-tol` 5x, or
battery flipped OK→LOW). Each alert carries severity, type, model, id,
message, and recommended action. Every run writes both a human-readable
markdown report (`captures/anomaly_<ts>.md`) and a machine-readable
JSONL stream (`captures/anomaly_<ts>.alerts.jsonl`) for piping to
notifiers. Exit code reflects max severity (0 clean, 1 warn/info, 2
critical) so it slots into cron/CI. Python 3.13, stdlib only. Test
fixtures verify all three alert types fire.

## Usage

```
python anomaly.py baseline captures/long_scan.jsonl --out baseline.json
python anomaly.py check    captures/new_scan.jsonl  --baseline baseline.json
```
