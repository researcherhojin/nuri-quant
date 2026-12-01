"""§3.11 최종 입력 고정과 재시도는 합성 원장만 사용한다."""

import json
import stat
import subprocess
from concurrent.futures import ThreadPoolExecutor

import pytest

from nuri.core.db import get_db, init_db
from nuri.core.db.connection import get_connection
from nuri.quant.validation import alpha_archive as archive
from nuri.quant.validation import decision_alpha as da
from tests.quant.validation.test_decision_alpha import EMIT_1, _seed_decision

DAY = "2027-06-30"
EXIT = "2026-08-10"


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    source = tmp_path / "live.db"
    init_db(source)
    monkeypatch.setenv("NURI_ROLE", "production")
    monkeypatch.setattr(da, "today_kst", lambda: DAY)
    monkeypatch.setattr(da, "PRODUCTION_DB", source)
    monkeypatch.setattr(da.db, "DB_PATH", source)
    monkeypatch.setattr(archive, "code_rev", lambda: "a" * 40)
    _seed_decision(source, 1, "SELECTED", EMIT_1, alpha=0.10)
    with get_db(source) as conn:
        conn.executemany(
            "INSERT INTO prices(ticker,date,close) VALUES(?,?,?)",
            [
                ("SPY", EMIT_1, 100),
                ("SPY", EXIT, 100),
                ("SPY", DAY, 100),
                ("CONTROL", EMIT_1, 100),
                ("CONTROL", EXIT, 109.99),
            ],
        )
    return source, tmp_path / "backups" / "adjudications" / DAY


def test_replay_uses_the_wal_snapshot_and_the_frozen_rules(ledger, monkeypatch, capsys):
    source, directory = ledger
    monkeypatch.setattr(da.db, "get_connection", get_connection)
    with get_db(source) as writer:
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("UPDATE prices SET close=110.01 WHERE ticker='CONTROL' AND date=?", (EXIT,))
        writer.commit()
        original = da.adjudicate()
        assert original["n"] == 1 and original["p_value"] == 1 and original["mean_alpha"] == 0.1
        assert original["verdict"] == "INSUFFICIENT_N"
        writer.execute("UPDATE prices SET close=109.99 WHERE ticker='CONTROL' AND date=?", (EXIT,))

    assert da.adjudicate(as_of=DAY)["p_value"] == 0.000999
    monkeypatch.setitem(da.RULES["measurement_mode"], "permutation_n", 7)
    monkeypatch.setattr(archive, "code_rev", lambda: "b" * 40)
    assert da.adjudicate() == original
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    inputs, _ = archive._load(directory / "inputs.json")
    assert inputs["criteria"]["permutation_n"] == 1000 and inputs["seed"] == da.DEFAULT_SEED
    assert inputs["code_rev"] == "a" * 40 and inputs["captured_at"] == original["archive_captured_at"]
    snapshot_files = {f.name: (f.stat().st_mtime_ns, f.read_bytes()) for f in directory.iterdir()}
    assert set(snapshot_files) == {"inputs.db", "inputs.json", "manifest.json"}
    assert all(stat.S_IMODE(f.stat().st_mode) == 0o600 for f in directory.iterdir())
    with pytest.raises(ValueError, match="retained receipt"):
        archive.verify_archive(directory, "0" * 64)
    assert archive.main([str(directory), "--expect-sha256", original["archive_sha256"]]) == 0
    assert original["archive_sha256"] in capsys.readouterr().out
    assert snapshot_files == {f.name: (f.stat().st_mtime_ns, f.read_bytes()) for f in directory.iterdir()}


def test_retry_after_calculation_crash_resumes_original_inputs(ledger, monkeypatch):
    source, directory = ledger
    with monkeypatch.context() as crash:

        def interrupted(*args):
            raise RuntimeError("simulated calculation interruption")

        crash.setattr(archive, "_calculate", interrupted)
        with pytest.raises(RuntimeError, match="interruption"):
            da.adjudicate()
    assert (directory / "inputs.db").exists() and not (directory / "manifest.json").exists()
    with get_db(source) as conn:
        conn.execute("UPDATE prices SET close=110.01 WHERE ticker='CONTROL' AND date=?", (EXIT,))
    with monkeypatch.context() as other_revision:
        other_revision.setattr(archive, "code_rev", lambda: "b" * 40)
        with pytest.raises(ValueError, match="captured code revision"):
            da.adjudicate()
    assert da.adjudicate()["p_value"] == 0.000999


