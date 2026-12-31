"""
Tests für process_file() in mover.py - insbesondere die Symlink-Ablehnung
und die Stabilitätsprüfung (is_file_stable()).

filepath.is_file() (wie auch os.path.exists()) folgt Symlinks; ohne eine
explizite is_symlink()-Prüfung würden shutil.copy2()/shutil.move() den Inhalt
eines Symlink-Ziels nach TARGET_DIR kopieren/verschieben - ein Symlink mit
erlaubter Endung (z.B. "evil.mkv" -> eine beliebige lesbare Datei) in
SOURCE_DIR wäre damit ein Primitive für beliebigen Dateizugriff.
"""

import errno
import os
import time
from pathlib import Path

import pytest


def _patch_config(config, monkeypatch, source_dir, target_dir):
    monkeypatch.setattr(config, "SOURCE_DIR", source_dir)
    monkeypatch.setattr(config, "TARGET_DIR", target_dir)
    monkeypatch.setattr(config, "ALLOWED_EXTENSIONS", {".mkv", ".mp4", ".webm"})
    monkeypatch.setattr(config, "TEMP_EXTENSIONS", {".part", ".ytdl", ".tmp", ".temp"})
    monkeypatch.setattr(config, "CLEANUP_EMPTY_DIRS", False)
    # 0/2 statt der Produktions-Defaults (2s/10 Checks): process_file() ruft
    # is_file_stable() jetzt vor jedem Move/Copy auf - ohne diese Test-Werte
    # würde jeder bestehende Test hier ~2s lang künstlich schlafen.
    monkeypatch.setattr(config, "STABILITY_CHECK_INTERVAL", 0)
    monkeypatch.setattr(config, "STABILITY_MAX_CHECKS", 2)


class TestProcessFileSymlinkRejection:
    def test_symlink_to_file_outside_source_dir_is_rejected(self, mover, config, tmp_path, monkeypatch, caplog):
        source_dir = tmp_path / "source"
        target_dir = tmp_path / "target"
        source_dir.mkdir()
        target_dir.mkdir()

        secret = tmp_path / "secret.txt"
        secret.write_text("TOP SECRET")

        malicious_link = source_dir / "evil.mkv"
        malicious_link.symlink_to(secret)

        _patch_config(config, monkeypatch, source_dir, target_dir)

        with caplog.at_level("WARNING"):
            mover.process_file(malicious_link)

        assert not (target_dir / "evil.mkv").exists()
        assert list(target_dir.iterdir()) == []
        assert any("Symlink" in r.message for r in caplog.records)

    def test_symlink_to_valid_video_is_also_rejected(self, mover, config, tmp_path, monkeypatch):
        """Die Ablehnung gilt unabhängig davon, ob das Linkziel selbst ein gültiges Video ist."""
        source_dir = tmp_path / "source"
        target_dir = tmp_path / "target"
        source_dir.mkdir()
        target_dir.mkdir()

        real_video = tmp_path / "real.mkv"
        real_video.write_bytes(b"fake video content")

        link = source_dir / "link.mkv"
        link.symlink_to(real_video)

        _patch_config(config, monkeypatch, source_dir, target_dir)

        mover.process_file(link)

        assert list(target_dir.iterdir()) == []
        # Das Linkziel selbst bleibt unangetastet
        assert real_video.exists()

    def test_regular_file_is_still_moved_normally(self, mover, config, tmp_path, monkeypatch):
        """Regressionsschutz: der Fix darf normale (Nicht-Symlink-)Dateien nicht beeinträchtigen."""
        source_dir = tmp_path / "source"
        target_dir = tmp_path / "target"
        source_dir.mkdir()
        target_dir.mkdir()

        video = source_dir / "video.mkv"
        video.write_bytes(b"fake video content")

        _patch_config(config, monkeypatch, source_dir, target_dir)

        mover.process_file(video)

        assert (target_dir / "video.mkv").read_bytes() == b"fake video content"
        assert not video.exists()


