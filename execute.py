"""The one module in this repo that changes the filesystem.

core.py decides what the names should be; this module decides nothing. It takes
a finished Plan, refuses it outright if anything about it is wrong, writes an
undo manifest, and only then starts moving files.

Four properties are deliberate:

* **Validate everything, then act.** A set of renames is explicitly not atomic
  (README), so the only defence against a half-renamed season is to check the
  whole set up front and report per-file afterwards.
* **The manifest is written before the first move**, and a manifest that cannot
  be written refuses the whole run. A move with no record of how to reverse it
  is the one outcome worth aborting for.
* **Order is computed, not assumed.** core.order_moves sequences chains so no
  rename lands on a file that has not moved yet.
* **The manifest is an ordered op log, undone in reverse.** That is what lets a
  show-folder rename — which changes the parent of every path already recorded
  — be part of the same run: undo puts the folder back first, and the recorded
  file paths are valid again.

Targets Python 3.8 (the deployment VM).
"""
from __future__ import annotations

import binascii
import json
import logging
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import core
from config import OutsideRoots, resolve_within_roots

# Bumped only for a change that an older reader could misinterpret. `inputs`
# was added to the body afterwards and is simply absent from earlier manifests,
# which stay readable and undoable — losing the undo record for a run that
# already happened would be a real cost for a cosmetic gain.
MANIFEST_VERSION = 1

log = logging.getLogger(__name__)

OP_MKDIR = "mkdir"       # a season folder this run created
OP_MOVE = "move"         # a file rename
OP_RMDIR = "rmdir"       # the emptied source season folder
OP_MOVE_DIR = "move_dir"  # the opt-in show folder rename
# The opt-in season folder rename. A distinct tag rather than a second
# OP_MOVE_DIR: _final_paths has to tell the two apart to report where the run
# ended up, and one tag meaning two different containers is how that goes wrong
# quietly. An older build reading a manifest with this op refuses to reverse
# that one op rather than misreading it, which is the safe direction.
OP_MOVE_SEASON_DIR = "move_season_dir"


class ManifestError(Exception):
    """A manifest that cannot be found, read, or trusted."""


@dataclass
class Operation:
    """One filesystem change, planned before it happens and stamped afterwards.

    `applied` is what actually took place, not what was intended — undo walks
    only the ops that succeeded, so a run that failed halfway reverses exactly
    the part that landed.
    """
    op: str
    src: Optional[str] = None
    dst: Optional[str] = None
    applied: bool = False
    error: Optional[str] = None

    def to_json(self) -> Dict[str, Any]:
        return {"op": self.op, "from": self.src, "to": self.dst,
                "applied": self.applied, "error": self.error}

    @classmethod
    def from_json(cls, d: Dict[str, Any]) -> "Operation":
        if not isinstance(d, dict) or not d.get("op"):
            raise ManifestError("manifest contains an entry with no operation")
        return cls(op=str(d["op"]), src=d.get("from"), dst=d.get("to"),
                   applied=bool(d.get("applied")), error=d.get("error"))


@dataclass
class Result:
    """What a run did, per operation. Serialised straight to the browser."""
    ops: List[Operation] = field(default_factory=list)
    # Non-empty means nothing was touched at all: pre-flight said no.
    refused: List[str] = field(default_factory=list)
    manifest: Optional[str] = None
    season_dir: Optional[str] = None
    show_dir: Optional[str] = None

    @property
    def ok(self) -> bool:
        return not self.refused and not any(o.error for o in self.ops)

    @property
    def applied_count(self) -> int:
        return sum(1 for o in self.ops if o.applied)

    def to_json(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "refused": self.refused,
            "manifest": self.manifest,
            "season_dir": self.season_dir,
            "show_dir": self.show_dir,
            "applied": self.applied_count,
            "ops": [o.to_json() for o in self.ops],
            "errors": [o.error for o in self.ops if o.error],
        }


# ── Pre-flight ─────────────────────────────────────────────────────────────

def _nearest_existing(path: Path) -> Path:
    """The deepest ancestor of `path` that exists — where a not-yet-created
    destination inherits its device and its writability from."""
    p = path
    while not p.exists() and p.parent != p:
        p = p.parent
    return p


