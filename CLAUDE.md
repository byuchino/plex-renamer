# plex-renamer — working notes

Bulk-renames Plex recordings that landed in the timecode/`Season YYYY` fallback layout,
and fixes up already-episodic files. Flask app on the transcode VM, LAN only, no auth.

**`README.md` is the authoritative spec and phase plan. Read it first.** This file holds
the operational facts that are not derivable from the code.

## Status

Phases 1 through 5 are complete: **installed as `plex-renamer.service` on the VM and able
to move real files.** 316 tests.

Phase 5 (merge into another show folder, see below) is deployed (2026-12-01). The sweep
came back **byte-identical** against the pre-Phase-5 commit over all 606 season folders:
502 no-op, 55 proposing changes (1094 files), 49 with no renameable files, 0 errors —
the new baseline. `/opt/plex-renamer` matches `HEAD` by md5.

Multi-episode support (`episodes_per_file`, see below) is deployed. `main` is pushed and
`/opt/plex-renamer` matches `HEAD` byte for byte (checked by md5).

The season folder rename (`rename_season_dir`, see below) is deployed — the cheap path for
the tool's primary case.

**Resume here — nothing is half-finished; these are choices, not chores:**

1. **Optional:** measure whether the NAS sync treats a directory moved into a *different
   parent* as a rename — see the merge section. Worth doing before a large merge.
2. **A decision only the user can make:** `Star Wars The Clone Wars` holds two complete
   copies of every season (see below). 125 renames whichever naming is chosen. It is a
   "which copy do you keep" call, not something this tool can settle.
3. **A follow-up, if it is ever wanted:** per-row episode spans. `episodes_per_file` is
   folder-wide, so a season where only the opener is a double episode still needs that
   row hand-edited. The fix is to make an anchor `(episode, span)` instead of an `int`
   and add a width selector to the episode matrix. **Deferred on purpose (2026-08-17):**
   the shape does not exist in the library today — the sweep shows the span logic is inert,
   because every folder holding a span holds *only* episodic files, which carry their own.
   The workaround is two actions (anchor the next row, hand-type this one), and the only
   real risk in it — a silently mistyped tail — is now covered by the advisory tail check
   below. Build it when the shape actually turns up, and design the width selector against
   a real folder rather than a guess: adding a third episode-shaped control beside
   "Episodes per file" and "Airings per episode" is exactly the confusion those two
   already nearly caused.
4. **Nothing else is outstanding.** Watched state is settled (see below, do not re-open).
   No known bugs. The real-library sweep sits at 56 of 599 folders proposing changes, and
   the ones that do are either genuine fixes or the Clone Wars duplicate above.

`test_no_module_can_mutate_the_filesystem` in `tests/test_app.py` pins `app.py`,
`core.py` and `config.py` as non-mutating. `execute.py` is the single exception and is
deliberately absent from that list — do not add the others to it.

## How execution is built

- `execute.py` is the only module that calls `os.rename`/`mkdir`/`rmdir`.
- `/api/execute` takes the `/api/plan` body plus the confirmed `fingerprint`, rebuilds
  the plan from a fresh listing, and refuses on mismatch. `_plan_from_payload` in
  `app.py` is the single derivation both routes share — keep it that way or the two
  endpoints will disagree about what the plan is.
- The manifest is an **ordered op log** (`mkdir`/`move`/`rmdir`/`move_dir`), undone in
  reverse, each op stamped with what actually happened. Reverse order is what makes the
  show-folder rename safe to include, since it invalidates every path above it.
- `core.order_moves` sequences chains and breaks cycles with a parking name. Without it,
  a renumbered run applied in listing order destroys a file.
- A manifest that cannot be written refuses the whole run. No undo record, no moves.
- Settled: an emptied `Season YYYY` **is** removed, but only that form — an emptied
  `Season 1` stays. Anything left in the folder (a poster, a skipped file) keeps it.

## Multi-episode files (`episodes_per_file`, added 2026-08-17)

One recording holding two consecutive episodes, written `S01E01-E02` — Plex reads the
span off the filename. See README for the full rules. The facts worth not rediscovering:

- **Only the hyphenated `-E02` spelling is parsed.** Of 9600 files in the library, 58
  carry `-E`, **none** carry the bare `S01E01E02`, and the four `S01E01-02` are all in
  `Star Wars The Clone Wars` (the duplicate-media folder). Recognising a spelling means
  re-rendering it canonically, i.e. renaming files nobody asked about — so the other two
  forms stay in the byte-preserved tail and keep round-tripping. Don't "improve" this.
- **`RE_EPISODIC` had to learn spans regardless of the new input.** Before, `S01E01-E02`
  parsed as episode 1 with `-E02` swallowed into the tail. It round-tripped byte-identical
  *by accident*, but the implicit-anchor cascade read it as E01, so every row below a
  double episode was off by one. That was a live bug, not a new feature.
- **A malformed span (`S01E05-E02`) is handed back to the tail**, not corrected.
- **The two controls compose and both shapes are real.** `Shinsengumi With You I Bloom`
  is a double episode re-broadcast the next day: 2 airings/episode × 2 episodes/file.
- **The sweep came back byte-identical against `HEAD`** over all 599 folders. It is inert
  on the existing library because every folder holding a span holds *only* episodic files,
  which are their own anchors — the span only changes what a following timecode run gets.
- The UI label is **"Episodes per file"**, deliberately not "episodes per airing": beside
  "Airings per episode" that is the same words reordered, and reading the two backwards
  renames a whole folder the wrong way.

## Season folder rename (`rename_season_dir`, added 2026-08-17)

The cheap path for the tool's primary case. Ticked, a `Season YYYY` folder is **renamed**
to `Season <nn>` and its files are renamed **inside it**, so nothing crosses a directory
boundary and the sync propagates a true rename instead of re-uploading every file. Opt-in,
defaulted off. Facts worth not rediscovering:

- **"Every file goes to the same season" was never a condition that could fail.**
  `build_plan` takes one `season` and every row targets one `dest_dir`; the file list is
  server-side (`_dir_entries`), there is no per-row exclude, and `check_override` rejects
  path separators. README's justification for move-don't-rename — "so one year folder can
  later be split across seasons" — is preserving a capability that does not exist. That is
  why the opt-in is safe; it is **not** a licence to widen the general rule.
- **The two routes reach byte-identical filenames.** Pinned by a test in both
  `test_core.py` and `test_execute.py`. If they ever diverge the checkbox has silently
  become a naming control, which is the failure mode to watch for.
- **So the fingerprint had to learn the difference.** Same end state, different op set —
  `season_dir_rename_to` is in `Plan.fingerprint()` specifically so a plan confirmed as a
  move cannot execute as a rename.
- **The real gating condition is that `Season <nn>` must not already exist.** `os.rename`
  onto an empty directory *succeeds* on POSIX, so `preflight` refuses it explicitly rather
  than relying on the filesystem to object. It is a refusal, never a quiet fallback to the
  move path.
- **Leftovers travel with the folder.** The one visible difference from the move path, and
  the whole reason the page states the consequence in both states. They come from the
  **listing**, not `plan.skipped`, because `collect_files` drops subdirectories silently —
  and a subdirectory both blocks the `rmdir` and rides along on a rename, so using
  `skipped` would make the page promise a cleanup that cannot happen.
- **Hidden, not disabled, when it cannot apply — but the reason is still shown.**
  `core.season_rename_state` owns the wording and takes `target_exists` as an argument, so
  `build_plan` stays free of disk reads and every branch is testable without a library.
  `app.py` supplies the filesystem fact. "`Season 01` already exists, so this folder cannot
  be renamed onto it" is the sentence that explains why the expensive path is the only one
  on offer.
- **Asking for it when it does not apply is ignored, not refused** — a page left open while
  the folder changed underneath plans the move path instead of failing. `inputs` records
  the *gated* value, so the manifest says what the run did, not what the browser asked.
- **The confirm dialog's "skipped files stay exactly as they are" was a false assurance**
  under this path and now says "move with the folder" instead. The toggle itself stays in
  the main panel: a toggle in the dialog would re-plan and change the fingerprint the
  dialog exists to pin.
