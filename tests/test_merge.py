"""Phase 5: merging a season into an existing show folder.

The shape being tested is the real one that prompted it: a 'Season 2026'
fallback folder under a duplicate show folder, merged into the show folder that
already holds Season 01 — which must come through untouched whatever happens.

Across all three layers, because each one owns part of the rule: core decides
where things go, app.py confines the destination and supplies the disk facts,
execute.py refuses what the disk will not allow and removes what the merge
emptied.
"""
import os
from pathlib import Path

import pytest

import app as app_module
import core
import execute
from app import create_app
from config import Config

TIMECODES = ["2026-06-22 23 00 00", "2026-06-29 23 00 00"]
OLD = "Old Show (2026)"
NEW = "Existing Show (2024) {tvdb-111}"


@pytest.fixture
def lib(tmp_path):
    root = (tmp_path / "TV Shows").resolve()
    season = root / OLD / "Season 2026"
    season.mkdir(parents=True)
    for tc in TIMECODES:
        (season / "Old Show (2026) - {}.mp4".format(tc)).touch()
    s1 = root / NEW / "Season 01"
    s1.mkdir(parents=True)
    (s1 / "Existing Show (2024) - S01E01 - Pilot.mkv").write_text("keep me")
    return root, season


@pytest.fixture
def undo_dir(tmp_path):
    return tmp_path / "undo"


def merge_plan(folder, dest, **kw):
    kw.setdefault("show_name", "Existing Show")
    kw.setdefault("year", "2024")
    kw.setdefault("season", 2)
    return core.build_plan(
        season_dir=folder, entries=sorted(folder.iterdir()),
        dest_show_dir=dest,
        dest_entries=[p.name for p in dest.iterdir() if p.is_dir()] if dest else [],
        **kw)


def snapshot(root):
    return sorted((str(p.relative_to(root)),
                   p.read_text() if p.is_file() else None)
                  for p in root.rglob("*"))


def expected_names():
    return ["Existing Show (2024) - S02E0{} - {}.mp4".format(i + 1, tc)
            for i, tc in enumerate(TIMECODES)]


# ── core ───────────────────────────────────────────────────────────────────

def test_pick_season_dir_reuses_an_existing_folder_in_any_spelling():
    show = Path("/x/Show")
    assert core.pick_season_dir(show, 2, ["Season 02"]) == show / "Season 02"
    assert core.pick_season_dir(show, 2, ["Season 2"]) == show / "Season 2"
    assert core.pick_season_dir(show, 2, ["Season 1"]) == show / "Season 02"
    assert core.pick_season_dir(show, 0, ["Specials"]) == show / "Specials"
    # The spelling this tool would create wins over a looser match.
    assert core.pick_season_dir(show, 2, ["Season 2", "Season 02"]) == show / "Season 02"
    # A year folder is never "season 2026".
    assert core.pick_season_dir(show, 1, ["Season 2026"]) == show / "Season 01"


def test_merge_targets_the_destination_and_names_files_after_it(lib):
    root, season = lib
    plan = merge_plan(season, root / NEW)
    assert plan.ok
    assert plan.season_dir_target == root / NEW / "Season 02"
    assert [f.target.name for f in plan.files] == expected_names()
    assert plan.dest_show_dir == root / NEW
    assert plan.source_show_dir == root / OLD


def test_a_merge_never_renames_the_destination(lib):
    root, season = lib
    plan = merge_plan(season, root / NEW, rename_show_dir=True)
    assert plan.show_dir_target is None


def test_merging_into_its_own_show_folder_is_no_merge(lib):
    root, season = lib
    plan = merge_plan(season, root / OLD)
    assert plan.dest_show_dir is None
    assert plan.season_dir_target == root / OLD / "Season 02"


def test_non_merge_fingerprints_are_unchanged_by_phase_5():
    """Pinned against the values HEAD produced before merges existed: a plan
    confirmed in a page open across the deploy must still execute."""
    s = Path("/nolib/TV Shows/Old Show (2026)/Season 2026")
    entries = [s / "Old Show (2026) - 2026-06-22 23 00 00.mp4",
               s / "Old Show (2026) - 2026-06-29 23 00 00.mp4"]
    kw = dict(season_dir=s, entries=entries, show_name="Old Show", year="2026",
              season=2)
    assert core.build_plan(**kw).fingerprint() == "13e3162868cf2111"
    assert core.build_plan(rename_season_dir=True, **kw).fingerprint() == "9c2a37d550e4a795"