def test_progress_and_diagnostic_queries_never_freeze_an_archive(ledger, monkeypatch):
    _, directory = ledger
    with monkeypatch.context() as before:
        before.setattr(da, "today_kst", lambda: "2027-06-29")
        progress = da.adjudicate()
        assert progress["report_scope"] == "production" and progress["verdict"] == "INVALID_STALE_BENCHMARK"
    for report in (da.adjudicate(as_of=DAY), da.adjudicate(seed=1), da.adjudicate(n_perm=1)):
        assert report["verdict"] == "DIAGNOSTIC"
    assert not directory.parent.exists()


def test_competing_first_runs_publish_one_archive(ledger, monkeypatch):
    _, directory = ledger
    captured = []
    original = archive._capture

    def observed(*args):
        captured.append(args[0])
        original(*args)

    monkeypatch.setattr(archive, "_capture", observed)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(lambda _: da.adjudicate(), range(2))
    assert first == second and captured == [directory]


@pytest.mark.parametrize(
    ("revision", "status", "resident", "error"),
    [
        (None, "", "a" * 8, "Cannot verify"),
        ("a" * 40, None, "a" * 8, "Cannot verify"),
        ("a" * 40, " M nuri/scheduler.py\n", "a" * 8, "clean Git revision"),
        ("a" * 8, "", "a" * 8, "clean Git revision"),
        ("a" * 40, "", None, "running process"),
        ("a" * 40, "", "b" * 8, "running process"),
        ("a" * 40, "", "a" * 8, None),
    ],
)
def test_fresh_checkout_and_resident_revision_are_required(tmp_path, monkeypatch, revision, status, resident, error):
    def git(command, **kwargs):
        assert command[:2] == ["git", "--no-optional-locks"]
        if command[2] == "rev-parse":
            assert command[3:] == ["--verify", "HEAD^{commit}"]
            if revision is None:
                raise FileNotFoundError("git unavailable")
            return revision + "\n"
        assert command[2:] == ["status", "--porcelain=v1", "--untracked-files=normal"]
        if status is None:
            raise subprocess.CalledProcessError(1, command)
        return status

    monkeypatch.setattr(archive.subprocess, "check_output", git)
    monkeypatch.setattr(archive.provenance, "code_rev", lambda: resident)
    if error is None:
        assert archive.code_rev() == revision
    else:
        directory = tmp_path / DAY
        with pytest.raises(ValueError, match=error):
            archive._capture(directory, tmp_path / "unused.db", {"evaluation_date": DAY}, da.DEFAULT_SEED)
        assert not directory.exists()


def test_checkout_change_during_calculation_keeps_the_frozen_inputs(ledger, monkeypatch):
    _, directory = ledger
    revisions = iter(["a" * 40, "a" * 40, "b" * 40])
    with monkeypatch.context() as changing:
        changing.setattr(archive, "code_rev", lambda: next(revisions))
        with pytest.raises(ValueError, match="changed during"):
            da.adjudicate()
    assert (directory / "inputs.db").is_file() and not (directory / "manifest.json").exists()
    assert da.adjudicate()["p_value"] == 0.000999


def test_failed_sqlite_integrity_check_does_not_publish(ledger):
    source, directory = ledger
    with get_db(source) as conn:
        conn.execute("CREATE TABLE synthetic_check (value INTEGER CHECK(value > 0))")
        conn.execute("PRAGMA ignore_check_constraints=ON")
        conn.execute("INSERT INTO synthetic_check VALUES(0)")
    with pytest.raises(ValueError, match="integrity_check"):
        da.adjudicate()
    assert not directory.exists()


@pytest.mark.parametrize("damage", ["snapshot", "manifest", "binding", "replay"])
def test_damaged_archive_cannot_verify(ledger, damage):
    _, directory = ledger
    da.adjudicate()
    path = directory / "manifest.json"
    manifest, _ = archive._load(path)
    if damage == "snapshot":
        with (directory / "inputs.db").open("ab") as stream:
            stream.write(b"damaged")
    elif damage == "manifest":
        data = json.loads(path.read_bytes())
        data["value"]["report"]["n"] = 123
        path.write_text(json.dumps(data))
    elif damage == "binding":
        archive._save(path, {**manifest, "inputs_sha256": "0" * 64})
    else:
        manifest["report"]["p_value"] = 0.5
        archive._save(path, manifest)
    with pytest.raises(ValueError):
        archive.verify_archive(directory)
    if damage != "replay":
        with pytest.raises(ValueError):
            da.adjudicate()