- **The sweep came back byte-identical** against `HEAD` over all 603 season folders
  (499 no-op, 55 proposing changes, 49 with no renameable files). Inert unless opted into.

## Second batches and the fill (added 2026-12-01)

- **A second batch used to restart at E01, silently.** Files moving into an existing
  `Season <nn>` were numbered from the browsed folder alone; the timecodes differ, so no
  name collided, `ok` was true and the notes were empty. Now `app.py` plans twice: once to
  learn `season_dir_target`, and — if that is an existing folder other than the browsed
  one — again with its file names as `target_entries`. Two passes on purpose: the target
  is decided in `core` alone. A folder renamed in place is its own target and gets no
  second pass (otherwise its numbered files would count twice).
- **The fill (user decision (a)):** with airings per episode > 1, the first recording
  after the last numbered episode completes that episode's group if it is short. This
  also changed the **mixed-folder** case, which used to start fresh after numbered files —
  deliberately, for consistency; the two old tests that pinned "start fresh" were updated.
  Inert at airings per episode = 1, which is what the sweep runs.
- **The sweep came back byte-identical** (2026-12-01, 503 no-op / 54 changes / 49 no
  files) — not because the change is a no-op but because the shape does not exist in the
  library yet: no show has a `Season YYYY` beside a real season folder, so nothing takes
  the second pass. It is proven by tests only (`test_merge.py`, second-batch section)
  until a real second batch happens. If the sweep ever differs here, the folders that
  differ must be ones whose target season folder already exists; any other is a bug.
- **Overwrite protection, stated precisely:** three guards (plan-time issue, pre-flight
  refusal, per-op `exists()` before `os.rename`) and never `os.replace`. The remaining gap
  is the microseconds between the last `exists()` and `os.rename`, which on POSIX does
  replace a file. `renameat2(RENAME_NOREPLACE)` would close it but is not in Python 3.8's
  stdlib and is untested on these NFS mounts. Pinned by
  `test_a_target_that_appears_after_preflight_is_never_overwritten`.

## Merging into another show folder (Phase 5, built 2026-12-01)

"Merge into show folder" moves a season into an existing **sibling** show folder. README has
the rules; the facts worth not rediscovering:

- **The destination is a bare folder name, never a path**, resolved as
  `show_dir.parent / name` and re-confined (a sibling can be a symlink — tested with one
  pointing into the other root). Checked on the VM 2026-12-01: every show folder in both
  roots sits directly under its root, each root is one `st_dev` (59 and 62), so siblings
  are the complete set of destinations and same-root holds by construction.
- **The candidate list comes from `/api/browse` on `show_parent`**, not a new endpoint, so
  confinement is the navigation code path. `/api/browse` skips per-child counts above 40
  children, so listing a 203-show root is one listing.
- **Picking a destination re-derives name/year/id from it** by *omitting* those keys from
  the payload (absent = derive). The files' agreed head is deliberately ignored in a merge:
  it is the old show's name. `derive_defaults(..., dest_show_dir)`.
- **What a merge empties, it removes — any season-folder form, then the show folder.** This
  widens the settled "only an emptied `Season YYYY` is removed" rule **for merges only**:
  outside a merge an emptied `Season 1` still stays. Without it the duplicate show folder
  never dies. `@eaDir` holds a folder open and the page names it.
- **`pick_season_dir` reuses an existing season folder in any spelling** and gates the
  folder-rename path the same way (`Season 2` present → no rename onto `Season 02`). The
  non-merge path does **not** do this — it still only looks at the browsed folder itself —
  and was left alone deliberately to keep the sweep byte-identical.
- **Non-merge fingerprints are pinned** to the values `HEAD` produced before Phase 5
  (`test_non_merge_fingerprints_are_unchanged_by_phase_5`), so a page left open across the
  deploy still executes. Merge fields are hashed only when set.
- **Cross-device is checked twice**: a plan issue in `app.py` (`_same_device`), and in
  pre-flight for the folder move as well as the file moves. Never a copy.
