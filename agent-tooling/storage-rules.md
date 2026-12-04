# Storage rules

Rederived from scratch with Lodewijk on 2026-11-25. Open points settled on 2026-11-26 ("yes, but
ask when in doubt, and always verify, don't assume").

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
- **Always verify, never assume.** Before acting on a copy, check it: byte-level, at the path, now
  or within the last 7 days. A register row, a size listing, a peer's "uploaded", or a match by
  name is not a check.
- **Ask when in doubt.** If the tier, the owner, the sensitivity, or which object a path holds is
  unclear, ask Lodewijk before deleting or publishing. A doubt never resolves to "go ahead".

## Locations
Each of these is a separate location:
- **Mac**
- **Research drive**
- **hague**
- **HF**: private and public together count as one location.
- **GitHub**
- **Toolforge**: temporary only.

## Where data lives
- **Cold storage defaults to the Research drive.**
- Data expected to be used in the next 7 days also lives where it is used: on the Mac or on
  hague, whichever is more relevant.

## How many copies
- **Not recreatable: 2 copies, in 2 locations.** Data is not recreatable when:
  - the upstream changed (for example, pre-KAPOW pageviews);
  - it was collected live;
  - it is participant data;
  - it is our own selection made by non-reproducible steps (baseline article sets, curated lists).
- **Everything else: 1 copy.** This covers data that is re-fetchable from a stable source (Internet
  Archive, stable GitHub, dump archives), cheap to rebuild (under an hour from scratch, downloads
  included), or expensive to rebuild. **That one copy may be the Research drive alone.** Where a
  rebuild recipe exists, record it; it does not replace the copy.
- **Tier unknown counts as not recreatable** until its owner assigns a tier.
- **Checksums are always kept** for every dataset, whatever its copy count.

## Sensitivity
- **Public** (pageviews and other Wikimedia aggregates): allowed anywhere. Public HF is a good
  second copy.
- **Personal data**: rare. Home (Mac or drive) and hague only, never HF or any other third party.
- **Unpublished** (small, heavily processed end products before a paper): home, hague or private
  HF. Not public HF until publication. **A gated HF repo counts as public.**

## When a copy counts
- A copy counts only if it is checksum-verified at its own location: `shasum`/`sha256sum -c`
  against a manifest, an HF LFS sha256 or git blob match, or a file-by-file match at a named git
  commit.
- **A partial copy does not count.** For GitHub this means every file in the dataset's manifest
  matches at the commit.
- **Copies agents cannot read** (for example `~/Data_pii`) count when Lodewijk runs the check
  himself. Since agents can't re-check them, a delete that relies on one needs him to re-run the
  check if his last one is over 7 days old.
- At delete time, the remaining copies' checks must be under 7 days old. If a check is older, ask
  Lodewijk first. If it's older than 30 days, ask him with an extra, explicit warning.

## Owners
- **The project's director always owns its data.** Directors are stable roles (WDR-00, RDR-00,
  DDR-00, MDR-00, BDR-00, PDR-00) and carry on when a session changes.
- Infrastructure directors are **custodians** of what sits on their host: ADR-02 for hague,
  ADR-03 for Toolforge.
- Worker sessions are **users** of the data, not owners.
- **The sessions coordinator is the fallback director.** It owns data from any project without a
  director, and data whose director is unknown.

## Deleting
- **Above the minimum:** the owning director, or the coordinator as fallback, may delete a copy
  without asking, when all of these hold:
  - the copies that remain meet the minimum;
  - each remaining copy was verified under 7 days ago;
  - `data_locations_check.py --before-delete` says OK;
  - the delete is logged.

  The custodian of the host carries out the delete. Workers ask their director. When in doubt,
  ask Lodewijk.
- **Below the minimum** needs Lodewijk's yes for that specific object, at its measured size, with
  the fact that it goes below the minimum stated in the question.
- **Where his yes counts:** typed by him in the coordinator chat (S027), or in the director chat
  responsible for that data or host. A yes in a worker chat, or relayed by any session, does not
  count. "See aaa-00" is not a yes.

## The register
- the data-locations register (`DATA-LOCATIONS.tsv`), one row per copy. Only the coordinator
  writes it, or a session the coordinator has explicitly delegated a named set of rows to.
- Every change: back up first, edit with a script that asserts the column count, never delete a
  row (mark it removed), run the checker after, log the change with an E-number.

## Next
- Owners assign a tier to the datasets with no recipe recorded (49, ≈122 GB on 11-25).
- Review the "not recreatable" calls once the bucket sizes are known.
- Bring `data_locations_check.py` in line with this file:
  - HF as one location;
  - copy minimum by tier (drive alone allowed for 1-copy data; unknown tier needs 2);
  - verification age at delete time;
  - refuse a delete when the row being deleted is unverified or its live size differs (P026).