def _writable(path: Path) -> bool:
    """Whether a directory can actually be written to — tested by writing.

    `os.access` is not usable here. Both libraries are NFS exports, and on NFS
    access(2) is answered by the server's own permission evaluation rather than
    from the mode bits the client can see. This DSM export reports W_OK false
    for a directory that is mode 777, owned by the very uid asking, and which a
    plain open()-for-write succeeds on — so trusting it refused a perfectly
    valid plan on the whole KIKU library. Found by the first scratch-copy run
    (Phase 4); it is the reason that run exists.

    So: create a file and remove it. That is the only answer that means
    anything, and it is what the rename is about to need anyway. The probe is
    a dot-file with a random suffix so a concurrent request cannot collide with
    it, and it is unlinked immediately.
    """
    probe = path / ".plex-renamer-write-probe-{}".format(
        binascii.hexlify(os.urandom(6)).decode("ascii"))
    try:
        with probe.open("w"):
            pass
    except OSError:
        return False
    try:
        probe.unlink()
    except OSError:
        # Written but not removable is still writable, which is what was asked.
        pass
    return True


def _show_dir_to_rename(plan: core.Plan) -> Optional[Path]:
    """The show folder as it stands, when the opt-in rename would change it.

    Taken from the season target's parent rather than from a file, so it is
    known even for a plan whose file list is empty. Both forms of
    season_dir_target — the folder as browsed, or a new 'Season nn' beside it —
    sit directly under the show folder.
    """
    if plan.show_dir_target is None or plan.season_dir_target is None:
        return None
    current = plan.season_dir_target.parent
    return None if current == plan.show_dir_target else current


def preflight(plan: core.Plan, roots: Sequence[Path]) -> List[str]:
    """Every reason not to run this plan. Empty means go.

    Deliberately re-checks things core.py already checked. core validated the
    plan the browser was shown; this validates the plan about to be applied,
    against the filesystem as it is right now.
    """
    problems: List[str] = []
    problems.extend(plan.issues)
    for f in plan.files:
        for issue in f.issues:
            problems.append("{}: {}".format(f.source.name, issue))

    show_dir = _show_dir_to_rename(plan)
    if not plan.moves and show_dir is None and plan.season_dir_rename_to is None:
        problems.append("Nothing to rename — no file would change.")
        return problems

    # Root confinement, again. The browser supplies the folder and the typed
    # names, so every path that is about to be written is re-checked here
    # rather than trusted because /api/plan already looked at it.
    candidates: List[Path] = []
    for src, dst in plan.moves:
        candidates.extend((src, dst))
    if plan.season_dir_target is not None:
        candidates.append(plan.season_dir_target)
    if plan.season_dir_rename_to is not None:
        candidates.append(plan.season_dir_rename_to)
    if show_dir is not None:
        candidates.extend((show_dir, plan.show_dir_target))
    if plan.dest_show_dir is not None:
        candidates.extend((plan.dest_show_dir, plan.source_show_dir))
    for path in candidates:
        try:
            resolve_within_roots(path, roots)
        except OutsideRoots as e:
            problems.append(str(e))

    dest = plan.season_dir_target
    sources = set(pf.source for pf in plan.files)
    for src, dst in plan.moves:
        if not src.is_file():
            problems.append("{} is no longer there.".format(src.name))
        if dst.exists() and dst not in sources:
            problems.append("{} already exists.".format(dst.name))

    # Both ends must be writable, and on one filesystem: the two libraries are
    # separate NFS exports, so os.rename between them fails with EXDEV even
    # though they live on the same NAS volume (README).
    if dest is not None and plan.moves:
        anchor = _nearest_existing(dest)
        if not _writable(anchor):
            problems.append("Cannot write to {}.".format(anchor))
        for parent in sorted(set(src.parent for src, _ in plan.moves)):
            if not _writable(parent):
                problems.append("Cannot write to {}.".format(parent))
            elif _device(parent) != _device(anchor):
                problems.append(
                    "{} and {} are on different filesystems; a rename between "
                    "them is not possible.".format(parent, anchor))

    # The cheap path. /api/plan only offers it when the target is free, but the
    # folder can appear between reading the page and clicking Rename, and a
    # rename onto an existing directory is exactly the case os.rename does NOT
    # refuse on POSIX when the target is an empty dir — so this is a refusal,
    # not a fallback to the move path. Silently doing the other operation is
    # what the fingerprint exists to prevent.
    if plan.season_dir_rename_to is not None:
        if plan.season_dir_rename_to.exists():
            problems.append("A folder named {} already exists.".format(
                plan.season_dir_rename_to.name))
        if not _writable(plan.season_dir_target.parent):
            problems.append("Cannot write to {}.".format(
                plan.season_dir_target.parent))
        # A merge moves the folder into a different show folder. Both ends have
        # to be writable and on one filesystem — refused, never copied: the
        # alternative to os.rename across devices is copying multi-GB files.
        new_parent = plan.season_dir_rename_to.parent
        if new_parent != plan.season_dir_target.parent:
            if not new_parent.is_dir():
                problems.append("{} is no longer there.".format(new_parent))
            elif not _writable(new_parent):
                problems.append("Cannot write to {}.".format(new_parent))
            elif _device(new_parent) != _device(plan.season_dir_target):
                problems.append(
                    "{} and {} are on different filesystems; a rename between "
                    "them is not possible.".format(plan.season_dir_target,
                                                   new_parent))

    if plan.dest_show_dir is not None and not plan.dest_show_dir.is_dir():
        problems.append("The destination {} is no longer there.".format(
            plan.dest_show_dir))

    if show_dir is not None:
        if plan.show_dir_target.exists():
            problems.append("A folder named {} already exists.".format(
                plan.show_dir_target.name))
        if not _writable(show_dir.parent):
            problems.append("Cannot write to {}.".format(show_dir.parent))

    return problems


