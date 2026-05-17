# rf_audit.py — brief

RF security audit tool. Where `walkthrough.py` answers "what's here?",
`rf_audit.py` answers "what's the RISK?" — a wireless device pentest
for offices, schools, and buildings. Either runs a live `ism_scan.py`
capture or re-analyzes an existing `.jsonl`, groups packets by
`(model, id)`, scores each device LOW / MEDIUM / HIGH / CRITICAL with
reasons, and emits a markdown audit report.

Risk heuristics: unknown models or devices missing from `--known`
approval list (HIGH/CRITICAL); sentinel IDs (`0000000`, `FFFFFFFF`)
flagging weak auth (HIGH); rtl_433 `Tamper` bit set (CRITICAL);
smart-meter consumption broadcast in clear-text reveals occupancy
patterns (MEDIUM privacy leak); low battery = monitoring blind spot
(MEDIUM); approved + behaving = LOW. Output: `captures/rf_audit_<ts>.md`
with executive summary (totals per severity) plus per-device findings
and remediation hints. Python 3.13, stdlib only.

## Usage

```
python rf_audit.py --input tests/rf_audit_sample.jsonl --known tests/rf_audit_approved.txt
python rf_audit.py --duration 600 --site "Acme HQ floor 3" --known approved.txt
```
