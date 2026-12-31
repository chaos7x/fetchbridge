"""
Tests für _ensure_source_dir_ready() und _ensure_target_dir_ready()
(daemon.py) - die Fail-Fast-Validierung von source_dir/target_dir vor dem
Start des InotifyTree-Watchers - sowie für den SIGTERM/SIGINT-Graceful-
Shutdown-Mechanismus (install_signal_handlers()/shutdown_requested()).

Die beiden Validierungsfunktionen sowie die Signal-Handling-Logik sind aus
run_daemon() herausgezogen und werden isoliert getestet. TestRunDaemon lässt
die echte Schleife laufen und beendet sie über das Shutdown-Flag.
"""

import os
import signal
import stat
import threading
import time

import pytest


@pytest.fixture(autouse=True)
def reset_shutdown_flag(daemon):
    """Isoliert das Modul-Flag zwischen Tests."""
    daemon._shutdown_requested = False
    yield
    daemon._shutdown_requested = False


class _RaisingMkdirPath:
    """Minimales Path-Double, dessen mkdir() immer fehlschlägt - vermeidet
    ein globales Monkeypatchen von pathlib.Path.mkdir (das auch pytest-
    eigene Path-Operationen während des Tests treffen könnte)."""

    def is_dir(self):
        return False

    def mkdir(self, **kwargs):
        raise OSError("Permission denied")

    def __str__(self):
        return "/fake/target"


class TestEnsureSourceDirReady:
    def test_missing_source_dir_exits(self, daemon, config, monkeypatch, tmp_path):
        monkeypatch.setattr(config, "SOURCE_DIR", tmp_path / "does-not-exist")
        monkeypatch.setattr(config, "_running_in_container", lambda: False)

        with pytest.raises(SystemExit) as exc_info:
            daemon._ensure_source_dir_ready()

        assert exc_info.value.code == 1

    def test_existing_dir_outside_container_is_fine(self, daemon, config, monkeypatch, tmp_path):
        source = tmp_path / "source"
        source.mkdir()
        monkeypatch.setattr(config, "SOURCE_DIR", source)
        monkeypatch.setattr(config, "_running_in_container", lambda: False)

        daemon._ensure_source_dir_ready()  # darf nicht werfen

    def test_dedicated_mount_inside_container_is_fine(self, daemon, config, monkeypatch, tmp_path):
        source = tmp_path / "source"
        source.mkdir()
        monkeypatch.setattr(config, "SOURCE_DIR", source)
        monkeypatch.setattr(config, "_running_in_container", lambda: True)
        monkeypatch.setattr(config, "_is_dedicated_mount", lambda p: True)

        daemon._ensure_source_dir_ready()  # darf nicht werfen

    def test_plain_baked_in_dir_inside_container_exits(self, daemon, config, monkeypatch, tmp_path):
        """Der eigentlich gemeldete Bug: existiert, aber kein echtes Volume, innerhalb eines Containers."""
        source = tmp_path / "source"
        source.mkdir()
        monkeypatch.setattr(config, "SOURCE_DIR", source)
        monkeypatch.setattr(config, "_running_in_container", lambda: True)
        monkeypatch.setattr(config, "_is_dedicated_mount", lambda p: False)

        with pytest.raises(SystemExit) as exc_info:
            daemon._ensure_source_dir_ready()

        assert exc_info.value.code == 1


class TestEnsureTargetDirReady:
    def test_creates_missing_target_dir(self, daemon, config, monkeypatch, tmp_path):
        target = tmp_path / "does-not-exist-yet"
        monkeypatch.setattr(config, "TARGET_DIR", target)
        monkeypatch.setattr(config, "_running_in_container", lambda: False)

        daemon._ensure_target_dir_ready()

        assert target.is_dir()
        assert stat.S_IMODE(target.stat().st_mode) == 0o2775

    def test_mkdir_failure_exits(self, daemon, config, monkeypatch):
        monkeypatch.setattr(config, "TARGET_DIR", _RaisingMkdirPath())

        with pytest.raises(SystemExit) as exc_info:
            daemon._ensure_target_dir_ready()

        assert exc_info.value.code == 1

    def test_dedicated_mount_inside_container_is_fine(self, daemon, config, monkeypatch, tmp_path):
        target = tmp_path / "target"
        monkeypatch.setattr(config, "TARGET_DIR", target)
        monkeypatch.setattr(config, "_running_in_container", lambda: True)
        monkeypatch.setattr(config, "_is_dedicated_mount", lambda p: True)

        daemon._ensure_target_dir_ready()  # darf nicht werfen
        assert target.is_dir()

    def test_plain_baked_in_dir_inside_container_exits(self, daemon, config, monkeypatch, tmp_path):
        """Ohne echtes Volume gingen verschobene Dateien beim Container-Neustart verloren."""
        target = tmp_path / "target"
        monkeypatch.setattr(config, "TARGET_DIR", target)
        monkeypatch.setattr(config, "_running_in_container", lambda: True)
        monkeypatch.setattr(config, "_is_dedicated_mount", lambda p: False)

        with pytest.raises(SystemExit) as exc_info:
            daemon._ensure_target_dir_ready()

        assert exc_info.value.code == 1