- **The NAS sync cost of a merge's folder rename is unmeasured.** Renaming a directory *in
  place* measured as a true rename (inode preserved); moving one into a **different parent**
  was never probed and may re-upload like a cross-directory file move. Measure with the
  same 64 MB probe method before a large merge if the tunnel matters.
- **Verified in a real browser** (local headless Chrome against a scratch library, not the
  VM): pick → inputs re-derive, season 2 → `Season 02` "created new", tick rename → folder
  moves, `Old Show` removed, `Season 01` untouched; undo from the result dialog restored the
  original tree exactly.

## The advisory tail check (added 2026-08-17)

`check_override` returns `(issues, warnings)`. The warning fires when a hand-typed name
does not contain the source's `tail_raw`.

- **Advisory, not blocking, and that is the whole design.** Retitling is legitimate —
  `S01E01 - Ambush` exists in this library — so dropping the tail cannot be an error. The
  thing being fixed is *silence*, not the edit.
- **Why it exists at all:** an edited row is the only place in the tool where a
  byte-preserved string gets retyped. Every other check (`empty`, separator, `.`/`..`,
  extension) accepts a wrong digit in a timecode without comment.
- **`PlannedFile.warnings` is deliberately absent from `Plan.ok`.** If a warning ever
  starts blocking a run, that is the bug — not the warning being too quiet.
- **Suppressed when the name is rejected outright**, because the derived name is used in
  that case and the observation would describe text that will not be applied.
- Rendered amber (`.row-warn`), distinct from red `.row-issue`: a row that looks blocked
  but is not is worse than no warning at all.

## History and logging

- The manifests **are** the activity history; `/api/runs` reads them back rather than
  keeping a second record that could disagree with what undo will do. `renames` counts
  applied `move` ops only, not the mkdir/rmdir bookkeeping around them.
- `inputs` was added to the manifest body **without bumping `MANIFEST_VERSION`**: it is
  simply absent from earlier manifests, which stay readable and undoable. Bumping would
  have discarded the undo record for runs that already happened.
- **A refusal writes no manifest**, so it is invisible to the history by design. The log
  is the only place to debug one. Logging goes to stderr and nowhere else — journald owns
  persistence once the Phase 4 unit exists, and a log file here would put file writing
  into `app.py`, which the pinned non-mutation test exists to prevent.
- `keep_runs` (config, default 200) prunes oldest-first after a successful run. Pruning
  can never fail a run: the files are already moved by the time it runs.

Phase 4 is deploy (`/opt/plex-renamer`, `/etc/plex-renamer/config.ini`, systemd unit,
port 8101) and proving it on a scratch copy first. Phase 5 (built) is destination show folders,
confined to the same root *and* same `st_dev`.

## Before the first real run

One pre-existing naming misfire is **fixed**; one remains. Neither was caught by the
60-folder sweep, and both were one confirmation away from happening:

- ~~**`Specials` is not season 0.**~~ **Fixed.** `parse_season_dir` returns `(0, False)`
  for `Specials`, and `season_dir_name` calls a newly created season-0 folder `Specials`
  rather than `Season 00`. The folder-left-alone rule then makes those folders no-ops.
  Sweep before/after: **81 → 56** folders proposing changes, all 25 of the difference
  being `Specials`, nothing new started. `Season 00` folders were already handled and are
  still never renamed.
- **A folder whose files disagree with each other falls back to the folder name.**
  By design (README). The one folder where it bites is `Star Wars The Clone Wars`, and the
  cause is **duplicate media, not naming**: every season holds two complete sets — a bare
  `.avi` rip (`… - S01E01.avi`) and a 1080p BluRay `.mkv` (`… (2008) - S01E01 - Ambush …`).
  No show-name/year choice leaves both alone, so whichever one you pick rewrites the other
  set: 125 changes as it stands, **141** if the folder is given `(2008)` — which also turns
  `Season 07` and `Specials` (bare set only, currently clean no-ops) into 16 and 9 changes.
  Nothing collides either way (the bare set has no tail and a different extension), so it
  is churn, not risk. It is the only show in the library with this shape. The real fix is
  deciding which set to keep; the renamer cannot help with that.

## Environment