def _device(path: Path) -> Optional[int]:
    try:
        return os.stat(str(path)).st_dev
    except OSError:
        return None


# ── Planning the operations ────────────────────────────────────────────────

def plan_operations(plan: core.Plan) -> List[Operation]:
    """The whole run as an ordered op log.

    Files first, then containers (CLAUDE.md): the show-folder rename goes last
    because it invalidates every path recorded above it, and undo walks the log
    backwards so that resolves itself.
    """
    ops: List[Operation] = []
    dest = plan.season_dir_target
    if dest is not None and not dest.exists():
        ops.append(Operation(op=OP_MKDIR, dst=str(dest)))

    for src, dst in core.order_moves(plan.moves):
        ops.append(Operation(op=OP_MOVE, src=str(src), dst=str(dst)))

    # The source folder, if the files left it entirely. Only the 'Season YYYY'
    # fallback form is cleaned up: a real 'Season 1' emptied by a season change
    # is left in place, since an empty folder is harmless and removing one the
    # user did not ask about is not (README).
    #
    # A merge is the exception, and only for folders it empties: moving a
    # season out of a show folder IS asking for it to go, and leaving an empty
    # 'Season 1' behind would keep the duplicate show folder alive. Like every
    # rmdir here, it only happens if the folder is empty when the op runs.
    merging = plan.dest_show_dir is not None
    if plan.files:
        source_dir = plan.files[0].source.parent
        _, was_year = core.parse_season_dir(source_dir.name)
        if (was_year or merging) and dest is not None and dest != source_dir:
            ops.append(Operation(op=OP_RMDIR, dst=str(source_dir)))

    # The season folder itself, when the cheap path was opted into. After the
    # files above, for the same reason the show rename is last: it invalidates
    # every path recorded before it, and undo walks the log backwards. Before
    # the show rename, since this folder lives inside that one.
    if plan.season_dir_rename_to is not None:
        ops.append(Operation(op=OP_MOVE_SEASON_DIR,
                             src=str(plan.season_dir_target),
                             dst=str(plan.season_dir_rename_to)))

    # The show folder a merge leaves behind, if the season was all it held.
    # Last, after everything that could still be inside it has left; undo
    # walks backwards, so it recreates this folder before anything returns.
    if merging and plan.source_show_dir is not None:
        ops.append(Operation(op=OP_RMDIR, dst=str(plan.source_show_dir)))

    show_dir = _show_dir_to_rename(plan)
    if show_dir is not None:
        ops.append(Operation(op=OP_MOVE_DIR, src=str(show_dir),
                             dst=str(plan.show_dir_target)))
    return ops


def _final_paths(plan: core.Plan, ops: Sequence[Operation]):
    """Where the season and show folder end up, for the page to navigate to."""
    season = plan.season_dir_target
    show = season.parent if season is not None else None
    for op in ops:
        if op.op == OP_MOVE_SEASON_DIR:
            # Renamed in place, or into another show folder for a merge; the
            # show folder above it may still be renamed by a later op.
            season = Path(op.dst)
            show = season.parent
        elif op.op == OP_MOVE_DIR:
            show = Path(op.dst)
            if season is not None:
                season = show / season.name
    return season, show


