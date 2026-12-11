from contextlib import contextmanager
from unittest.mock import MagicMock, patch

from cnaas_nms.db.device import CpuArchitecture
from cnaas_nms.devicehandler.os_specifics import arista_models


def make_dev(hostname, cpu_arch):
    dev = MagicMock()
    dev.hostname = hostname
    dev.cpu_arch = cpu_arch
    return dev


def make_session(devices):
    session = MagicMock()
    session.query.return_value.filter.return_value.filter.return_value.all.return_value = devices
    session.query.return_value.filter.return_value.all.return_value = devices

    @contextmanager
    def _session():
        yield session

    return _session


def test_snapshot_detected_arch():
    devs = [make_dev("eosa", CpuArchitecture.X86_64), make_dev("eosb", CpuArchitecture.ARM64)]
    with (
        patch.object(arista_models, "sqla_session", make_session(devs)),
        patch.object(arista_models, "detect_arch", side_effect=[CpuArchitecture.X86_64, CpuArchitecture.ARM64]),
    ):
        assert arista_models.snapshot_detected_arch() == {
            "eosa": CpuArchitecture.X86_64,
            "eosb": CpuArchitecture.ARM64,
        }


def test_snapshot_detected_arch_skips_unreadable_settings():
    devs = [make_dev("eosa", CpuArchitecture.X86_64), make_dev("eosb", CpuArchitecture.ARM64)]
    with (
        patch.object(arista_models, "sqla_session", make_session(devs)),
        patch.object(arista_models, "detect_arch", side_effect=[Exception("settings missing"), CpuArchitecture.ARM64]),
    ):
        assert arista_models.snapshot_detected_arch() == {"eosb": CpuArchitecture.ARM64}


def test_apply_arch_changes_resets_only_changed():
    changed = make_dev("eosa", CpuArchitecture.X86_64)
    unchanged = make_dev("eosb", CpuArchitecture.ARM64)
    snapshot = {"eosa": CpuArchitecture.X86_64, "eosb": CpuArchitecture.ARM64}
    with (
        patch.object(arista_models, "sqla_session", make_session([changed, unchanged])),
        patch.object(arista_models, "detect_arch", side_effect=[CpuArchitecture.X86_32, CpuArchitecture.ARM64]),
    ):
        assert arista_models.apply_arch_changes(snapshot) == ["eosa"]
    assert changed.cpu_arch is None
    assert unchanged.cpu_arch == CpuArchitecture.ARM64


def test_apply_arch_changes_empty_snapshot():
    with patch.object(arista_models, "sqla_session") as sess:
        assert arista_models.apply_arch_changes({}) == []
        sess.assert_not_called()