class TestMkdirGroupWritable:
    """
    Regression: mkdir(parents=True, exist_ok=True) ohne explizites mode=
    verliert das Gruppen-Schreibrecht durchs Prozess-Umask (Standard-Mode
    0o777 wird umask-maskiert, z.B. auf 0o755 bei umask 022) - das Setgid-
    Bit selbst wird zwar vom Elternverzeichnis geerbt, das für die
    media-pipeline-Gruppe eigentlich nötige g+w aber nicht. Derselbe Bug
    wurde real auf einem tw-recorder-Host gefunden (Kanal-Unterordner unter
    /srv/media-pipeline standen auf 2755 statt 2775).
    """

    def test_newly_created_dir_gets_2775_regardless_of_umask(self, daemon, tmp_path):
        old_umask = os.umask(0o022)
        try:
            target = tmp_path / "incoming"
            daemon._mkdir_group_writable(target)
            assert stat.S_IMODE(target.stat().st_mode) == 0o2775
        finally:
            os.umask(old_umask)

    def test_2775_without_setgid_chmod_under_restrict_suid_sgid(self, daemon, tmp_path, monkeypatch):
        """
        Regression: systemd RestrictSUIDSGID=true lehnt chmod() mit Setgid-Bit
        per seccomp ab (EPERM) - das Verzeichnis muss trotzdem 2775 bekommen
        (Setgid geerbt vom Elternverzeichnis, g+w über das mkdir() selbst).
        """
        parent = tmp_path / "media-pipeline"
        parent.mkdir()
        parent.chmod(0o2775)
        real_chmod = type(parent).chmod

        def restricted_chmod(self, mode, **kwargs):
            if mode & (stat.S_ISUID | stat.S_ISGID):
                raise PermissionError("Operation not permitted")
            return real_chmod(self, mode, **kwargs)

        monkeypatch.setattr(type(parent), "chmod", restricted_chmod)
        old_umask = os.umask(0o022)
        try:
            target = parent / "incoming"
            daemon._mkdir_group_writable(target)
            assert stat.S_IMODE(target.stat().st_mode) == 0o2775
            assert os.umask(0o022) == 0o022  # Prozess-Umask wiederhergestellt
        finally:
            os.umask(old_umask)

    def test_existing_dir_permissions_are_not_overwritten(self, daemon, tmp_path):
        """Eine bewusste Admin-Anpassung (z.B. chmod 777) darf nicht überschrieben werden."""
        target = tmp_path / "incoming"
        target.mkdir()
        target.chmod(0o777)

        daemon._mkdir_group_writable(target)

        assert stat.S_IMODE(target.stat().st_mode) == 0o777

    def test_chmod_failure_logs_warning_without_raising(self, daemon, tmp_path, monkeypatch, caplog):
        target = tmp_path / "incoming"

        def raise_oserror(self, mode):
            raise OSError("Operation not permitted")

        monkeypatch.setattr(type(target), "chmod", raise_oserror)

        with caplog.at_level("WARNING"):
            daemon._mkdir_group_writable(target)  # darf nicht raisen

        assert target.is_dir()
        assert "2775" in caplog.text


class TestInstallSignalHandlers:
    def test_registers_handler_for_sigterm_and_sigint(self, daemon, monkeypatch):
        registered = {}

        def fake_signal(sig, handler):
            registered[sig] = handler

        monkeypatch.setattr(daemon.signal, "signal", fake_signal)

        daemon.install_signal_handlers()

        assert registered[signal.SIGTERM] is daemon._handle_shutdown_signal
        assert registered[signal.SIGINT] is daemon._handle_shutdown_signal

    def test_handler_sets_shutdown_flag(self, daemon):
        assert daemon.shutdown_requested() is False

        daemon._handle_shutdown_signal(signal.SIGTERM, None)

        assert daemon.shutdown_requested() is True


