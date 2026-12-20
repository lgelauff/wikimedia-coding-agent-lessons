# Storage rules

Rederived from scratch with Lodewijk on 2026-11-25. Open points settled on 2026-11-26 ("yes, but
ask when in doubt, and always verify, don't assume"). Revised 2026-12-09 for the storage policy
v5 (Lodewijk's rulings D1 to D56, 2026-12-06 to 12-09); the tools named here are installed by the
storage swap.

This file replaces every earlier storage rule:
- the 10-28 drive rule in STATE ## Standing;
- the 11-20 storage-policy draft;
- the scattered chat rulings (October and November 2026);
- the 30-day line in the drive README;
- the checker's old rule that the drive is never the only copy.

## Purpose
1. Don't lose data we can't get back.
2. Don't leak private data.
3. Don't spend disk, uplink or Lodewijk's attention on copies nobody needs.

## Two standing habits
- **Always verify, never assume.** Before acting on a copy, check it: byte-level, at the path.
  How recent the check must be is under "When a copy counts". A register row, a size listing, a
  peer's "uploaded", or a match by name is not a check.
- **Ask when in doubt.** If the tier, the owner, the sensitivity, or which object a path holds is
  unclear, ask Lodewijk before deleting or publishing. A doubt never resolves to "go ahead".

## Locations
Each of these is a separate location:
- **Mac**
- **Research drive**
- **hague**
- **HF**: private and public together count as one location.
- **GitHub**
- **Toolforge**: scratch space. It never counts as a copy (Lodewijk, 2026-12-07).

## Where data lives
- **Cold storage defaults to the Research drive.**
- Data expected to be used in the next 7 days also lives where it is used: on the Mac or on
  hague, whichever is more relevant.
- **Copies between hague and the Mac:** a director triggers `/usr/local/bin/hague_pull.py`,
  run from the Mac. It pulls or pushes and verifies by hash (D28, D44). Personal data moves
  only if the data card says so.
- On the Mac, kept data, caches and job outputs live in `~/agent/data/`, never in a checkout's <!-- public-text: ok -->
  `.claude/`. Temporary data lives in a leased scratch folder (`~/agent/scratch/<job>/`, or <!-- public-text: ok -->
  `.claude/scratch/<job>/` inside a worktree): at most 1 GiB per session and 5 GiB in total on
  the home disk (D23).

## How many copies
- **Irreplaceable data, personal data and paper outputs: 2 verified copies in 2 locations, 1 of
  them sealed on the drive** (`cold_seal.py`). Only these are sealed (D50). Data is irreplaceable
  when:
  - the upstream changed (for example, pre-KAPOW pageviews);
  - it was collected live;
  - it is participant data;
  - it is our own selection made by non-reproducible steps (baseline article sets, curated lists).
- **Unknown data: 1 byte-verified copy off the Mac** (the drive, hague or HF). No seal, no second
  location. Unknown is everything not yet sorted: no tier, or input, derived or cache data
  without a tested recipe, the expensive-to-rebuild included (D20, D50, D51). A Mac copy may go
  while such a copy remains.
- **Rebuildable data (a tested recipe): 1 copy.** That one copy may be the Research drive alone.
  "Tested" is a `custody.py recipe-test` result that Lodewijk accepted with
  `sudo custody.py accept`; a note in the register is not a test.
- **A cache with the minimum-0 mark: 0 copies.** The tested recipe replaces the copy (D31). The
  mark is asked for with `custody.py tier … --min0` and counts once Lodewijk accepted it.
- **Tiers.** The owning director gives data its first tier, within 14 days; the daily report
  lists what is older, and nothing is blocked or deleted because of it. Lowering a tier counts
  only once Lodewijk accepted it in a `sudo` run, per dataset, never as a blanket (D7, D26, D49).
  The tool takes the higher of the register's tier and a root-owned snapshot of tiers (D52). A
  sealed copy is never unsealed because a tier changed.
- **Checksums are always kept** for every dataset, whatever its copy count.

## Sensitivity
- **Public** (pageviews and other Wikimedia aggregates): allowed anywhere. Public HF is a good
  second copy.
- **Personal data**: rare. Where it may live is the project's data card, once Lodewijk has
  confirmed that card; until then, home (Mac or drive) and hague only. Never HF or any other
  third party.
- **Unpublished** (small, heavily processed end products before a paper): home, hague or private
  HF. Not public HF until publication. **A gated HF repo counts as public.**

## When a copy counts
- A copy counts only if it is checksum-verified at its own location: `shasum`/`sha256sum -c`
  against a manifest, an HF LFS sha256 or git blob match, or a file-by-file match at a named git
  commit.
- **A partial copy does not count.** For GitHub this means every file in the dataset's manifest
  matches at the commit.
- **A Toolforge copy never counts. A trash entry never counts.**
- **Copies agents cannot read** (for example `~/Data_pii`) count when Lodewijk runs the check
  himself. Since agents can't re-check them, a delete that relies on one needs him to re-run the
  check if his last one is over 7 days old.
- **At delete time (D27)** the tool re-hashes the remaining Mac and drive copies in the same run.
  A copy made less than 24 hours ago does not count. A remote copy (hague, HF) counts on a
  receipt under 7 days old; a `hague_pull.py recheck` is such a receipt. A register date alone
  is not a check.

## Owners
- **The project's director always owns its data.** Directors are stable roles (WDR-00, RDR-00,
  DDR-00, MDR-00, BDR-00, PDR-00) and carry on when a session changes.
- Infrastructure directors are **custodians** of what sits on their host: ADR-02 for hague,
  ADR-03 for Toolforge. Custodians execute; they do not decide.
- Worker sessions are **users** of the data, not owners.
- **The sessions coordinator is the fallback director.** It owns data from any project without a
  director, and data whose director is unknown.

## Deleting
- **One door.** A delete of data goes through `/usr/local/bin/custody.py`: `retire <exact path>`
  prints a plan and its digest and removes nothing; `apply <digest>` carries it out and refuses
  if any fact in the plan changed. A delete goes to the 7-day trash first (below).
- **Above the minimum:** the owning director, or the coordinator as fallback, decides, without
  asking Lodewijk, when the plan says OK. The custodian of the host carries it out. Workers ask
  their director. When in doubt, ask Lodewijk.
- **Below the minimum, the last counting copy of unknown data, or a paper output:** Lodewijk's
  own `sudo` run is the yes (D22). The card prepares the digest or the per-dataset list and
  shows object, size and remaining copies.
- **Personal data:** the tool refuses to delete it. Lodewijk deletes it by hand.
- **Sealed copies:** Lodewijk only, by a card through the queue and his own unseal (D25).
- **Where a yes counts** for a storage decision about one object: the decision queue (QUE-00) or
  the owning director's chat, nowhere else (D3, D18). The director reads the answer itself and
  asks again in doubt. A yes in a worker chat, or relayed by any session, does not count. "See
  aaa-00" is not a yes.
- **KEEP marks** block every delete in the tools: the word KEEP in capitals anywhere in a row's
  note, or a file named `KEEP` in, under or above the target. A mark in the register is lifted
  only by a lift that Lodewijk accepted with `sudo custody.py accept`; a `KEEP` file is removed
  by the director with `custody.py keep-release`, logged (D42).
- **Unregistered data** (the 100 MB registration line stays) is deletable only when it is
  temporary (a leased scratch job) or byte-identical to a kept copy that the plan names (D9).
- **Temporary data:** a session removes its own leased scratch job with `rm`. The reaper removes
  a job whose lease expired, 48 hours after it first listed it. A transit folder of a
  fixed-script move is removed only after the new copy's second hash (D27).
- **hague and Toolforge.** The Mac tool makes the plan; ADR-02 executes it on hague, and
  irreplaceable and unknown data is pulled to the trash first (D45). For a director that has not
  answered in the queue for 12 hours, ADR-02 may execute a delete above the minimum on hague,
  only on a plan the Mac tool made, never for irreplaceable or unknown data, never past a KEEP
  mark, and with a report to the director (D17). On Toolforge ADR-03 prepares the command and
  Lodewijk runs it (D16).
- **The switch.** `apply` is off when the tools are installed (`APPLY_ENABLED` in `custody.py`).
  Lodewijk turns it on, for the Mac and the drive together and for all directors at once. It
  does not govern hague or Toolforge. Until it is on, `retire` only plans, and a delete of a
  registered copy is done by hand under the rule as it was: the director above the minimum, and
  on the drive Lodewijk's yes (12-02). **The switch covers `apply` only.** The reaper, the purge
  of trash older than 7 days, the trash of worktree caches and the trash offload run from the
  day of the install.

## Trash, caches and worktrees
- **Trash.** A deleted copy stays 7 days in the trash folder on the drive
  (`/Volumes/Research/.custody-trash/`), written by the tool only. `custody.py trash` lists it
  and `custody.py restore <entry>` puts an entry back. The daily purge removes entries older
  than 7 days, re-runs the gate for each first, and stops at 200 GiB a week; more needs
  Lodewijk's yes.
- **Mac trash moves to the drive as soon as possible (D55).** Trash made on the Mac waits in
  `~/agent/trash-staging/`; an hourly job (`custody.py trash-offload`) moves it to the drive <!-- public-text: ok -->
  and keeps each entry's first trash day. With the drive away it waits, and the daily report
  says how much.
- **Worktrees.** The owning director decides to remove one (D6), and someone other than the
  worktree's own session runs `worktree_retire.py <worktree> --by <DIRECTOR>` (D25). Never
  `git worktree remove` by hand, never on a failed check, never past a `KEEP` file or a git
  worktree lock.
- **Dependency caches (D53, D54, D56).** In a worktree, a folder is a dependency cache only when
  a package record accounts for every file in it (a `RECORD` with a matching hash, npm package
  metadata, or a `.pyc` in `__pycache__`). The never-cache list
  (`/usr/local/bin/never-cache.json`: folder names such as `data` and `results`, data file
  types, files over 50 MB, registered paths) is checked first, and anything it catches is kept
  and reported. A cache is never deleted outright: it goes to the 7-day trash, and the next
  day's report flags every file in it that looks like data, with the restore command.
- **Do not keep data in `node_modules`, `.venv` or another dependency folder.**

## The register
- the data-locations register (`DATA-LOCATIONS.tsv`), one row per copy. Only the coordinator
  writes it, or a session the coordinator has explicitly delegated a named set of rows to.
  Sessions report a copy or a check with a receipt (`custody.py verify`, `custody.py copy`).
  `custody.py ingest` is on trial: it writes a shadow copy of the register, not the register.
  When the trial ends, `ingest` becomes the only writer (D8).
- Every change: back up first, edit with a script that asserts the column count, never delete a
  row (mark it removed), run the checker after, log the change with an E-number.
- **On its own, the register can only make data safer** (D49). A field that lowers protection
  (a lower tier, the minimum-0 mark, a tested recipe, a lifted KEEP mark) counts only once
  Lodewijk's `sudo` run recorded it in `/usr/local/custody/`.
- **The daily storage report** (06:30) lists what has been blocked for more than 7 days with
  the one command that clears it, the space balance of the last 7 days, unknown data older than
  14 days by owner, the verify and seal queues, and Mac trash waiting for the drive. Directors
  read it daily; a growing blocked list or a negative balance goes to the coordinator.

## Next
- Owners assign a tier to the datasets with no recipe recorded (49, ≈122 GB on 11-25).
- Review the "not recreatable" calls once the bucket sizes are known.
- Bring `data_locations_check.py` in line with this file:
  - HF as one location;
  - copy minimum by tier (drive alone allowed for 1-copy data; unknown tier needs 1 off the Mac);
  - verification age at delete time;
  - refuse a delete when the row being deleted is unverified or its live size differs (P026).