class TestMoveFile:
    """
    _move_file() versucht zuerst os.rename() (atomar, unabhängig von der
    Dateigröße) und fällt erst bei einem Fehlschlag auf Kopieren+Löschen
    zurück - anders als shutil.move(), das einen fehlschlagenden rename()
    still verschluckt, loggt _move_file() dabei den konkreten Grund.
    """

    def test_rename_succeeds_without_fallback_warning(self, mover, tmp_path, caplog):
        src = tmp_path / "video.mkv"
        dst = tmp_path / "moved.mkv"
        src.write_bytes(b"fake video content")

        with caplog.at_level("WARNING"):
            mover._move_file(src, dst)

        assert dst.read_bytes() == b"fake video content"
        assert not src.exists()
        assert not any("os.rename() fehlgeschlagen" in r.message for r in caplog.records)

    def test_falls_back_to_copy_and_logs_reason_when_rename_fails(
        self, mover, tmp_path, monkeypatch, caplog
    ):
        """Regression: ein fehlschlagender rename() (z.B. EXDEV) darf nicht unbemerkt bleiben."""
        src = tmp_path / "video.mkv"
        dst = tmp_path / "moved.mkv"
        src.write_bytes(b"fake video content")

        def fake_rename(_src, _dst):
            raise OSError(18, "Invalid cross-device link")

        monkeypatch.setattr(mover.os, "rename", fake_rename)

        with caplog.at_level("WARNING"):
            mover._move_file(src, dst)

        assert dst.read_bytes() == b"fake video content"
        assert not src.exists()
        assert any("os.rename() fehlgeschlagen" in r.message for r in caplog.records)
        assert any("errno=18" in r.message for r in caplog.records)


class TestIsFileStable:
    def test_stable_file_returns_true_after_one_wait(self, mover, config, tmp_path, monkeypatch):
        video = tmp_path / "video.mkv"
        video.write_bytes(b"fake video content")

        monkeypatch.setattr(config, "STABILITY_CHECK_INTERVAL", 0)
        monkeypatch.setattr(config, "STABILITY_MAX_CHECKS", 5)

        assert mover.is_file_stable(video) is True

    def test_still_growing_file_is_detected_and_eventually_processed(
        self, mover, config, tmp_path, monkeypatch
    ):
        """Simuliert einen Schreiber, der die Datei erst nach 2 Checks fertigstellt."""
        video = tmp_path / "video.mkv"
        video.write_bytes(b"partial")

        monkeypatch.setattr(config, "STABILITY_CHECK_INTERVAL", 0)
        monkeypatch.setattr(config, "STABILITY_MAX_CHECKS", 5)

        writes_remaining = {"n": 2}

        def fake_sleep(_seconds):
            if writes_remaining["n"] > 0:
                writes_remaining["n"] -= 1
                with video.open("ab") as f:
                    f.write(b"more data")

        monkeypatch.setattr(mover.time, "sleep", fake_sleep)

        assert mover.is_file_stable(video) is True
        assert writes_remaining["n"] == 0

    def test_file_growing_past_max_checks_is_rejected(self, mover, config, tmp_path, monkeypatch, caplog):
        """Ein Schreiber, der nie aufhört, darf process_file() nicht blockieren - Timeout statt Endlosschleife."""
        video = tmp_path / "video.mkv"
        video.write_bytes(b"partial")

        monkeypatch.setattr(config, "STABILITY_CHECK_INTERVAL", 0)
        monkeypatch.setattr(config, "STABILITY_MAX_CHECKS", 3)

        def fake_sleep(_seconds):
            with video.open("ab") as f:
                f.write(b"more data")

        monkeypatch.setattr(mover.time, "sleep", fake_sleep)

        with caplog.at_level("WARNING"):
            assert mover.is_file_stable(video) is False
        assert any("immer noch geschrieben" in r.message for r in caplog.records)

    def test_process_file_skips_unstable_file_without_moving_it(
        self, mover, config, tmp_path, monkeypatch
    ):
        """Regressionsschutz: process_file() darf eine wachsende Datei nicht anfassen."""
        source_dir = tmp_path / "source"
        target_dir = tmp_path / "target"
        source_dir.mkdir()
        target_dir.mkdir()

        video = source_dir / "video.mkv"
        video.write_bytes(b"partial")

        _patch_config(config, monkeypatch, source_dir, target_dir)
        monkeypatch.setattr(config, "STABILITY_MAX_CHECKS", 2)

        def fake_sleep(_seconds):
            with video.open("ab") as f:
                f.write(b"more data")

        monkeypatch.setattr(mover.time, "sleep", fake_sleep)

        mover.process_file(video)

        assert video.exists()
        assert list(target_dir.iterdir()) == []