| | |
|---|---|
| Tests | `.venv/bin/python -m pytest tests -q` (316 passing) |
| Push | `GIT_SSH_COMMAND='ssh -F ~/.ssh/config' git push` — remote uses the **`github-byuchino`** alias; `byuchino` is not this machine's default GitHub account |
| VM | `ssh handbrake-vm` (`brian@192.168.254.206`), **Python 3.8.10** |
| Roots | `/mnt/bama/volume1/TV Shows`, `/mnt/bama/volume1/Videos/KIKU` — both on the home NAS |

**Target Python 3.8**, not the local 3.12: no `X | Y` unions, no builtin generics in
runtime annotations. Syntax-check before deploying:

    cat app.py | ssh handbrake-vm 'python3 -c "import sys; compile(sys.stdin.read(),\"x\",\"exec\")"'

## The install (Phase 4, done 2026-08-17)

| | |
|---|---|
| Unit | `plex-renamer.service`, enabled, `User=brian` + `SupplementaryGroups=users` |
| Code | `/opt/plex-renamer/` with its **own** venv (`venv/bin/python`, flask 3.0.3, py3.8.10) |
| Config | `/etc/plex-renamer/config.ini` (root-owned, 644) |
| State | `/var/lib/plex-renamer/undo/` — manifests: undo records *and* history |
| Logs | journald: `journalctl -u plex-renamer -f` |
| Unit source | `deploy/plex-renamer.service` in this repo |

Redeploy after a change:

    scp -q app.py core.py config.py execute.py cli.py handbrake-vm:/opt/plex-renamer/
    scp -q templates/index.html handbrake-vm:/opt/plex-renamer/templates/
    ssh handbrake-vm 'sudo systemctl restart plex-renamer'

Facts worth not rediscovering:

- **`SupplementaryGroups=users` is load-bearing.** Without gid 100 the service browses the
  KIKU library and refuses every rename in it. See the group note below.
- **Hardening stops at `ProtectSystem=full` on purpose.** `strict`, or `PrivateMounts`,
  needs every configured root listed as `ReadWritePaths` — a footgun for a tool whose job
  is writing to those roots, and it breaks silently when a root is added. Verified that
  `full` does *not* block the NFS writes, by executing and undoing a real run through the
  service.
- **`Failed to attach … to compat systemd cgroup` in the journal is environmental**, not
  this unit: `transcode-dashboard` logs it 10 times too (cgroup v1/v2 hybrid on this
  Ubuntu 20.04 host). Ignore it.
- **`~/plex-renamer-preview/` is gone** (deleted 2026-08-17). It was the hand-started
  Phase 2/3 preview, superseded by the unit. If a note elsewhere still refers to it, that
  note is stale — there is one install now, `/opt/plex-renamer` under systemd, and one
  state dir, `/var/lib/plex-renamer/undo`.
- **Own venv, not `/opt/transcode/venv`.** The point is blast radius: a library-curation
  bug must not be able to break unattended transcoding.

## Watched state on rename: settled, will not be tested

Plex treats a rename as delete + add, so watched state and manual metadata edits probably
do not survive. **Accepted as lost (user decision, 2026-08-17)** — do not re-open it or
build anything to preserve it. The reasoning is what matters: the tool's primary case is
**freshly transcoded recordings in the timecode fallback layout**, which have never been
watched and carry no hand-made metadata, because nobody can play a file under a name Plex
could not match. There is no state there to preserve. Renaming an old already-watched
episode will probably cost its watched flag; that is a known price.

## Things that cost real time to learn

- **Flask runs without debug, so Jinja does not reload a changed template.** A screenshot
  after editing `templates/index.html` shows the *previous* page. Restart the process
  before concluding the page is broken.
- **After any change to naming, re-run the real-library sweep.** Point `/api/plan` at
  real season folders and count how many propose changes. The bar on the original ~60
  folder subset is 58 no-ops, 1 folder with no renameable files, and 1 genuine fix
  (`S06e01` → `S06E01`). This is the only check that catches "proposes renaming the
  entire library". Three rules exist because of it, all in README: tails preserved
  byte-for-byte, show name/year defaulting from the files, and leaving a correctly-
  numbered season folder alone.