def test_a_merge_fingerprints_differently_from_the_same_moves_without_it(lib):
    root, season = lib
    merged = merge_plan(season, root / NEW)
    assert merged.fingerprint() != merge_plan(season, None).fingerprint()


def test_merge_defaults_come_from_the_destination_not_the_files(lib):
    root, season = lib
    # Episodic files that all agree on the OLD name would normally win.
    for p in list(season.iterdir()):
        p.unlink()
    (season / "Old Show (2026) - S01E01.mp4").touch()
    d = core.derive_defaults(season, sorted(season.iterdir()), root / NEW)
    assert (d.show_name, d.year, d.ident, d.ident_source) == (
        "Existing Show", "2024", "111", "tvdb")
    # Without a destination the files still set the baseline, as before.
    assert core.derive_defaults(season, sorted(season.iterdir())).show_name == "Old Show"


def test_merge_folder_rename_moves_the_folder_into_the_destination(lib):
    root, season = lib
    plan = merge_plan(season, root / NEW, rename_season_dir=True)
    assert plan.season_dir_target == season
    assert plan.season_dir_rename_to == root / NEW / "Season 02"
    assert all(f.target.parent == season for f in plan.files)


def test_season_rename_state_while_merging():
    ok, _ = core.season_rename_state("Season 2026", 2, False, merging=True)
    assert ok
    ok, why = core.season_rename_state("Season 2026", 2, True, merging=True)
    assert not ok and "destination already has a folder for season 2" in why
    # A real season folder is still never moved whole, merge or not.
    ok, why = core.season_rename_state("Season 02", 2, False, merging=True)
    assert not ok and "Only a" in why


# ── execute ────────────────────────────────────────────────────────────────

def test_merge_moves_files_in_and_removes_the_emptied_show_folder(lib, undo_dir):
    root, season = lib
    before = snapshot(root)
    result = execute.execute_plan(merge_plan(season, root / NEW), [root], undo_dir)
    assert result.ok, result.refused
    assert sorted(p.name for p in (root / NEW / "Season 02").iterdir()) == expected_names()
    assert (root / NEW / "Season 01" / "Existing Show (2024) - S01E01 - Pilot.mkv"
            ).read_text() == "keep me"
    assert not (root / OLD).exists()
    assert result.season_dir == str(root / NEW / "Season 02")
    assert result.show_dir == str(root / NEW)

    undone = execute.undo(result.manifest, undo_dir, [root])
    assert undone.ok
    assert snapshot(root) == before


def test_merge_lands_in_an_existing_season_folder_of_any_spelling(lib, undo_dir):
    root, season = lib
    (root / NEW / "Season 2").mkdir()
    (root / NEW / "Season 2" / "Existing Show (2024) - S02E09.mkv").touch()
    result = execute.execute_plan(merge_plan(season, root / NEW), [root], undo_dir)
    assert result.ok
    assert not (root / NEW / "Season 02").exists()
    assert len(list((root / NEW / "Season 2").iterdir())) == 3


def test_merge_folder_rename_carries_the_folder_and_undoes_cleanly(lib, undo_dir):
    root, season = lib
    before = snapshot(root)
    inode = os.stat(str(season)).st_ino
    result = execute.execute_plan(
        merge_plan(season, root / NEW, rename_season_dir=True), [root], undo_dir)
    assert result.ok, result.refused
    moved = root / NEW / "Season 02"
    assert os.stat(str(moved)).st_ino == inode          # a rename, not a rebuild
    assert sorted(p.name for p in moved.iterdir()) == expected_names()
    assert not (root / OLD).exists()
    assert result.season_dir == str(moved)
    assert result.show_dir == str(root / NEW)

    assert execute.undo(result.manifest, undo_dir, [root]).ok
    assert snapshot(root) == before


