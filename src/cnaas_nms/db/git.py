import datetime
import enum
import fnmatch
import json
import os
import shutil
from typing import Callable, Dict, List, Optional, Set, Tuple
from urllib.parse import urldefrag

import git.remote
from git import InvalidGitRepositoryError, Repo
from git.exc import GitCommandError, NoSuchPathError

from cnaas_nms.app_settings import app_settings
from cnaas_nms.db.device import Device, DeviceType
from cnaas_nms.db.device_vars import expand_interface_settings
from cnaas_nms.db.exceptions import ConfigException, RepoStructureException
from cnaas_nms.db.git_worktrees import WorktreeError, find_templates_worktree_path, refresh_existing_templates_worktrees
from cnaas_nms.db.helper import MgmtdomainNotFoundError, find_mgmtdomain_peer
from cnaas_nms.db.job import Job, JobStatus
from cnaas_nms.db.joblock import Joblock, JoblockError
from cnaas_nms.db.session import redis_session, sqla_session
from cnaas_nms.db.settings import (
    DIR_STRUCTURE,
    AccessListGenerationError,
    SettingsSyntaxError,
    VlanConflictError,
    get_device_primary_groups,
    get_group_settings_asdict,
    get_group_templates_branch,
    get_groups,
    get_settings,
    rebuild_settings_cache,
)
from cnaas_nms.db.vlan_references import (
    BrokenVlanRefs,
    VlanReferenceError,
    check_new_broken_vlan_references,
    find_broken_vlan_references,
    vlan_references_affected,
)
from cnaas_nms.devicehandler.os_specifics.arista_models import apply_arch_changes, snapshot_detected_arch
from cnaas_nms.devicehandler.sync_history import add_sync_event
from cnaas_nms.scheduler.thread_data import set_thread_data
from cnaas_nms.tools.event import add_event
from cnaas_nms.tools.githelpers import parse_git_changed_files
from cnaas_nms.tools.log import get_logger
from cnaas_nms.tools.yaml import yaml_safe_load


class RepoType(enum.Enum):
    TEMPLATES = 0
    SETTINGS = 1

    @classmethod
    def has_value(cls, value):
        return any(value == item.value for item in cls)

    @classmethod
    def has_name(cls, value):
        return any(value == item.name for item in cls)


def get_repo_status(repo_type: RepoType = RepoType.TEMPLATES) -> str:
    if repo_type == RepoType.TEMPLATES:
        local_repo_path = app_settings.TEMPLATES_LOCAL
    elif repo_type == RepoType.SETTINGS:
        local_repo_path = app_settings.SETTINGS_LOCAL
    else:
        raise ValueError("Invalid repository")

    try:
        local_repo = Repo(local_repo_path)
        return "Commit {} by {} at {}\n".format(
            local_repo.head.commit.name_rev, local_repo.head.commit.committer, local_repo.head.commit.committed_datetime
        )
    except InvalidGitRepositoryError, NoSuchPathError:  # noqa: S110
        return "Repository is not yet cloned from remote"


def commits_out_of_sync(repo_type: RepoType = RepoType.TEMPLATES) -> tuple[Optional[int], Optional[int]]:
    """
    Returns a tuple of (ahead commits, behind commits)
    """
    if repo_type == RepoType.TEMPLATES:
        local_repo_path = app_settings.TEMPLATES_LOCAL
    elif repo_type == RepoType.SETTINGS:
        local_repo_path = app_settings.SETTINGS_LOCAL
    else:
        raise ValueError("Invalid repository")

    try:
        local_repo = Repo(local_repo_path)

        # Make sure we have up-to-date remote refs
        local_repo.remote().fetch(kill_after_timeout=10)

        branch_name = local_repo.active_branch.name

        local_branch = local_repo.heads[branch_name]
        remote_branch = local_repo.remote().refs[branch_name]

        local_commit = local_branch.commit.hexsha
        remote_commit = remote_branch.commit.hexsha

        # Commits local has that remote doesn't (ahead)
        ahead = list(local_repo.iter_commits(f"{remote_commit}..{local_commit}"))

        # Commits remote has that local doesn't (behind)
        behind = list(local_repo.iter_commits(f"{local_commit}..{remote_commit}"))

        return len(ahead), len(behind)

    except Exception as e:
        logger = get_logger()
        logger.error("Could not fetch out of sync commits, error: {}".format(str(e)))
        return None, None