- **The sweep is stronger run over both roots and diffed against `HEAD`.** The script now
  lives in the repo as `deploy/sweep.py` — copy the repo *and* a `git archive HEAD` export
  to `/tmp` on the VM, run both, `diff`. Needs `PYTHONPATH=.` and
  `/opt/plex-renamer/venv/bin/python`; the NAS roots are not mounted locally. Current
  baseline over all 606 season folders (2026-12-01): **502 no-op, 55 proposing changes
  (1094 files), 49 with no renameable files.** The absolute numbers are not the check — a byte-identical
  diff against the pre-change code is.
- **`os.access` is unusable on these NFS mounts — never permission-check with it.**
  DSM's NFSv4.1 export answers `access(2)` itself, and reports `W_OK` **false** for a
  directory that is mode 777, owned by the asking uid, and which `open(...,"w")` succeeds
  on. `execute.py`'s pre-flight trusted it and refused every plan on the whole KIKU
  library with "Cannot write to …". `_writable()` now probes by creating and unlinking a
  dot-file, which is the only answer that means anything. Found by the first scratch-copy
  run on 2026-08-17 — this is exactly the class of bug that run exists to catch, and no
  amount of local tmp_path testing would have shown it.
- **Duplicate episode numbers are legitimate.** Most KIKU series are broadcast twice and
  Plex records both. This is a neutral note, never an error — blocking on it would reject
  the correct plan for a whole library.
- **The VM needs group `users` (gid 100) to write to the KIKU tree.** Fixed 2026-08-17
  with `sudo usermod -aG users brian`; the tree is mode 775 owned by a DSM uid the VM does
  not have. A process must be restarted to pick the group up. This lives on the VM, not in
  git — **a rebuilt VM needs it again**. Undo: `sudo gpasswd -d brian users`.
- **The NAS sync re-transfers a season-folder move. Corrected 2026-08-17 — the earlier
  "renaming is safe with respect to the sync" note was true only of the narrow case it
  was tested on.** What is now known:
  - A rename **within one directory** propagates as a true rename (verified: inode
    preserved on the receiving side, nothing in the recycle bin). This is the case the
    original note measured.
  - A move **into a different season folder** does not. Observed on the real
    `Nagatan and Aoto` run: the remote deleted `Season 2026` and re-uploaded all ten
    files from `Season 01` — **4.6 GB over the WireGuard tunnel for a rename.** The sync
    does not correlate a file appearing in a new directory with one vanishing from
    another, and the emptied-`Season YYYY` cleanup removes the source out from under it.

  This matters because the cross-directory move is the tool's **primary** operation: the
  whole point of the timecode/`Season YYYY` fallback case is moving files into a real
  season folder. Budget the transfer before a bulk run on a large folder, and prefer
  doing them when the tunnel is not otherwise busy.

  **Measured 2026-08-17** with a 64 MB probe in `/mnt/bama/volume1/Videos/`, reading the
  inode on the receiving side via the VM's `/mnt/pippa` mount of the condo NAS:

  | Operation | Remote inode | Settled in | Verdict |
  |---|---|---|---|
  | Rename file **within** a directory | preserved | 12 s | true rename |
  | Rename the **directory** itself | **preserved** | 18 s | **true rename** |
  | Move file **across** directories | changed | 49 s | delete + re-upload |

  Baseline upload of the same 64 MB was 57 s, so 49 s is a full re-transfer and 12–18 s
  is metadata only. The three cases are directly comparable and the signal is
  unambiguous.

  **The mitigation is built** — see the section below.

  Sync is two-way, is event-driven and quick to react, and does **not** propagate POSIX
  permissions. **Both roots sync**, not just KIKU: `TV Shows` is mirrored to the condo box
  as well (confirmed 2026-08-17), so the transfer cost is not a KIKU-only concern.
- **Do not restart the transcode services** (`transcode-watcher`) casually — it kills any
  in-progress local encode. That project is a separate repo at `/home/brian/handbrake`;
  this tool never touches its `jobs.db`.

## Before touching real files

Prove it on a scratch copy of one season first, then a single-file test to see whether
Plex preserves watched state across a rename (still unknown, and accepted as a risk).