def _dirs(config, monkeypatch, tmp_path):
    source_dir = tmp_path / "source"
    target_dir = tmp_path / "target"
    source_dir.mkdir()
    target_dir.mkdir()
    _patch_config(config, monkeypatch, source_dir, target_dir)
    return source_dir, target_dir


def _cross_device(mover, monkeypatch):
    """Erzwingt den Kopieren+Löschen-Weg, als lägen Quelle und Ziel auf zwei Mounts."""

    def fake_rename(_src, _dst):
        raise OSError(errno.EXDEV, "Invalid cross-device link")

    monkeypatch.setattr(mover.os, "rename", fake_rename)


class TestCopyIsAtomic:
    """yt-upload darf in TARGET_DIR nie eine halbe Kopie unter dem echten Namen sehen."""

    def _failing_write(self, mover, monkeypatch):
        """Schreibfehler, nachdem schon Daten im Ziel liegen."""
        def disk_full(*_args, **_kwargs):
            raise OSError(errno.ENOSPC, "No space left on device")

        monkeypatch.setattr(mover.shutil, "copystat", disk_full)

    def test_full_disk_leaves_no_partial_file_and_keeps_source(self, mover, config, tmp_path, monkeypatch):
        source_dir, target_dir = _dirs(config, monkeypatch, tmp_path)
        video = source_dir / "video.mkv"
        video.write_bytes(b"complete")
        _cross_device(mover, monkeypatch)
        self._failing_write(mover, monkeypatch)

        mover.process_file(video)

        assert list(target_dir.iterdir()) == []
        assert video.read_bytes() == b"complete"

    def test_final_name_only_appears_when_copy_is_complete(self, mover, config, tmp_path, monkeypatch):
        source_dir, target_dir = _dirs(config, monkeypatch, tmp_path)
        video = source_dir / "video.mkv"
        video.write_bytes(b"complete")
        monkeypatch.setattr(mover, "is_writable", lambda p: False)
        names_during_copy = []
        real_copystat = mover.shutil.copystat

        def spy(*args, **kwargs):
            names_during_copy.extend(p.name for p in target_dir.iterdir())
            return real_copystat(*args, **kwargs)

        monkeypatch.setattr(mover.shutil, "copystat", spy)

        mover.process_file(video)

        assert "video.mkv" not in names_during_copy
        assert all(n.startswith(".") and n.endswith(".part") for n in names_during_copy)
        assert [p.name for p in target_dir.iterdir()] == ["video.mkv"]


class TestSourceChangedDuringCopy:
    def test_source_is_kept_when_written_during_copy(self, mover, config, tmp_path, monkeypatch):
        """Kopieren+Löschen darf nicht die Daten löschen, die nach dem Kopieren dazukamen."""
        source_dir, target_dir = _dirs(config, monkeypatch, tmp_path)
        video = source_dir / "video.mkv"
        video.write_bytes(b"first")
        _cross_device(mover, monkeypatch)
        real_copystat = mover.shutil.copystat

        def writer_continues(*args, **kwargs):
            with video.open("ab") as f:
                f.write(b" second")
            return real_copystat(*args, **kwargs)

        monkeypatch.setattr(mover.shutil, "copystat", writer_continues)

        mover.process_file(video)

        assert video.read_bytes() == b"first second"
        assert list(target_dir.iterdir()) == []