def test_a_show_folder_with_anything_else_in_it_stays(lib, undo_dir):
    root, season = lib
    (root / OLD / "Season 01").mkdir()
    (root / OLD / "Season 01" / "Old Show (2026) - S01E01.mp4").touch()
    result = execute.execute_plan(merge_plan(season, root / NEW), [root], undo_dir)
    assert result.ok
    assert not season.exists()                          # the merged season went
    assert (root / OLD / "Season 01").is_dir()          # its sibling did not


def test_a_merge_removes_an_emptied_real_season_folder_too(tmp_path, undo_dir):
    """Outside a merge an emptied 'Season 1' stays (README). Moving a season
    OUT of a show is asking for it to go, or the duplicate show never dies."""
    root = (tmp_path / "TV Shows").resolve()
    season = root / OLD / "Season 03"
    season.mkdir(parents=True)
    (season / "Old Show (2026) - S03E01.mp4").touch()
    (root / NEW).mkdir()
    result = execute.execute_plan(merge_plan(season, root / NEW, season=3),
                                  [root], undo_dir)
    assert result.ok
    assert not (root / OLD).exists()
    assert (root / NEW / "Season 03" / "Existing Show (2024) - S03E01.mp4").exists()


def test_a_leftover_keeps_the_source_folders(lib, undo_dir):
    root, season = lib
    (season / "poster.jpg").touch()
    result = execute.execute_plan(merge_plan(season, root / NEW), [root], undo_dir)
    assert result.ok
    assert (season / "poster.jpg").exists()
    assert (root / OLD).is_dir()


def test_merge_folder_rename_refused_when_the_destination_season_appears(lib, undo_dir):
    root, season = lib
    plan = merge_plan(season, root / NEW, rename_season_dir=True)
    (root / NEW / "Season 02").mkdir()                  # raced in after planning
    before = snapshot(root)
    result = execute.execute_plan(plan, [root], undo_dir)
    assert result.refused
    assert snapshot(root) == before


@pytest.mark.parametrize("rename", [False, True])
def test_a_cross_device_merge_is_refused_whole(lib, undo_dir, monkeypatch, rename):
    root, season = lib
    real = execute._device
    monkeypatch.setattr(execute, "_device", lambda p: (
        -1 if str(p).startswith(str(root / NEW)) else real(p)))
    before = snapshot(root)
    result = execute.execute_plan(
        merge_plan(season, root / NEW, rename_season_dir=rename), [root], undo_dir)
    assert any("different filesystems" in r for r in result.refused)
    assert snapshot(root) == before
    assert not undo_dir.exists() or not list(undo_dir.iterdir())


def test_a_vanished_destination_is_refused(lib, undo_dir):
    root, season = lib
    plan = merge_plan(season, root / NEW)
    (root / NEW / "Season 01" / "Existing Show (2024) - S01E01 - Pilot.mkv").unlink()
    (root / NEW / "Season 01").rmdir()
    (root / NEW).rmdir()
    result = execute.execute_plan(plan, [root], undo_dir)
    assert any("no longer there" in r for r in result.refused)
    assert season.is_dir()


# ── app ────────────────────────────────────────────────────────────────────

@pytest.fixture
def client(lib, tmp_path):
    root, _ = lib
    return create_app(Config(roots=[root], undo_dir=tmp_path / "undo")).test_client()


def post(client, url, **payload):
    res = client.post(url, json=payload)
    return res.status_code, res.get_json()


def test_picking_a_destination_rederives_the_inputs_from_it(client, lib):
    root, season = lib
    code, data = post(client, "/api/plan", path=str(season), dest_show=NEW)
    assert code == 200, data
    inp = data["inputs"]
    assert (inp["show_name"], inp["year"], inp["ident"], inp["ident_source"],
            inp["dest_show"]) == ("Existing Show", "2024", "111", "tvdb", NEW)
    assert data["season_dir_target"] == str(root / NEW / "Season 01")
    assert data["ok"]


def test_the_page_learns_where_to_list_destinations_from(client, lib):
    root, season = lib
    _, data = post(client, "/api/plan", path=str(season))
    assert data["show_parent"] == str(root)


@pytest.mark.parametrize("bad", ["../etc", "a/b", "..", "No Such Show"])
def test_a_destination_must_be_an_existing_sibling_name(client, lib, bad):
    _, season = lib
    code, data = post(client, "/api/plan", path=str(season), dest_show=bad)
    assert code == 400 and data["error"]


