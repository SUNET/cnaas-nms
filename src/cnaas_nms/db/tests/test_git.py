import socket
import unittest
from concurrent.futures import ThreadPoolExecutor
from typing import Set, Tuple
from unittest.mock import MagicMock, patch

import pytest
from git import Repo

import cnaas_nms.db.git as db_git
from cnaas_nms.app_settings import app_settings
from cnaas_nms.db.device import DeviceType
from cnaas_nms.db.git import (
    RepoType,
    _is_device_type_update_required,
    commits_out_of_sync,
    repo_checkout_working,
    repo_save_working_commit,
    template_syncstatus,
)
from cnaas_nms.db.git_worktrees import WorktreeError
from cnaas_nms.db.session import redis_session
from cnaas_nms.db.settings import AccessListGenerationError, SettingsSyntaxError, VlanConflictError


@pytest.mark.integration
class GitTests(unittest.TestCase):
    @pytest.fixture(autouse=True)
    def requirements(self, redis):
        """Ensures the required pytest fixtures are loaded implicitly for all these tests"""
        pass

    def setUp(self) -> None:
        with redis_session() as redis:  # type: ignore
            redis.delete("SETTINGS_working_commit")
            redis.delete("TEMPLATES_working_commit")

    def tearDown(self) -> None:
        with redis_session() as redis:  # type: ignore
            redis.delete("SETTINGS_working_commit")
            redis.delete("TEMPLATES_working_commit")

    def test_check_unsync(self):
        devtypes: Set[Tuple[DeviceType, str]] = template_syncstatus({"eos/access-base.j2"})
        for devtype in devtypes:
            self.assertEqual(type(devtype[0]), DeviceType)
            self.assertEqual(type(devtype[1]), str)
        self.assertTrue((DeviceType.ACCESS, "eos") in devtypes)

    def test_is_device_type_update_required(self):
        self.assertTrue(_is_device_type_update_required({"eos/base.j2"}, ["base.j2"], "eos"))
        self.assertTrue(_is_device_type_update_required({"eos/access.j2"}, ["access*.j2"], "eos"))
        self.assertFalse(_is_device_type_update_required({"ios/base.j2"}, ["**.j2"], "eos"))
        self.assertTrue(_is_device_type_update_required({"eos/acls/some-acl.eacl"}, ["acls/*.eacl"], "eos"))
        self.assertFalse(_is_device_type_update_required({"eos/dist-base.j2"}, ["access*.j2"], "eos"))
        self.assertFalse(_is_device_type_update_required({"eos/core-base.j2"}, ["dist*.j2"], "eos"))
        self.assertFalse(_is_device_type_update_required({"junos/access-base.j2"}, ["access-*.j2"], "eos"))

    def test_savecommit(self):
        self.assertFalse(
            repo_checkout_working(RepoType.SETTINGS, dry_run=True), "Redis working commit not cleared at setUp"
        )
        self.assertFalse(
            repo_checkout_working(RepoType.TEMPLATES, dry_run=True), "Redis working commit not cleared at setUp"
        )
        repo_save_working_commit(RepoType.SETTINGS, "bd5e1f70f52037e8e2a451b2968a9ca8160a7cba")
        repo_save_working_commit(RepoType.TEMPLATES, "bd5e1f70f52037e8e2a451b2968a9ca8160a7cba")
        self.assertTrue(repo_checkout_working(RepoType.SETTINGS, dry_run=True), "Working commit not saved in redis")
        self.assertTrue(repo_checkout_working(RepoType.TEMPLATES, dry_run=True), "Working commit not saved in redis")

    def test_commits_out_of_sync(self):
        """Test commits_out_of_sync"""
        # Force template repo back one commit
        repo = Repo(app_settings.TEMPLATES_LOCAL)
        # Make sure the repo is up to date
        repo.remote().pull()
        repo.git.reset("--hard", "HEAD~1")  # Force back one step

        ahead, behind = commits_out_of_sync(RepoType.TEMPLATES)

        self.assertEqual(ahead, 0)
        self.assertEqual(behind, 1)

    @patch("cnaas_nms.db.git.Repo")
    def test_commits_out_of_sync_error(self, mock_repo):
        """Test commits_out_of_sync error"""
        mock_repo_instance = MagicMock()

        mock_repo_instance.active_branch.name.return_value = "master"

        # Some error happened in this call
        mock_repo_instance.remote.return_value.refs.__getitem__.side_effect = IndexError("this is a IndexError")

        mock_repo.return_value = mock_repo_instance

        ahead, behind = commits_out_of_sync(RepoType.TEMPLATES)

        self.assertIsNone(ahead)
        self.assertIsNone(behind)