class TestNoDuplicateCopies:
    def test_second_event_for_unchanged_ro_file_is_ignored(self, mover, config, tmp_path, monkeypatch):
        source_dir, target_dir = _dirs(config, monkeypatch, tmp_path)
        video = source_dir / "video.mkv"
        video.write_bytes(b"x")
        monkeypatch.setattr(mover, "is_writable", lambda p: False)

        mover.process_file(video)
        mover.process_file(video)

        assert [p.name for p in target_dir.iterdir()] == ["video.mkv"]

    def test_changed_ro_file_is_copied_again(self, mover, config, tmp_path, monkeypatch):
        source_dir, target_dir = _dirs(config, monkeypatch, tmp_path)
        video = source_dir / "video.mkv"
        video.write_bytes(b"x")
        monkeypatch.setattr(mover, "is_writable", lambda p: False)

        mover.process_file(video)
        video.write_bytes(b"new content")
        mover.process_file(video)

        assert sorted(p.name for p in target_dir.iterdir()) == ["video.mkv", "video_1.mkv"]

    def test_undeletable_source_is_copied_only_once(self, mover, config, tmp_path, monkeypatch, caplog):
        source_dir, target_dir = _dirs(config, monkeypatch, tmp_path)
        video = source_dir / "video.mkv"
        video.write_bytes(b"x")
        _cross_device(mover, monkeypatch)
        real_unlink = Path.unlink

        def deny(self, *args, **kwargs):
            if self == video:
                raise PermissionError(errno.EPERM, "Operation not permitted")
            return real_unlink(self, *args, **kwargs)

        monkeypatch.setattr(Path, "unlink", deny)

        mover.process_file(video)
        mover.process_file(video)

        assert [p.name for p in target_dir.iterdir()] == ["video.mkv"]
        assert "nicht löschen" in caplog.text


class TestProcessFileNeverCrashesDaemon:
    def test_name_collision_with_maximum_length_name(self, mover, config, tmp_path, monkeypatch):
        """Umlaute zählen doppelt: 125 'ü' + '.mkv' sind 254 Bytes, '_1' sprengt das Limit."""
        source_dir, target_dir = _dirs(config, monkeypatch, tmp_path)
        name = "ü" * 125 + ".mkv"
        (target_dir / name).write_bytes(b"old")
        (source_dir / name).write_bytes(b"new")

        mover.process_file(source_dir / name)

        assert (target_dir / name).read_bytes() == b"old"
        assert [p.read_bytes() for p in target_dir.glob("*_1.mkv")] == [b"new"]

    def test_unreachable_target_dir_is_logged_not_raised(self, mover, config, tmp_path, monkeypatch, caplog):
        source_dir, _ = _dirs(config, monkeypatch, tmp_path)
        video = source_dir / "video.mkv"
        video.write_bytes(b"x")

        class NoAccess(type(tmp_path)):
            def exists(self, **_kwargs):
                raise PermissionError(errno.EACCES, "Permission denied")

        monkeypatch.setattr(config, "TARGET_DIR", NoAccess(tmp_path / "locked"))

        mover.process_file(video)

        assert video.exists()
        assert "Permission denied" in caplog.text


