from typing import List, Optional

from flask_restx import Namespace, Resource

from cnaas_nms.api.generic import empty_result
from cnaas_nms.db.device import Device, DeviceState
from cnaas_nms.db.session import sqla_session
from cnaas_nms.db.settings import get_group, get_group_settings, get_groups
from cnaas_nms.tools.security import login_required
from cnaas_nms.version import __api_version__

api = Namespace("groups", description="API for handling groups", prefix="/api/{}".format(__api_version__))


def groups_populate(group_name: Optional[str] = None) -> dict:
    if group_name:
        tmpgroups: dict = {group_name: []}
    else:
        tmpgroups = {key: [] for key in get_groups()}
    with sqla_session() as session:  # type: ignore
        devices: List[Device] = session.query(Device).all()
        for dev in devices:
            groups = get_groups(dev)
            for group in groups:
                if group in tmpgroups:
                    tmpgroups[group].append(dev.hostname)
    return tmpgroups


def groups_settings_populate(group_name: Optional[str] = None) -> dict:
    settings, _ = get_group_settings()

    if group_name:
        group_list = [group for group in settings.groups if group.name == group_name]
    else:
        group_list = settings.groups

    ret = {}
    for group in group_list:
        ret[group.name] = group.model_dump()
        del ret[group.name]["name"]

    return ret


def groups_osversion_populate(group_name: str):
    os_versions: dict = {}

    group = get_group(group_name)
    if not group:
        raise ValueError("Could not find group {}".format(group_name))

    with sqla_session() as session:  # type: ignore
        devices: List[Device] = (
            session.query(Device).filter(Device.state == DeviceState.MANAGED).order_by(Device.hostname.asc()).all()
        )
        for dev in devices:
            if not dev.os_version:
                continue
            if group.matches(dev):
                if dev.os_version in os_versions:
                    os_versions[dev.os_version].append(dev.hostname)
                else:
                    os_versions[dev.os_version] = [dev.hostname]
    return {group_name: os_versions}


class GroupsApi(Resource):
    @api.deprecated
    @api.doc(
        description=(
            "Deprecated since 2026-12-23. Scheduled for retirement on 2027-12-31 at 00:00 UTC. "
            "Use GET /api/v2/groups instead."
        )
    )
    @login_required
    def get(self):
        """Get all groups"""
        result = {"groups": groups_populate(), "group_settings": groups_settings_populate()}
        return empty_result(status="success", data=result)


class GroupsApiByName(Resource):
    @api.deprecated
    @api.doc(
        description=(
            "Deprecated since 2026-12-23. Scheduled for retirement on 2027-12-31 at 00:00 UTC. "
            "Use GET /api/v2/groups/<group_name> instead."
        )
    )
    @login_required
    def get(self, group_name):
        """Get a single group by name"""
        if group_name not in get_groups():
            return empty_result(status="error", data="No such group found, or group is not valid"), 404
        result = {
            "groups": groups_populate(group_name),
            "group_settings": groups_settings_populate(group_name),
        }
        return empty_result(status="success", data=result)


class GroupsApiByNameOsversion(Resource):
    @login_required
    @api.deprecated
    @api.doc(
        description=(
            "Deprecated since 2026-12-23. Scheduled for retirement on 2027-12-31 at 00:00 UTC. "
            "Use GET /api/v2/groups/<group_name> instead and use the device_ids to fetch facts for specific devices using GET devices"
        )
    )
    def get(self, group_name):
        """Get os version of all devices in a group"""
        try:
            group_os_versions = groups_osversion_populate(group_name)
        except ValueError as e:
            return (
                empty_result(status="error", data="Exception while getting group {}: {}".format(group_name, str(e))),
                404,
            )
        except Exception as e:
            return (
                empty_result(status="error", data="Exception while getting group {}: {}".format(group_name, str(e))),
                500,
            )
        result = {"groups": group_os_versions}
        return empty_result(status="success", data=result)


api.add_resource(GroupsApi, "")
api.add_resource(GroupsApiByName, "/<string:group_name>")
api.add_resource(GroupsApiByNameOsversion, "/<string:group_name>/os_version")