def test_commits_out_of_sync_unresponsive_remote(tmp_path, monkeypatch):
    """commits_out_of_sync gives up on a remote that accepts connections but never answers"""
    monkeypatch.setattr(app_settings, "TEMPLATES_LOCAL", str(tmp_path))
    with ThreadPoolExecutor(max_workers=1) as executor, socket.create_server(("127.0.0.1", 0)) as server:
        # The kernel completes the TCP handshake into the listen backlog; nothing ever reads or answers
        Repo.init(tmp_path).create_remote("origin", f"http://127.0.0.1:{server.getsockname()[1]}/repo.git")

        result = executor.submit(commits_out_of_sync, RepoType.TEMPLATES).result(timeout=30)

    assert result == (None, None)


@pytest.mark.parametrize(
    "error_type", [SettingsSyntaxError, VlanConflictError, AccessListGenerationError, WorktreeError]
)
def test_refresh_settings_rolls_back_arch_validation_error(monkeypatch, error_type):
    snapshot = {"eos": None}
    calls = MagicMock()
    monkeypatch.setattr(db_git, "snapshot_detected_arch", lambda: snapshot)
    monkeypatch.setattr(db_git, "_refresh_repo_task", lambda *args: ("updated", {"global/base_system.yml"}))
    monkeypatch.setattr(db_git, "rebuild_settings_cache", calls.rebuild)
    monkeypatch.setattr(db_git, "apply_arch_changes", calls.apply)
    monkeypatch.setattr(db_git, "repo_checkout_working", calls.checkout)
    monkeypatch.setattr(db_git, "repo_save_working_commit", calls.save)
    calls.apply.side_effect = error_type("invalid settings")
    calls.checkout.return_value = True

    with pytest.raises(error_type, match="invalid settings"):
        db_git._refresh_repo_task_settings()

    assert calls.mock_calls == [
        unittest.mock.call.rebuild(),
        unittest.mock.call.apply(snapshot),
        unittest.mock.call.checkout(RepoType.SETTINGS),
        unittest.mock.call.rebuild(),
    ]


def test_refresh_settings_applies_arch_changes_before_saving_commit(monkeypatch):
    snapshot = {"eos": None}
    calls = MagicMock()
    monkeypatch.setattr(db_git, "snapshot_detected_arch", lambda: snapshot)
    monkeypatch.setattr(db_git, "_refresh_repo_task", lambda *args: ("updated", {"global/base_system.yml"}))
    monkeypatch.setattr(db_git, "rebuild_settings_cache", calls.rebuild)
    monkeypatch.setattr(db_git, "apply_arch_changes", calls.apply)
    monkeypatch.setattr(db_git, "Repo", lambda path: MagicMock(head=MagicMock(commit=MagicMock(hexsha="new"))))
    monkeypatch.setattr(db_git, "repo_save_working_commit", calls.save)
    monkeypatch.setattr(db_git, "settings_syncstatus", lambda **kwargs: ([], []))
    monkeypatch.setattr(db_git, "sqla_session", MagicMock())

    assert db_git._refresh_repo_task_settings() == "updated"
    assert calls.mock_calls == [
        unittest.mock.call.rebuild(),
        unittest.mock.call.apply(snapshot),
        unittest.mock.call.save(RepoType.SETTINGS, "new"),
    ]


def test_refresh_settings_skips_arch_changes_without_changed_files(monkeypatch):
    calls = MagicMock()
    monkeypatch.setattr(db_git, "snapshot_detected_arch", lambda: {"eos": None})
    monkeypatch.setattr(db_git, "_refresh_repo_task", lambda *args: ("Already up to date", set()))
    monkeypatch.setattr(db_git, "rebuild_settings_cache", calls.rebuild)
    monkeypatch.setattr(db_git, "apply_arch_changes", calls.apply)
    monkeypatch.setattr(db_git, "Repo", lambda path: MagicMock(head=MagicMock(commit=MagicMock(hexsha="new"))))
    monkeypatch.setattr(db_git, "repo_save_working_commit", calls.save)
    monkeypatch.setattr(db_git, "settings_syncstatus", lambda **kwargs: ([], []))
    monkeypatch.setattr(db_git, "sqla_session", MagicMock())

    assert db_git._refresh_repo_task_settings() == "Already up to date"
    calls.apply.assert_not_called()


if __name__ == "__main__":
    unittest.main()