class TestTargetNameTakenDuringCopy:
    def test_foreign_file_is_not_overwritten(self, mover, config, tmp_path, monkeypatch):
        source_dir, target_dir = _dirs(config, monkeypatch, tmp_path)
        video = source_dir / "video.mkv"
        video.write_bytes(b"ours")
        _cross_device(mover, monkeypatch)
        real_copystat = mover.shutil.copystat

        def other_writer(*args, **kwargs):
            (target_dir / "video.mkv").write_bytes(b"theirs")
            return real_copystat(*args, **kwargs)

        monkeypatch.setattr(mover.shutil, "copystat", other_writer)

        mover.process_file(video)

        assert (target_dir / "video.mkv").read_bytes() == b"theirs"
        assert (target_dir / "video_1.mkv").read_bytes() == b"ours"


class TestStabilitySingleCheck:
    def test_one_check_is_enough_for_a_finished_file(self, mover, config, tmp_path, monkeypatch):
        video = tmp_path / "video.mkv"
        video.write_bytes(b"x")
        monkeypatch.setattr(config, "STABILITY_CHECK_INTERVAL", 0)
        monkeypatch.setattr(config, "STABILITY_MAX_CHECKS", 1)

        assert mover.is_file_stable(video) is True


class TestTargetInsideSource:
    def test_file_already_in_target_dir_is_not_renamed_again(self, mover, config, tmp_path, monkeypatch):
        source_dir = tmp_path / "source"
        target_dir = source_dir / "incoming"
        target_dir.mkdir(parents=True)
        _patch_config(config, monkeypatch, source_dir, target_dir)
        (source_dir / "video.mkv").write_bytes(b"x")

        mover.process_file(source_dir / "video.mkv")
        mover.process_file(target_dir / "video.mkv")  # Event der eigenen Verschiebung

        assert [p.name for p in target_dir.iterdir()] == ["video.mkv"]

    def test_source_inside_target_still_works(self, mover, config, tmp_path, monkeypatch):
        """Der umgekehrte Fall ist unproblematisch und muss weiter verschieben."""
        target_dir = tmp_path / "media"
        source_dir = target_dir / "recordings"
        source_dir.mkdir(parents=True)
        _patch_config(config, monkeypatch, source_dir, target_dir)
        (source_dir / "video.mkv").write_bytes(b"x")

        mover.process_file(source_dir / "video.mkv")

        assert (target_dir / "video.mkv").exists()


class TestScanExistingFiles:
    @pytest.fixture(autouse=True)
    def no_settle(self, mover, monkeypatch):
        monkeypatch.setattr(mover, "SETTLE_SEC", 0, raising=False)

    def test_scan_survives_cleanup_of_emptied_dirs(self, mover, config, tmp_path, monkeypatch):
        """Regression (Python 3.11/3.12): aufgeräumter Unterordner ließ rglob() abbrechen."""
        source_dir, target_dir = _dirs(config, monkeypatch, tmp_path)
        monkeypatch.setattr(config, "CLEANUP_EMPTY_DIRS", True)
        for name in ("a", "b", "c"):
            (source_dir / name).mkdir()
            (source_dir / name / f"{name}.mkv").write_bytes(b"x")

        mover.scan_existing_files()

        assert sorted(p.name for p in target_dir.iterdir()) == ["a.mkv", "b.mkv", "c.mkv"]
        assert list(source_dir.iterdir()) == []

    def test_scan_stops_after_current_file_on_shutdown(self, mover, config, tmp_path, monkeypatch):
        """SIGTERM während des Scans: aktuelle Datei fertig, dann Schluss (wie im Handler dokumentiert)."""
        source_dir, target_dir = _dirs(config, monkeypatch, tmp_path)
        for i in range(3):
            (source_dir / f"{i}.mkv").write_bytes(b"x")

        mover.scan_existing_files(lambda: any(target_dir.iterdir()))

        assert len(list(target_dir.iterdir())) == 1


