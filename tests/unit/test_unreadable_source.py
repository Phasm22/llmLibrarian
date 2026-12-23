"""A folder we cannot read (macOS privacy denial, unmounted disk) is not an empty folder."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

import ingest
import pal
import watch_scan

pytestmark = pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory modes")


@pytest.fixture
def source(tmp_path: Path):
    root = tmp_path / "source"
    (root / "sub").mkdir(parents=True)
    (root / "a.txt").write_text("alpha")
    (root / "sub" / "b.txt").write_text("beta")
    yield root
    for directory in (root, root / "sub"):
        if directory.exists():
            directory.chmod(0o755)


@pytest.mark.parametrize("collect", [ingest.collect_files, watch_scan.collect_files])
def test_collect_files_reports_unreadable_dirs(collect, source: Path, tmp_path: Path):
    def scan(root):
        stats: dict = {}
        found = collect(root, ["*.txt"], [], 10, 1_000_000, stats=stats)
        return [p.name for p, _ in found], stats.get("unreadable_dirs", [])

    assert scan(source) == (["a.txt", "b.txt"], [])
    (source / "sub").chmod(0)
    assert scan(source) == (["a.txt"], [str(source / "sub")])
    missing = tmp_path / "unmounted"
    assert scan(missing) == ([], [str(missing)])


@pytest.fixture
def watcher(source: Path, tmp_path: Path, monkeypatch):
    monkeypatch.setattr(pal, "PAL_HOME", tmp_path / ".pal")
    monkeypatch.setattr(pal, "WATCH_LOCKS_DIR", tmp_path / ".pal" / "watch_locks")
    db = tmp_path / "db"
    db.mkdir()
    w = pal.SiloWatcher(source, str(db), interval=60, debounce=0, silo_slug="demo")
    files = {str(p.resolve()): {"mtime": p.stat().st_mtime, "size": p.stat().st_size}
             for p in source.rglob("*.txt")}
    w._read_manifest = lambda _db: {"silos": {"demo": {"files": files}}}
    return w


def test_watcher_keeps_the_index_when_the_folder_is_unreadable(watcher, source: Path, capsys):
    source.chmod(0)
    assert watcher._reconcile_once() == (0, 0, 0)
    assert "cannot read" in capsys.readouterr().err


def test_watcher_still_removes_deleted_files_beside_an_unreadable_folder(watcher, source: Path):
    (source / "a.txt").unlink()
    (source / "sub").chmod(0)
    assert watcher._reconcile_once()[1] == 1
    assert list(watcher._queue) == [str((source / "a.txt").resolve())]


def test_watcher_removes_files_of_a_deleted_subfolder(watcher, source: Path):
    (source / "sub" / "b.txt").unlink()
    (source / "sub").rmdir()
    assert watcher._reconcile_once()[1] == 1


def test_add_refuses_an_unreadable_folder(source: Path, tmp_path: Path):
    source.chmod(0)
    with pytest.raises(PermissionError, match="cannot read"):
        ingest.run_add(source, db_path=tmp_path / "db")


def test_single_file_update_keeps_an_unreadable_file(source: Path, tmp_path: Path, monkeypatch):
    target = source / "a.txt"
    target.chmod(0)
    monkeypatch.setattr(ingest, "remove_single_file", lambda *a, **k: pytest.fail("must not remove"))
    status, _ = ingest.update_single_file(target, db_path=tmp_path / "db", silo_slug="demo", allow_cloud=True)
    assert status == "error"