class TestRunDaemon:
    """Startet run_daemon() mit echter Überwachung in einem Hintergrund-Thread."""

    @pytest.fixture
    def pipeline(self, daemon, config, mover, healthcheck, monkeypatch, tmp_path):
        source, target = tmp_path / "source", tmp_path / "target"
        source.mkdir()
        target.mkdir()
        conf = tmp_path / "fetchbridge.conf"
        for name in ("SOURCE_DIR", "TARGET_DIR", "ALLOWED_EXTENSIONS", "TEMP_EXTENSIONS", "CLEANUP_EMPTY_DIRS",
                     "STABILITY_CHECK_INTERVAL", "STABILITY_MAX_CHECKS"):
            monkeypatch.setattr(config, name, getattr(config, name))
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setattr(config, "CONFIG_FILE", conf)
        monkeypatch.setattr(config, "CONF_D_DIR", tmp_path / "conf.d")
        monkeypatch.setattr(config, "CONFIG_CHECK_INTERVAL", 1)
        monkeypatch.setattr(config, "_running_in_container", lambda: False)
        monkeypatch.setattr(healthcheck, "HEARTBEAT_FILE", tmp_path / "heartbeat")
        monkeypatch.setattr(daemon, "install_signal_handlers", lambda: None)
        monkeypatch.setattr(daemon, "setup_logging", lambda cfg: None)
        monkeypatch.setattr(mover, "SETTLE_SEC", 0, raising=False)

        class Pipeline:
            exit_code = None

            def __init__(self):
                self.source, self.target, self.conf = source, target, conf

            def write_conf(self, general="", mover=""):
                text = (f"[general]\nsource_dir = {source}\ntarget_dir = {target}\n{general}\n"
                        f"[mover]\nstability_check_interval = 0\n{mover}\n")
                conf.write_text(text, encoding="utf-8")

            def _run(self):
                try:
                    daemon.run_daemon()
                except SystemExit as e:
                    self.exit_code = e.code

            def start(self):
                self.thread = threading.Thread(target=self._run, daemon=True)
                self.thread.start()

            def wait_for(self, condition, timeout=5):
                end = time.monotonic() + timeout
                while time.monotonic() < end:
                    if condition():
                        return True
                    time.sleep(0.05)
                return False

        p = Pipeline()
        p.write_conf()
        yield p
        daemon._shutdown_requested = True
        if hasattr(p, "thread"):
            p.thread.join(5)
            assert not p.thread.is_alive()

    def test_file_finished_during_initial_scan_is_not_missed(self, daemon, pipeline, monkeypatch):
        real_scan = daemon.scan_existing_files

        def scan_then_new_file(*args):
            real_scan(*args)
            (pipeline.source / "late.mkv").write_bytes(b"x")

        monkeypatch.setattr(daemon, "scan_existing_files", scan_then_new_file)
        pipeline.start()

        assert pipeline.wait_for(lambda: (pipeline.target / "late.mkv").exists())

    def test_recreated_source_dir_is_watched_again(self, pipeline):
        """inotify hängt am Verzeichnis, nicht am Pfad - der Dämon war danach blind."""
        pipeline.start()
        assert pipeline.wait_for((pipeline.source.parent / "heartbeat").exists)
        pipeline.source.rename(pipeline.source.parent / "old")
        pipeline.source.mkdir()
        time.sleep(1.5)
        (pipeline.source / "video.mkv").write_bytes(b"x")

        assert pipeline.wait_for((pipeline.target / "video.mkv").exists)

    def test_vanished_source_dir_ends_process(self, pipeline):
        """Wie beim Start: beenden, damit systemd/Docker neu starten statt still weiterzulaufen."""
        pipeline.start()
        assert pipeline.wait_for((pipeline.source.parent / "heartbeat").exists)
        pipeline.source.rmdir()

        assert pipeline.wait_for(lambda: pipeline.exit_code == 1)

    def test_config_change_during_initial_scan_is_applied(self, daemon, config, pipeline, monkeypatch):
        real_scan = daemon.scan_existing_files

        def scan_and_edit(*args):
            real_scan(*args)
            pipeline.write_conf(mover="allowed_extensions = .avi")

        monkeypatch.setattr(daemon, "scan_existing_files", scan_and_edit)
        pipeline.start()

        assert pipeline.wait_for(lambda: config.ALLOWED_EXTENSIONS == {".avi"})

    def test_unusable_new_target_dir_keeps_daemon_and_old_target(self, pipeline):
        """Tippfehler in target_dir: vorher Absturz beim Neuladen."""
        pipeline.start()
        assert pipeline.wait_for((pipeline.source.parent / "heartbeat").exists)
        blocker = pipeline.source.parent / "file"
        blocker.write_bytes(b"")
        text = pipeline.conf.read_text().replace(str(pipeline.target), str(blocker / "sub"))
        pipeline.conf.write_text(text)
        time.sleep(2.5)
        (pipeline.source / "video.mkv").write_bytes(b"x")

        assert pipeline.wait_for((pipeline.target / "video.mkv").exists)

    def test_heartbeat_is_written_within_a_long_idle_cycle(self, config, pipeline, monkeypatch):
        """CONFIG_CHECK_INTERVAL über HEARTBEAT_MAX_AGE: Healthcheck dauerhaft rot."""
        monkeypatch.setattr(config, "CONFIG_CHECK_INTERVAL", 300)
        heartbeat = pipeline.source.parent / "heartbeat"
        pipeline.start()
        assert pipeline.wait_for(heartbeat.exists)
        heartbeat.unlink()

        assert pipeline.wait_for(heartbeat.exists, timeout=8)