def test_a_symlinked_sibling_into_another_root_is_refused(lib, tmp_path):
    root, season = lib
    other = (tmp_path / "KIKU").resolve()
    (other / "Elsewhere").mkdir(parents=True)
    (root / "Sneaky").symlink_to(other / "Elsewhere")
    c = create_app(Config(roots=[root, other],
                          undo_dir=tmp_path / "undo")).test_client()
    code, data = post(c, "/api/plan", path=str(season), dest_show="Sneaky")
    assert code == 400 and "same library" in data["error"]


def test_the_own_show_folder_as_destination_means_no_merge(client, lib):
    root, season = lib
    _, data = post(client, "/api/plan", path=str(season), dest_show=OLD)
    assert data["inputs"]["dest_show"] is None
    assert data["folder_rename"]["merge"] is None


def test_show_folder_rename_is_ignored_and_recorded_off_in_a_merge(client, lib):
    _, season = lib
    _, data = post(client, "/api/plan", path=str(season), dest_show=NEW,
                   rename_show_dir=True)
    assert data["inputs"]["rename_show_dir"] is False
    assert data["show_dir_target"] is None


def test_the_merge_description_says_what_happens_to_the_folders(client, lib):
    root, season = lib
    _, data = post(client, "/api/plan", path=str(season), dest_show=NEW, season=2)
    m = data["folder_rename"]["merge"]
    assert m == {"dest": NEW, "source": OLD, "season_dir": "Season 02",
                 "season_dir_exists": False, "show_removed": True,
                 "show_others": []}
    _, data = post(client, "/api/plan", path=str(season), dest_show=NEW, season=1)
    m = data["folder_rename"]["merge"]
    assert (m["season_dir"], m["season_dir_exists"]) == ("Season 01", True)
    # The folder rename is not on offer onto an existing season.
    assert data["folder_rename"]["available"] is False

    (root / OLD / "@eaDir").mkdir()                     # hidden, but holds it open
    _, data = post(client, "/api/plan", path=str(season), dest_show=NEW, season=2)
    assert data["folder_rename"]["merge"]["show_removed"] is False
    assert data["folder_rename"]["merge"]["show_others"] == ["@eaDir"]


def test_a_cross_device_destination_is_a_plan_issue(client, lib, monkeypatch):
    _, season = lib
    monkeypatch.setattr(app_module, "_same_device", lambda a, b: False)
    _, data = post(client, "/api/plan", path=str(season), dest_show=NEW)
    assert not data["ok"]
    assert any("different filesystem" in i for i in data["issues"])


def test_merge_end_to_end_through_the_api(client, lib):
    root, season = lib
    body = dict(path=str(season), dest_show=NEW, season=2, rename_season_dir=True)
    _, data = post(client, "/api/plan", **body)
    assert data["season_dir_rename_to"] == str(root / NEW / "Season 02")
    code, result = post(client, "/api/execute", fingerprint=data["fingerprint"], **body)
    assert code == 200 and result["ok"], result
    assert result["show_dir"] == str(root / NEW)
    assert not (root / OLD).exists()
    _, runs = client.get("/api/runs").status_code, client.get("/api/runs").get_json()
    assert runs["runs"][0]["inputs"]["dest_show"] == NEW

    code, undone = post(client, "/api/undo", manifest=result["manifest"])
    assert code == 200 and undone["ok"]
    assert sorted(p.name for p in season.iterdir()) == [
        "Old Show (2026) - {}.mp4".format(tc) for tc in TIMECODES]


def test_a_merge_confirmed_as_a_move_cannot_execute_as_a_plain_move(client, lib):
    _, season = lib
    _, merged = post(client, "/api/plan", path=str(season), dest_show=NEW)
    code, data = post(client, "/api/execute", path=str(season),
                      fingerprint=merged["fingerprint"])
    assert code == 409


# ── A second batch joining a season that was already renamed ──────────────