# ── Running it ─────────────────────────────────────────────────────────────

def _manifest_name(fingerprint: str, undo_dir: Path,
                   now: Optional[float] = None) -> str:
    """Sortable timestamp plus the plan it came from.

    Suffixed if that name is taken: two runs of the same plan within one second
    is unlikely, but overwriting the record of how to reverse the first one is
    not an acceptable way to find out.
    """
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(now))
    base = "{}-{}".format(stamp, fingerprint)
    name = base + ".json"
    n = 2
    while (Path(undo_dir) / name).exists():
        name = "{}-{}.json".format(base, n)
        n += 1
    return name


def _write_manifest(path: Path, body: Dict[str, Any]) -> None:
    tmp = path.with_name(path.name + ".part")
    with tmp.open("w") as fh:
        json.dump(body, fh, indent=2, sort_keys=True)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(str(tmp), str(path))


def _manifest_body(plan: core.Plan, ops: Sequence[Operation],
                   season_dir: Optional[Path],
                   inputs: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """The manifest is both the undo record and the activity history, so it
    carries the inputs the run was made with. Without them a past run is a list
    of paths with no way to tell what was asked for."""
    return {
        "version": MANIFEST_VERSION,
        "created": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "fingerprint": plan.fingerprint(),
        "season_dir": str(season_dir) if season_dir else None,
        "inputs": dict(inputs or {}),
        "undone": False,
        "operations": [o.to_json() for o in ops],
    }


def execute_plan(plan: core.Plan, roots: Sequence[Path], undo_dir: Path,
                 now: Optional[float] = None,
                 inputs: Optional[Dict[str, Any]] = None,
                 keep_runs: int = 0) -> Result:
    """Apply a plan. The only entry point that moves a real file.

    Refuses without touching anything if pre-flight finds a problem or the undo
    manifest cannot be written. Past that point it keeps going and reports per
    operation: a failure on one file is not a reason to leave the rest of a
    season half-renamed under two conventions.

    A refusal is logged and leaves no manifest, deliberately: 'a manifest
    exists' has to keep meaning 'something happened', which is what undo and
    the history list both read it as. The log is where refusals live, and it is
    the only place they can be debugged from.
    """
    problems = preflight(plan, roots)
    if problems:
        log.warning("execute REFUSED for %s: %s",
                    plan.season_dir_target, "; ".join(problems))
        return Result(refused=problems)

    ops = plan_operations(plan)
    # Where the files came from, so undo can send the page back to the folder
    # the run started in rather than to one that no longer exists.
    source_season = (plan.files[0].source.parent if plan.files
                     else plan.season_dir_target)
    manifest_name = None
    try:
        Path(undo_dir).mkdir(parents=True, exist_ok=True)
        manifest_name = _manifest_name(plan.fingerprint(), undo_dir, now)
        manifest_path = Path(undo_dir) / manifest_name
        _write_manifest(manifest_path,
                        _manifest_body(plan, ops, source_season, inputs))
    except OSError as e:
        log.error("execute REFUSED for %s: no undo manifest (%s)",
                  source_season, e)
        return Result(refused=[
            "Could not write the undo manifest to {} ({}). Nothing was "
            "renamed.".format(Path(undo_dir) / (manifest_name or ""), e)])

    log.info("execute START %s -> %s: %d operation(s), manifest %s",
             source_season, plan.season_dir_target, len(ops), manifest_name)
    for op in ops:
        _apply(op)

    season, show = _final_paths(plan, ops)
    result = Result(ops=ops, manifest=manifest_name,
                    season_dir=str(season) if season else None,
                    show_dir=str(show) if show else None)
    # Rewrite with what actually happened, so undo reverses the real run. A
    # crash before this leaves the planned log in place, which undo treats as
    # 'try each op and skip whatever is not there'.
    try:
        _write_manifest(manifest_path,
                        _manifest_body(plan, ops, source_season, inputs))
    except OSError:
        pass
    _log_ops("execute", result)
    prune_runs(undo_dir, keep_runs)
    return result


def _log_ops(what: str, result: Result) -> None:
    """One summary line, plus a line per failure. Failures are logged
    individually because 'nine of ten applied' is not debuggable on its own."""
    log.info("%s DONE %s: %d/%d applied%s", what, result.season_dir,
             result.applied_count, len(result.ops),
             "" if result.ok else ", WITH ERRORS")
    for op in result.ops:
        if op.error:
            log.warning("%s FAILED %s: %s -> %s: %s", what, op.op,
                        op.src, op.dst, op.error)


def prune_runs(undo_dir: Path, keep: int) -> List[str]:
    """Drop the oldest manifests beyond `keep`, returning what was removed.

    Manifest names begin with a sortable UTC timestamp, so oldest-first is a
    plain name sort. Pruning is strictly by age and ignores whether a run was
    undone: once a run is `keep` runs old, offering to reverse it is a worse
    idea than forgetting it. 0 disables pruning.

    Never allowed to break a run that already succeeded — the files are already
    moved and the manifest is already written by the time this is called.
    """
    if keep <= 0:
        return []
    try:
        names = sorted(p.name for p in Path(undo_dir).iterdir()
                       if p.is_file() and p.name.endswith(".json"))
    except OSError:
        return []
    removed: List[str] = []
    for name in names[:-keep] if len(names) > keep else []:
        try:
            (Path(undo_dir) / name).unlink()
            removed.append(name)
        except OSError:
            pass
    if removed:
        log.info("pruned %d old manifest(s), keeping %d", len(removed), keep)
    return removed


def _apply(op: Operation) -> None:
    try:
        if op.op == OP_MKDIR:
            Path(op.dst).mkdir(parents=True, exist_ok=True)
        elif op.op in (OP_MOVE, OP_MOVE_DIR, OP_MOVE_SEASON_DIR):
            src, dst = Path(op.src), Path(op.dst)
            if not src.exists():
                op.error = "{} is no longer there".format(src.name)
                return
            # Never os.replace: a destination that appeared since pre-flight
            # must fail the one file, not silently overwrite it.
            if dst.exists():
                op.error = "{} already exists".format(dst.name)
                return
            os.rename(str(src), str(dst))
        elif op.op == OP_RMDIR:
            path = Path(op.dst)
            if not path.exists():
                return
            if any(path.iterdir()):
                # Something else lives here — a sidecar, a skipped file, or a
                # recording that failed to move. Left alone by design.
                return
            path.rmdir()
        else:
            op.error = "unknown operation {}".format(op.op)
            return
        op.applied = True
    except OSError as e:
        op.error = str(e)


# ── History ────────────────────────────────────────────────────────────────

@dataclass
class RunSummary:
    """One past run, for the history list.

    Built from the manifest, which is written before the first move — so the
    history is not a second record that could disagree with the undo record.
    It is the undo record, read back.
    """
    manifest: str
    created: Optional[str] = None
    season_dir: Optional[str] = None
    fingerprint: Optional[str] = None
    inputs: Dict[str, Any] = field(default_factory=dict)
    renames: int = 0
    applied: int = 0
    total: int = 0
    errors: int = 0
    undone: bool = False
    undone_at: Optional[str] = None

    @property
    def undoable(self) -> bool:
        return not self.undone and self.applied > 0

    def to_json(self) -> Dict[str, Any]:
        return {
            "manifest": self.manifest,
            "created": self.created,
            "season_dir": self.season_dir,
            "fingerprint": self.fingerprint,
            "inputs": self.inputs,
            "renames": self.renames,
            "applied": self.applied,
            "total": self.total,
            "errors": self.errors,
            "undone": self.undone,
            "undone_at": self.undone_at,
            "undoable": self.undoable,
        }


def summarise_manifest(name: str, body: Dict[str, Any]) -> RunSummary:
    ops = [o for o in (body.get("operations") or []) if isinstance(o, dict)]
    return RunSummary(
        manifest=name,
        created=body.get("created"),
        season_dir=body.get("season_dir"),
        fingerprint=body.get("fingerprint"),
        inputs=body.get("inputs") or {},
        # What the user thinks of as 'files renamed', as opposed to the mkdir
        # and rmdir bookkeeping around it.
        renames=sum(1 for o in ops if o.get("op") == OP_MOVE and o.get("applied")),
        applied=sum(1 for o in ops if o.get("applied")),
        total=len(ops),
        errors=sum(1 for o in ops if o.get("error")),
        undone=bool(body.get("undone")),
        undone_at=body.get("undone_at"),
    )


def list_runs(undo_dir: Path, limit: int = 50) -> List[RunSummary]:
    """Every run still on disk, newest first.

    A manifest that cannot be read is skipped rather than raised: one corrupt
    file must not take the whole history page down, which is exactly when you
    would be looking at it.
    """
    try:
        names = sorted((p.name for p in Path(undo_dir).iterdir()
                        if p.is_file() and p.name.endswith(".json")),
                       reverse=True)
    except OSError:
        return []
    out: List[RunSummary] = []
    for name in names:
        if len(out) >= limit:
            break
        try:
            body = load_manifest(name, undo_dir)
        except ManifestError as e:
            log.warning("skipping unreadable manifest %s: %s", name, e)
            continue
        out.append(summarise_manifest(name, body))
    return out


# ── Undo ───────────────────────────────────────────────────────────────────

def load_manifest(name: str, undo_dir: Path) -> Dict[str, Any]:
    """Read a manifest by bare filename.

    The name arrives from a browser, so it is a filename and nothing else: a
    path segment here would read JSON from anywhere on the disk and then be
    handed to os.rename.
    """
    if not name or "/" in name or "\\" in name or "\0" in name or name in (".", ".."):
        raise ManifestError("not a manifest name: {!r}".format(name))
    if not name.endswith(".json"):
        raise ManifestError("not a manifest name: {!r}".format(name))
    path = Path(undo_dir) / name
    if Path(path.name) != Path(name) or not path.is_file():
        raise ManifestError("no such undo manifest: {}".format(name))
    try:
        with path.open() as fh:
            body = json.load(fh)
    except (OSError, ValueError) as e:
        raise ManifestError("cannot read {}: {}".format(name, e))
    if not isinstance(body, dict) or body.get("version") != MANIFEST_VERSION:
        raise ManifestError("{} is not a version {} manifest".format(
            name, MANIFEST_VERSION))
    return body


def undo(name: str, undo_dir: Path, roots: Sequence[Path]) -> Result:
    """Reverse a run.

    The forward order guarantees no move lands on an occupied name; applying
    the inverses in reverse order therefore walks back through states that
    genuinely existed, which is why chains and parked cycles come apart
    correctly without any special handling here.
    """
    body = load_manifest(name, undo_dir)
    if body.get("undone"):
        log.warning("undo REFUSED %s: already undone", name)
        return Result(refused=["{} has already been undone.".format(name)],
                      manifest=name)

    ops = [Operation.from_json(d) for d in (body.get("operations") or [])]
    applied = [o for o in ops if o.applied]
    if not applied:
        log.warning("undo REFUSED %s: no completed changes recorded", name)
        return Result(refused=["{} recorded no completed changes.".format(name)],
                      manifest=name)

    # A manifest is a file full of paths that will be handed to os.rename, and
    # it outlives the config it was written under. Re-confine every one of them.
    for op in applied:
        for raw in (op.src, op.dst):
            if raw is None:
                continue
            try:
                resolve_within_roots(raw, roots)
            except OutsideRoots as e:
                log.warning("undo REFUSED %s: %s", name, e)
                return Result(refused=[str(e)], manifest=name)

    log.info("undo START %s: reversing %d operation(s)", name, len(applied))
    reversed_ops: List[Operation] = []
    for op in reversed(applied):
        if op.op in (OP_MOVE, OP_MOVE_DIR, OP_MOVE_SEASON_DIR):
            back = Operation(op=op.op, src=op.dst, dst=op.src)
        elif op.op == OP_MKDIR:
            back = Operation(op=OP_RMDIR, dst=op.dst)
        elif op.op == OP_RMDIR:
            back = Operation(op=OP_MKDIR, dst=op.dst)
        else:
            back = Operation(op=op.op, src=op.src, dst=op.dst,
                             error="cannot reverse {}".format(op.op))
            reversed_ops.append(back)
            continue
        _apply(back)
        reversed_ops.append(back)

    result = Result(ops=reversed_ops, manifest=name)
    season = body.get("season_dir")
    result.season_dir = season
    result.show_dir = str(Path(season).parent) if season else None
    _log_ops("undo", result)
    if result.ok:
        body["undone"] = True
        body["undone_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        try:
            _write_manifest(Path(undo_dir) / name, body)
        except OSError:
            pass
    return result