@pytest.fixture
def active_cfg(config, monkeypatch, tmp_path):
    """Geladene Ausgangskonfiguration für _reload_config()."""
    monkeypatch.setattr(config, "CONFIG_FILE", tmp_path / "fetchbridge.conf")
    monkeypatch.setattr(config, "CONF_D_DIR", tmp_path / "conf.d")
    monkeypatch.setattr(config, "_running_in_container", lambda: False)
    config.CONFIG_FILE.write_text(f"[general]\ntarget_dir = {tmp_path / 'custom'}\n")
    cfg = config.load_config()
    for key in ("source_dir", "target_dir", "allowed_extensions", "temp_extensions", "cleanup_empty_dirs",
                "stability_check_interval", "stability_max_checks"):
        monkeypatch.setattr(config, key.upper(), cfg[key])
    return cfg


class TestReloadConfig:
    def test_broken_file_keeps_previous_settings(self, daemon, config, active_cfg, tmp_path):
        """Ein Tippfehler setzte target_dir still auf den Default zurück - Videos im falschen Ordner."""
        config.CONFIG_FILE.write_text(f"[general\ntarget_dir = {tmp_path / 'custom'}\n")

        assert daemon._reload_config(active_cfg) is active_cfg
        assert config.TARGET_DIR == tmp_path / "custom"

    def test_file_broken_since_start_does_not_block_other_changes(self, daemon, config, active_cfg, tmp_path):
        config.CONF_D_DIR.mkdir()
        (config.CONF_D_DIR / "bad.conf").write_text("kaputt\n")
        active = config.load_config()
        config.CONFIG_FILE.write_text(f"[general]\ntarget_dir = {tmp_path / 'other'}\n")

        daemon._reload_config(active)

        assert config.TARGET_DIR == tmp_path / "other"

    def test_new_target_without_volume_is_rejected_in_container(self, daemon, config, active_cfg, tmp_path, monkeypatch):
        """Beim Start wird das geprüft, beim Neuladen nicht: Dateien im flüchtigen Container-Layer."""
        monkeypatch.setattr(config, "_running_in_container", lambda: True)
        monkeypatch.setattr(config, "_is_dedicated_mount", lambda p: False)
        config.CONFIG_FILE.write_text(f"[general]\ntarget_dir = {tmp_path / 'other'}\n")

        daemon._reload_config(active_cfg)

        assert config.TARGET_DIR == tmp_path / "custom"

    def test_changed_log_file_is_applied(self, daemon, config, active_cfg, tmp_path, monkeypatch):
        """README: alles außer source_dir wird im laufenden Betrieb übernommen."""
        calls = []
        monkeypatch.setattr(daemon, "setup_logging", calls.append)
        config.CONFIG_FILE.write_text(
            f"[general]\ntarget_dir = {tmp_path / 'custom'}\nlog_file = {tmp_path / 'x.log'}\n")

        daemon._reload_config(active_cfg)

        assert [c["log_file"] for c in calls] == [str(tmp_path / "x.log")]