@pytest.fixture
def batch(tmp_path):
    """Season 02 already renamed in a first batch, which ended on 4a: 4b and
    episode 5 recorded afterwards and are sitting in a fresh Season 2026."""
    root = (tmp_path / "TV Shows").resolve()
    s2 = root / "Show (2026)" / "Season 02"
    s2.mkdir(parents=True)
    done = [(1, "01"), (1, "02"), (2, "03"), (2, "04"), (3, "05"), (3, "06"), (4, "07")]
    for ep, day in done:
        (s2 / "Show (2026) - S02E{:02d} - 2026-06-{} 23 00 00.mp4".format(ep, day)).touch()
    new = root / "Show (2026)" / "Season 2026"
    new.mkdir()
    for day in ("08", "09", "10"):
        (new / "Show (2026) - 2026-06-{} 23 00 00.mp4".format(day)).touch()
    return root, s2, new


@pytest.fixture
def batch_client(batch, tmp_path):
    root = batch[0]
    return create_app(Config(roots=[root], undo_dir=tmp_path / "undo")).test_client()


def test_a_second_batch_continues_after_the_first(batch_client, batch):
    _, _, new = batch
    _, d = post(batch_client, "/api/plan", path=str(new), season=2)
    assert [f["episode"] for f in d["files"]] == [5, 6, 7]
    assert d["notes"][0].startswith("Season 02 already has 7 numbered file(s) for season 2")


def test_a_pair_split_across_batches_is_completed_first(batch_client, batch):
    """User decision (a): the first new recording is 4b, not 5a."""
    _, _, new = batch
    _, d = post(batch_client, "/api/plan", path=str(new), season=2, per_episode=2)
    assert [f["episode"] for f in d["files"]] == [4, 5, 5]
    assert d["notes"][1:] == ["Episodes 01-05 have 2 files each"]
    assert d["ok"]


def test_a_pick_still_overrides_the_continuation(batch_client, batch):
    """When 4b never recorded, one pick on the first new file says so."""
    _, _, new = batch
    first = sorted(p.name for p in new.iterdir())[0]
    _, d = post(batch_client, "/api/plan", path=str(new), season=2, per_episode=2,
                anchors={first: 5})
    assert [f["episode"] for f in d["files"]] == [5, 5, 6]
    assert "Episode 04 has 1 file" not in d["notes"]   # 4a is numbered: not flagged


def test_the_second_batch_executes_into_the_season_and_undoes(batch_client, batch):
    _, s2, new = batch
    body = dict(path=str(new), season=2, per_episode=2)
    _, d = post(batch_client, "/api/plan", **body)
    code, r = post(batch_client, "/api/execute", fingerprint=d["fingerprint"], **body)
    assert code == 200 and r["ok"], r
    assert sum("S02E04" in p.name for p in s2.iterdir()) == 2
    assert not new.exists()
    assert post(batch_client, "/api/undo", manifest=r["manifest"])[1]["ok"]
    assert len(list(new.iterdir())) == 3


def test_other_seasons_in_the_target_do_not_count(batch, tmp_path):
    root, s2, new = batch
    (s2 / "Show (2026) - S01E40 - misfiled.mp4").touch()
    c = create_app(Config(roots=[root], undo_dir=tmp_path / "undo")).test_client()
    _, d = post(c, "/api/plan", path=str(new), season=2)
    assert [f["episode"] for f in d["files"]] == [5, 6, 7]


def test_a_merge_batch_continues_after_the_destination_season(lib, tmp_path):
    root, season = lib
    # The destination's Season 01 holds E01; the merged recordings are season 1.
    c = create_app(Config(roots=[root], undo_dir=tmp_path / "undo")).test_client()
    _, d = post(c, "/api/plan", path=str(season), dest_show=NEW, season=1)
    assert [f["episode"] for f in d["files"]] == [2, 3]


def test_renaming_in_place_takes_no_second_pass(tmp_path):
    """A folder already named for its season is its own target: its numbered
    files are already in the plan, and must not be counted twice."""
    root = (tmp_path / "TV Shows").resolve()
    s1 = root / "Show (2026)" / "Season 01"
    s1.mkdir(parents=True)
    (s1 / "Show (2026) - S01E01 - 2026-06-01 23 00 00.mp4").touch()
    (s1 / "Show (2026) - 2026-06-02 23 00 00.mp4").touch()
    c = create_app(Config(roots=[root], undo_dir=tmp_path / "undo")).test_client()
    _, d = post(c, "/api/plan", path=str(s1))
    assert [f["episode"] for f in d["files"]] == [1, 2]
    assert not any("already has" in n for n in d["notes"])