def refresh_repo(repo_type: RepoType = RepoType.TEMPLATES, scheduled_by: str = "") -> str:
    """Refresh the repository for repo_type

    Args:
        repo_type: Which repository to refresh

    Returns:
        String describing what was updated.

    Raises:
        cnaas_nms.db.settings.SettingsSyntaxError
        cnaas_nms.db.joblock.JoblockError
    """
    # Acquire lock for devices to make sure no one refreshes the repository
    # while another task is building configuration for devices using repo data
    with sqla_session() as session:  # type: ignore
        job: Job = Job()
        session.add(job)
        session.flush()
        job.start_job(function_name="refresh_repo", scheduled_by=scheduled_by)
        session.flush()
        job_id = job.id
        set_thread_data(job_id)
        logger = get_logger()

        logger.info("Trying to acquire lock for devices to run refresh repo")
        if not Joblock.acquire_lock(session, name="devices", job_id=job_id):
            job.status = JobStatus.ABORTED
            try:
                event_data = {"job_id": job.id, "status": job.status.name}
                json_data = json.dumps(event_data)
                add_event(json_data=json_data, event_type="update", update_type="job")
            except Exception:  # noqa: S110
                pass
            raise JoblockError("Unable to acquire lock for configuring devices")
        try:
            if repo_type == RepoType.TEMPLATES:
                result = _refresh_repo_task_templates(job_id=job_id)
            elif repo_type == RepoType.SETTINGS:
                result = _refresh_repo_task_settings(job_id=job_id)
            else:
                raise ValueError("Invalid repository")
            job.finish_time = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
            job.status = JobStatus.FINISHED
            job.result = {"message": result, "repository": repo_type.name}
            try:
                logger.info("Releasing lock for devices from refresh repo")
                Joblock.release_lock(session, job_id=job_id)
            except Exception:
                logger.error("Unable to release devices lock after refresh repo job")
            try:
                event_data = {"job_id": job.id, "status": job.status.name}
                json_data = json.dumps(event_data)
                add_event(json_data=json_data, event_type="update", update_type="job")
            except Exception:  # noqa: S110
                pass
            return result
        except Exception as e:
            logger.exception("Exception while scheduling job for refresh repo")
            job.finish_time = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
            job.status = JobStatus.EXCEPTION
            job.result = {"error": str(e), "repository": repo_type.name}
            try:
                logger.info("Releasing lock for devices from refresh repo job")
                Joblock.release_lock(session, job_id=job_id)
            except Exception:
                logger.error("Unable to release devices lock after refresh repo job")
            try:
                event_data = {"job_id": job.id, "status": job.status.name}
                json_data = json.dumps(event_data)
                add_event(json_data=json_data, event_type="update", update_type="job")
            except Exception:  # noqa: S110
                pass
            raise e


def repo_checkout_working(repo_type: RepoType, dry_run: bool = False) -> bool:
    logger = get_logger()
    with redis_session() as redis:  # type: ignore
        hexsha: Optional[str] = redis.get(repo_type.name + "_working_commit")
        if hexsha:
            logger.info("Trying to check out last known working commit for repo {}: {}".format(repo_type.name, hexsha))
            if dry_run:
                return True
        else:
            logger.error("Could not find previously known working commit in cache for repo: {}".format(repo_type.name))
            return False
    if repo_type == RepoType.TEMPLATES:
        local_repo_path = app_settings.TEMPLATES_LOCAL
    elif repo_type == RepoType.SETTINGS:
        local_repo_path = app_settings.SETTINGS_LOCAL
    else:
        raise ValueError("Invalid repository")

    local_repo = Repo(local_repo_path)
    if local_repo.head.is_detached:
        local_repo.head.reference = local_repo.commit(hexsha)  # type: ignore
    else:
        # Move the branch back as well, so that changes in rejected commits are seen
        # as incoming again on the next refresh and validated again
        local_repo.head.reference.commit = local_repo.commit(hexsha)  # type: ignore
    local_repo.head.reset(index=True, working_tree=True)
    return True


def repo_save_working_commit(repo_type: RepoType, hexsha: str):
    logger = get_logger()
    with redis_session() as redis:  # type: ignore
        logger.info("Saving known working commit for repo {} in cache: {}".format(repo_type.name, hexsha))
        redis.set(repo_type.name + "_working_commit", hexsha)


def reset_repo(local_repo: Repo, remote_repo_path: str):
    _, branch = parse_repo_url(remote_repo_path)
    if branch:
        new_head = next(h for h in local_repo.heads if h.name == branch)
    else:
        remote_head_name = next(
            ref for ref in local_repo.remotes.origin.refs if ref.name == "origin/HEAD"
        ).ref.name.split("/")[-1]  # type: ignore[attr-defined]
        new_head = next(h for h in local_repo.heads if h.name == remote_head_name)

    local_repo.head.reference = new_head  # type: ignore
    local_repo.head.reset(index=True, working_tree=True)


