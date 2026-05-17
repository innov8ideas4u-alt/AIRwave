# walkthrough.py — brief

A "walk-around-with-the-SDR-and-get-a-room-inventory" tool. Either launches
`ism_scan.py` as a subprocess (hopping 315/433/915 MHz for `--duration`
seconds) or re-analyzes an existing `.jsonl` capture via `--input`. Groups
packets by `(model, id)`, classifies each into plain-English categories
(e.g. `SCMplus` + `MeterType=Gas` -> "Smart utility meter (gas)";
`Acurite-986` -> "Refrigerator/freezer thermometer"; `Schrader` ->
"Tire pressure monitor (TPMS)"), and extracts key readings, battery
state, and anomaly flags (tamper bits, sentinel TPMS IDs, -50C sensor
defaults, out-of-range temps). Unknown models are flagged explicitly.
Output: a markdown report saved to `captures/walkthrough_<ts>.md` AND
printed to stdout. Python 3.13, stdlib only, no new deps.

## Usage

```
python walkthrough.py --input tests/walkthrough_sample.jsonl --location "Apt 3B kitchen"
python walkthrough.py --duration 600 --location "Garage" --bands 433 915
```

## Sample output snippet

```
### Smart utility meter (water)  (1 device)

- **SCMplus** (id `75623378`)
  - Purpose: Itron SCM+ water meter - utility consumption telemetry
  - Packets: 2  |  First seen: 2026-05-16 22:36:04  |  Last seen: 2026-05-16 22:38:12
  - Latest readings: consumption=890168 (water)

### Tire pressure monitor (TPMS)  (2 devices)

- **Schrader** (id `0000000`)
  - Latest readings: temp=-50.0C, tire pressure=32.5 PSI
  - Anomaly flags: sentinel/placeholder ID; temperature pinned at -50C
```
