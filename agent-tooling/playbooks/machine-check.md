# Machine check — memory, disk and connection before big jobs

**Why.** The Mac has ~8 GB RAM and runs near 90% swap with many agent sessions; the Claude app froze
twice on 2026-10-20 from memory pressure. Lodewijk also sometimes works on a phone hotspot and does
not want agents moving large data over it without asking (2026-10-23). `machine_check.py` makes both
a one-line check with an exit code.

Memory is gated on **free memory** (`memory_pressure`), not on the swap ratio. macOS grows and
shrinks the swap file, so swap used/total sat at 88 to 97 percent for days while `memory_pressure`
reported 26 to 32 percent free, and a swap guard skipped a nightly job on seven of eight nights
(lesson "The swap ratio is a bad 'is the machine busy' signal on macOS", 2026-10-28). Swap is still
printed, as information only.

Script: `agent-tooling/scripts/machine_check.py` (stdlib only, macOS first; elsewhere unreadable items
say `unknown`). It reads only; it changes and signals nothing.

## When an agent runs it

```bash
python3 agent-tooling/scripts/machine_check.py --gate big-transfer   # >500 MB through the Mac
python3 agent-tooling/scripts/machine_check.py --gate heavy-local    # local job >2 GB RAM or long CPU
python3 agent-tooling/scripts/machine_check.py --gate light          # everything else; never stops
```

1. **Before** any big Mac-side transfer: downloads, uploads, scp/rsync to or from hague, HF pushes.
2. **Before** a heavy local run.
3. **Every ~30 minutes inside long-running loops** (re-run the same gate; a hotspot can start
   mid-run, swap creeps up).

Exit codes: **0** go ahead. **1** caution (memory pressure `warn`/`critical`, or free memory below
20%): keep the job small, start nothing new and heavy. **2** stop: **pause and ask Lodewijk in
chat**, with the printed reason, before continuing. A yes covers that job on that connection; ask
again if the next check is still 2. Add `--json` to parse it (`memory.free_pct`). Thresholds are
flags: `--caution-free-pct 20`, `--stop-free-pct 10`, `--min-free-disk-gib 15`.
`--caution-swap-pct` / `--stop-swap-pct` are still accepted so old callers do not break, but they
are ignored and print a one-line deprecation note to stderr.

| Gate | Exit 2 when | Exit 1 when |
|---|---|---|
| `big-transfer` | connection is `metered` **or `unknown`** | pressure `warn`/`critical`, or free memory < 20% |
| `heavy-local` | pressure `critical`, free memory < 10%, or free disk < 15 GiB | pressure `warn`, or free memory < 20% |
| `light` | never | pressure `warn`/`critical`, or free memory < 20% |
| no gate | as `heavy-local` (connection not considered) | as `heavy-local` |

Free memory is the "System-wide memory free percentage" of `memory_pressure -Q` on macOS, and
MemAvailable / MemTotal from `/proc/meminfo` on Linux. Pressure is
`kern.memorystatus_vm_pressure_level` (1 normal, 2 warn, 4 critical). A value that cannot be read
never stops or cautions a job on its own. "Below" is strict: exactly 10% is not a stop.

The floors: **10% stop** is the lesson's rule. **20% caution** is a choice, not a measurement:
it sits below the 26 to 32 percent observed on a busy but healthy Mac in the lesson, so a normal
day stays at exit 0, and halfway down to the stop floor, so there is warning before a stop.

**Not gated:** downloads or jobs that run on hague or Toolforge themselves. They do not use Lodewijk's
connection or the Mac's memory. (Pulling their *results* to the Mac is a Mac-side transfer: gate it if
it is over 500 MB.)

## How the connection is classified

`metered` if any signal fires. `unmetered` needs positive evidence. Otherwise `unknown`, which stops
`big-transfer`: "I could not tell" is not permission to stream gigabytes over a phone.

| Signal | What it looks at | Confidence |
|---|---|---|
| (a) Hotspot subnet | default route's gateway is in 172.20.10.0/28 (`route -n get default`) | [confirmed] that this is the iPhone Personal Hotspot subnet default; [guess] that nothing else on Lodewijk's networks uses it |
| (b) Phone port | the primary interface's hardware port is "iPhone USB" or a Bluetooth PAN (`networksetup -listnetworkserviceorder`) | [concluded] from the port names macOS gives tethering; not seen on this Mac |
| (c) Listed SSID | the Wi-Fi SSID (`ipconfig getsummary`, fallback `networksetup -getairportnetwork`) is a line in `~/agent/state/metered-networks.txt` | [confirmed] as a lookup; only as good as the list. Lodewijk maintains it. Android hotspots and other metered Wi-Fi are caught **only** here |
| (d) Low Data Mode | `scutil --nwi` shows an Expensive/Constrained flag on the primary interface | [guess]: the output format is undocumented and the flag was not seen on this Mac; treat a hit as real, a miss as no information |

The metered file: one SSID per line, exact match (case-sensitive), blank lines and `#` comments ignored.
A missing file counts as an empty list. If macOS hides the SSID, a Wi-Fi connection is `unknown`, not
`unmetered`, because the list could not be consulted.

Output never contains MAC addresses, IP addresses or SSIDs, only which signal fired.

## Making the pause automatic

A job already running when the connection turns metered is not stopped by the check alone. Register
it with `focus_guard.py register <name> <pid> --kind big-transfer`; then `focus_guard.py metered on`
pauses exactly those jobs (SIGSTOP) and `metered off` resumes them. See `focus-guard.md`. Nothing
runs `metered on` by itself yet: an agent or Lodewijk does, when a check reports `metered`.

## Verified by

Unit tests with injected signals (`scripts/tests/test_machine_check.py`); one live run on the Mac
2026-10-23 (unmetered Wi-Fi, swap 85%, pressure warn). A real hotspot connection has **not** been tried
[unverified]. Memory gate: one live `--gate heavy-local` run on the Mac 2026-12-03 printed free 30.0%,
pressure warn, swap 86.5% (information only) and exited 1 on the pressure `warn`.