def get_peer_with_mirror_interfaces(session, dev: Device) -> Optional[Device]:
    """Returns peer device of management domain if it has any ifclass mirror interfaces"""
    logger = get_logger()
    if dev.device_type != DeviceType.DIST:
        return None
    try:
        peer_device = find_mgmtdomain_peer(session, dev)
    except MgmtdomainNotFoundError:
        return None
    except Exception:
        logger.exception("Error while finding peer device for mirrored interfaces")
        return None

    peer_settings, _ = get_settings(peer_device, peer_device.device_type, peer_device.model)

    try:
        for intf in expand_interface_settings(peer_settings["interfaces"]):
            if intf["ifclass"] == "mirror":
                return peer_device
    except KeyError:
        pass
    return None


def _refresh_repo_task_settings(job_id: Optional[int] = None) -> str:
    logger = get_logger()
    local_repo_path = app_settings.SETTINGS_LOCAL
    remote_repo_path = app_settings.SETTINGS_REMOTE
    # Must be taken before the repo is updated, since settings are cached
    arch_snapshot = snapshot_detected_arch()
    vlan_refs_before: Optional[BrokenVlanRefs] = None

    def before_merge(incoming_files: Set[str]):
        nonlocal vlan_refs_before
        if vlan_references_affected(incoming_files):
            vlan_refs_before = find_broken_vlan_references()

    ret, changed_files = _refresh_repo_task(local_repo_path, remote_repo_path, before_merge=before_merge)

    try:
        rebuild_settings_cache()
        if vlan_refs_before is not None:
            check_new_broken_vlan_references(vlan_refs_before)
        if changed_files:
            apply_arch_changes(arch_snapshot)
    except SettingsSyntaxError as e:
        logger.error("Error in settings repo configuration: {}".format(e))
        if repo_checkout_working(RepoType.SETTINGS):
            rebuild_settings_cache()
        raise e
    except VlanConflictError as e:
        logger.error("VLAN conflict in repo configuration: {}".format(e))
        if repo_checkout_working(RepoType.SETTINGS):
            rebuild_settings_cache()
        raise e
    except AccessListGenerationError as e:
        logger.error(str(e))
        if repo_checkout_working(RepoType.SETTINGS):
            rebuild_settings_cache()
        raise e
    except VlanReferenceError as e:
        logger.error(str(e))
        if repo_checkout_working(RepoType.SETTINGS):
            rebuild_settings_cache()
        raise e
    except WorktreeError as e:
        if repo_checkout_working(RepoType.SETTINGS):
            rebuild_settings_cache()
        raise e
    else:
        try:
            local_repo = Repo(local_repo_path)
            repo_save_working_commit(RepoType.SETTINGS, local_repo.head.commit.hexsha)
        except Exception as e:  # noqa: F401
            logger.error("Could not save last working commit: {}".format(e))
    logger.info("Files changed in settings repository: {}".format(changed_files or "None"))
    updated_devtypes, updated_hostnames = settings_syncstatus(updated_settings=changed_files)
    logger.info(
        "Devicestypes to be marked unsynced after repo refresh: {}".format(
            (", ".join([dt.name for dt in updated_devtypes])) or "None"
        )
    )
    logger.info("Devices to be marked unsynced after repo refresh: {}".format((", ".join(updated_hostnames)) or "None"))
    with sqla_session() as session:  # type: ignore
        devtype: DeviceType
        for devtype in updated_devtypes:
            Device.set_devtype_syncstatus(session, devtype, ret, "settings", job_id=job_id)
        for hostname in updated_hostnames:
            dev: Optional[Device] = session.query(Device).filter(Device.hostname == hostname).one_or_none()
            if dev:
                dev.synchronized = False
                add_sync_event(hostname, "refresh_settings", ret, job_id)
                peer_device = get_peer_with_mirror_interfaces(session, dev)
                if peer_device:
                    peer_device.synchronized = False
                    add_sync_event(peer_device.hostname, "refresh_settings", ret, job_id)
            else:
                logger.warn("Settings updated for unknown device: {}".format(hostname))

    return ret