class TestRetryPending:
    """Zurückgestellte Dateien wurden nie wieder angefasst, bis der Dienst neu startete."""

    def _later(self, mover, monkeypatch):
        now = time.time()
        monkeypatch.setattr(mover.time, "time", lambda: now + 3600)

    def test_failed_file_is_retried_once_the_target_works_again(self, mover, config, tmp_path, monkeypatch):
        source_dir, target_dir = _dirs(config, monkeypatch, tmp_path)
        video = source_dir / "video.mkv"
        video.write_bytes(b"x")
        target_dir.rmdir()

        mover.process_file(video)
        assert video.exists()

        target_dir.mkdir()
        self._later(mover, monkeypatch)
        mover.retry_pending()

        assert (target_dir / "video.mkv").exists()
        assert not video.exists()

    def test_still_growing_file_is_retried_after_it_settled(self, mover, config, tmp_path, monkeypatch):
        source_dir, target_dir = _dirs(config, monkeypatch, tmp_path)
        video = source_dir / "video.mkv"
        video.write_bytes(b"x")
        real_sleep = mover.time.sleep

        def growing(_seconds):
            with video.open("ab") as f:
                f.write(b"more")

        monkeypatch.setattr(mover.time, "sleep", growing)
        mover.process_file(video)
        monkeypatch.setattr(mover.time, "sleep", real_sleep)
        assert video.exists()

        self._later(mover, monkeypatch)
        mover.retry_pending()

        assert (target_dir / "video.mkv").exists()

    def test_vanished_file_is_forgotten(self, mover, config, tmp_path, monkeypatch):
        source_dir, _ = _dirs(config, monkeypatch, tmp_path)
        mover._pending.add(source_dir / "gone.mkv")

        mover.retry_pending()

        assert mover._pending == set()

    def test_scan_leaves_paused_writer_alone(self, mover, config, tmp_path, monkeypatch):
        """
        Kopiert beim Start noch jemand, reicht die 2s-Stabilitätsprüfung nicht:
        eine kurze Pause, und die halbe Datei landet in incoming.
        """
        source_dir, target_dir = _dirs(config, monkeypatch, tmp_path)
        video = source_dir / "video.mkv"
        with video.open("wb") as writer:
            writer.write(b"half")
            writer.flush()
            mover.scan_existing_files()
            assert list(target_dir.iterdir()) == []
            writer.write(b" done")

        self._later(mover, monkeypatch)
        mover.retry_pending()

        assert (target_dir / "video.mkv").read_bytes() == b"half done"

    def test_full_disk_is_detected_before_copying(self, mover, config, tmp_path, monkeypatch, caplog):
        source_dir, target_dir = _dirs(config, monkeypatch, tmp_path)
        video = source_dir / "video.mkv"
        video.write_bytes(b"x")
        _cross_device(mover, monkeypatch)
        monkeypatch.setattr(mover.shutil, "disk_usage", lambda p: mover.shutil._ntuple_diskusage(10, 10, 0))
        monkeypatch.setattr(mover.shutil, "copystat", lambda *a, **k: pytest.fail("darf nicht kopieren"))

        mover.process_file(video)

        assert video.exists()
        assert list(target_dir.iterdir()) == []
        assert "No space left" in caplog.text


def test_heartbeat_stays_fresh_during_long_copy(mover, config, healthcheck, tmp_path, monkeypatch):
    """Kopieren dauert bei großen Videos Minuten, der Healthcheck schlug nach 60 s an."""
    source_dir, target_dir = _dirs(config, monkeypatch, tmp_path)
    video = source_dir / "video.mkv"
    video.write_bytes(b"0123456789")
    monkeypatch.setattr(mover, "is_writable", lambda p: False)
    monkeypatch.setattr(mover, "COPY_CHUNK_BYTES", 1, raising=False)
    heartbeat_file = tmp_path / "heartbeat"
    monkeypatch.setattr(healthcheck, "HEARTBEAT_FILE", heartbeat_file)
    monkeypatch.setattr(healthcheck, "_last_written", float("-inf"), raising=False)

    mover.process_file(video)

    assert (target_dir / "video.mkv").read_bytes() == b"0123456789"
    assert heartbeat_file.exists()