def _refresh_repo_task_templates(job_id: Optional[int] = None) -> str:
    logger = get_logger()
    local_repo_path = app_settings.TEMPLATES_LOCAL
    remote_repo_path = app_settings.TEMPLATES_REMOTE
    ret, changed_files = _refresh_repo_task(local_repo_path, remote_repo_path)

    logger.info("Files changed in template repository: {}".format(changed_files or "None"))
    updated_devtypes = template_syncstatus(updated_templates=changed_files)
    updated_list = ["{}:{}".format(platform, dt.name) for dt, platform in updated_devtypes]
    logger.info("Devicestypes to be marked unsynced after repo refresh: {}".format((", ".join(updated_list)) or "None"))
    with sqla_session() as session:  # type: ignore
        devtype: DeviceType
        for devtype, platform in updated_devtypes:
            Device.set_devtype_syncstatus(session, devtype, ret, "templates", platform, job_id)
    refresh_existing_templates_worktrees(job_id, get_group_settings_asdict(), get_device_primary_groups())

    return ret


def _refresh_repo_task(
    local_repo_path, remote_repo_path, before_merge: Optional[Callable[[Set[str]], None]] = None
) -> Tuple[str, Set[str]]:
    """Should only be called by refresh_repo function.

    If before_merge is given, remote changes are fetched first and before_merge is
    called with the set of incoming changed files before they are merged.
    Not called when the repository is cloned.
    """
    logger = get_logger()

    ret: str = ""
    changed_files: Set[str] = set()
    try:
        url, branch = parse_repo_url(remote_repo_path)
        local_repo = Repo(local_repo_path)
        # If repo url has changed
        current_repo_url = next(local_repo.remotes.origin.urls)
        # Reset head if it's detached
        reset_head_failed = False
        if local_repo.head.is_detached:
            try:
                reset_repo(local_repo, remote_repo_path)
            except Exception:
                logger.exception("Git repo had detached head and repo reset failed: {}".format(remote_repo_path))
                reset_head_failed = True
        if reset_head_failed or current_repo_url != url or (branch and local_repo.head.ref.name != branch):  # type: ignore[attr-defined]
            if reset_head_failed:
                current_branch = "detached"  # unable to get head.ref.name if head was detached
            else:
                current_branch = local_repo.head.ref.name  # type: ignore[attr-defined]
            logger.info(
                "Repo URL has changed from {}#{} to {}#{}, hard reset repo clone".format(
                    current_repo_url,
                    current_branch,
                    url,
                    branch,
                )
            )
            shutil.rmtree(local_repo_path)
            raise NoSuchPathError
        prev_commit = local_repo.commit().hexsha
        logger.info("git pull from {}".format(remote_repo_path))

        diff: List[git.remote.FetchInfo]
        if before_merge:
            diff = local_repo.remotes.origin.fetch()
            branch_name = local_repo.head.ref.name  # type: ignore[attr-defined]
            remote_commit = local_repo.remotes.origin.refs[branch_name].commit.hexsha
            incoming_files = set(local_repo.git.diff(f"{prev_commit}..{remote_commit}", name_only=True).split())
            before_merge(incoming_files)
            local_repo.git.merge(remote_commit)
        else:
            diff = local_repo.remotes.origin.pull()
        ret, changed_files = parse_git_changed_files(diff, prev_commit, local_repo)

    except InvalidGitRepositoryError, NoSuchPathError:  # noqa: S110
        logger.info("Local repository {} not found, cloning from remote".format(local_repo_path))
        try:
            local_repo = Repo.clone_from(url, local_repo_path, branch=branch)
        except (InvalidGitRepositoryError, NoSuchPathError) as e:
            raise ConfigException("Invalid remote repository {}: {}".format(remote_repo_path, str(e)))
        except GitCommandError as e:
            raise ConfigException("Error cloning remote repository {}: {}".format(remote_repo_path, str(e)))

        ret = "Cloned new from remote. Last commit {} by {} at {}".format(
            local_repo.head.commit.name_rev, local_repo.head.commit.committer, local_repo.head.commit.committed_datetime
        )

    return ret, changed_files


def _is_device_type_update_required(updated_templates: set[str], dependencies: List[str], platform: str) -> bool:
    """
    Checks if any of the updated templates matches any of the platform dependencies.
    Support for glob patterns in dependencies with fnmatch.
    """
    for updated_template in updated_templates:
        for dependency in dependencies:
            if fnmatch.fnmatch(updated_template, os.path.join(platform, dependency)):
                return True
    return False


def template_syncstatus(updated_templates: set) -> Set[Tuple[DeviceType, str]]:
    """Determine what device types have become unsynchronized because
    of updated template files."""
    logger = get_logger()
    unsynced_devtypes = set()
    local_repo_path = app_settings.TEMPLATES_LOCAL

    # loop through OS/platform types
    for platform in os.listdir(local_repo_path):
        path = os.path.join(local_repo_path, platform)
        if not os.path.isdir(path) or platform.startswith("."):
            continue

        mapfile = os.path.join(path, "mapping.yml")
        if not os.path.isfile(mapfile):
            raise RepoStructureException("File mapping.yml not found in template repo {}".format(path))
        try:
            with open(mapfile, "r") as f:
                mapping = yaml_safe_load(f)
        except Exception as e:
            logger.exception("Could not parse {}/mapping.yml in template repo: {}".format(path, str(e)))
            raise RepoStructureException("Could not parse {}/mapping.yml in template repo: {}".format(path, str(e)))

        devtype: DeviceType
        for devtype in DeviceType:
            if devtype.name in mapping:
                try:
                    dependencies = list([mapping[devtype.name]["entrypoint"]])
                    if "dependencies" in mapping[devtype.name] and isinstance(
                        mapping[devtype.name]["dependencies"], list
                    ):
                        dependencies.extend(mapping[devtype.name]["dependencies"])
                except KeyError as e:
                    logger.exception(
                        "Could not parse mapping.yml in template repo for {}, value not found: {}".format(
                            devtype.name, str(e)
                        )
                    )
                    raise RepoStructureException(
                        "Could not parse mapping.yml in template repo for {}, value not found: {}".format(
                            devtype.name, str(e)
                        )
                    )
                if _is_device_type_update_required(updated_templates, dependencies, platform):
                    logger.info("Template for device type {} has been updated".format(devtype.name))
                    unsynced_devtypes.add((devtype, platform))

    return unsynced_devtypes


def settings_syncstatus(updated_settings: set) -> Tuple[Set[DeviceType], Set[str]]:
    """Determine what devices has become unsynchronized after updating
    the settings repository."""
    logger = get_logger()
    unsynced_devtypes = set()
    unsynced_hostnames = set()
    filename: str
    for filename in updated_settings:
        basedir = filename.split(os.path.sep)[0]
        if basedir not in DIR_STRUCTURE:
            continue
        if basedir.startswith("global"):
            return {DeviceType.ACCESS, DeviceType.DIST, DeviceType.CORE, DeviceType.FIREWALL}, set()
        elif basedir.startswith("fabric"):
            unsynced_devtypes.update({DeviceType.DIST, DeviceType.CORE})
        elif basedir.startswith("access"):
            unsynced_devtypes.add(DeviceType.ACCESS)
        elif basedir.startswith("dist"):
            unsynced_devtypes.add(DeviceType.DIST)
        elif basedir.startswith("core"):
            unsynced_devtypes.add(DeviceType.CORE)
        elif basedir.startswith("firewall"):
            unsynced_devtypes.add(DeviceType.FIREWALL)
        elif basedir.startswith("devices"):
            try:
                hostname = filename.split(os.path.sep)[1]
                if not Device.valid_hostname(hostname):
                    continue
                unsynced_hostnames.add(hostname)
                # determine mirror device syncstatus
                mirror_device: Optional[Device] = None
                if mirror_device:
                    unsynced_hostnames.add(mirror_device.hostname)
            except Exception as e:
                logger.exception("Error in settings devices directory: {}".format(str(e)))
        elif basedir.startswith("groups"):
            try:
                groupname = filename.split(os.path.sep)[1]
                if groupname not in get_groups():
                    logger.warning("Group {} not found in database, syncstatus not updated".format(groupname))
                    continue
                primary_group_mapping: Dict[str, str] = get_device_primary_groups()
                # Find all hostnames that are mapped to this primary group
                # and add them to the list of unsynced hostnames
                for map_hostname, map_groupname in primary_group_mapping.items():
                    if groupname == map_groupname:
                        unsynced_hostnames.add(map_hostname)

            except Exception as e:
                logger.exception("Error in settings groups directory {}: {}".format(filename, str(e)))
        else:
            logger.warning("Unhandled settings file found {}, syncstatus not updated".format(filename))
    return (unsynced_devtypes, unsynced_hostnames)


def parse_repo_url(url: str) -> Tuple[str, Optional[str]]:
    """Parses a URL to a repository, returning the path and branch refspec separately"""
    path, branch = urldefrag(url)
    return path, branch if branch else None


def get_template_repo_path(hostname: str):
    local_repo_path = app_settings.TEMPLATES_LOCAL

    # override template path if primary group template path is set
    primary_group = get_device_primary_groups().get(hostname)
    if primary_group:
        templates_branch = get_group_templates_branch(primary_group)
        if templates_branch:
            primary_group_template_path = find_templates_worktree_path(templates_branch)
            if primary_group_template_path:
                local_repo_path = primary_group_template_path
    return local_repo_path
