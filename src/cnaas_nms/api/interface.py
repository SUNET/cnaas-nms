import datetime
from typing import Any, List, Optional

from flask import make_response, request
from flask_restx import Namespace, Resource, fields, inputs, reqparse
from pydantic import TypeAdapter, ValidationError

from cnaas_nms.api.generic import empty_result
from cnaas_nms.db.device import Device
from cnaas_nms.db.interface import Interface, InterfaceConfigType
from cnaas_nms.db.session import sqla_session
from cnaas_nms.db.settings import get_settings
from cnaas_nms.db.settings_fields import InterfaceDescription
from cnaas_nms.db.vlan_references import find_undefined_interface_vlans, resolve_existing_vlanid
from cnaas_nms.devicehandler.interface_state import (
    BOUNCE_INTERVAL_MAX,
    BOUNCE_INTERVAL_MIN,
    bounce_interfaces,
    get_interface_states,
)
from cnaas_nms.devicehandler.sync_history import add_sync_event
from cnaas_nms.tools.security import get_identity, login_required
from cnaas_nms.version import __api_version__

api = Namespace("device", description="API for handling interfaces", prefix="/api/{}".format(__api_version__))

interfacedata_model = api.model(
    "interfacedata",
    {
        "untagged_vlan": fields.Raw(required=False, description="VLAN ID or name", example="STUDENTS"),
        "tagged_vlan_list": fields.List(
            fields.Raw(), required=False, description="List of VLAN IDs or names", example=["STUDENTS", "EMPLOYEES"]
        ),
        "tagged_vlan_groups": fields.List(
            fields.Raw(), required=False, description="List of VLAN group names", example=["GROUP1", "GROUP2"]
        ),
        "description": fields.String(required=False, description="Interface description", example="Access point"),
        "enabled": fields.Boolean(required=False, example=True),
        "aggregate_id": fields.Integer(required=False, example=-1, description="LACP ID"),
        "bpdu_filter": fields.Boolean(required=False, example=True),
        "redundant_link": fields.Boolean(required=False, example=True),
        "tags": fields.List(fields.String(), required=False, description="List of tags", example=["tag1", "tag2"]),
        "cli_append_str": fields.String(required=False),
    },
)

interface_model = api.model(
    "interface",
    {
        "configtype": fields.String(
            required=True,
            description=(
                "Type of interface, can be: ACCESS_AUTO, ACCESS_UNTAGGED, ACCESS_TAGGED, "
                "ACCESS_UPLINK, ACCESS_DOWNLINK, MLAG_PEER"
            ),
            example="ACCESS_AUTO",
        ),
        "data": fields.Nested(interfacedata_model),
    },
)

interfacename_model = api.model(
    "interfacename",
    {
        "interfacename": fields.Nested(interface_model, required=True),
    },
)

interfaces_model = api.model(
    "interfaces",
    {
        "interfaces": fields.Nested(interfacename_model, required=True),
    },
)

bounce_model = api.model(
    "bounce",
    {
        "bounce_interfaces": fields.List(
            fields.String(), required=True, description="List of interface names", example=["Ethernet1"]
        ),
        "interval": fields.Integer(
            required=False,
            min=BOUNCE_INTERVAL_MIN,
            max=BOUNCE_INTERVAL_MAX,
            description="Seconds to stay down before coming back up",
            example=20,
        ),
    },
)

export_parser = reqparse.RequestParser()
export_parser.add_argument("include_uplinks", type=inputs.boolean, default=False, location="args")
export_parser.add_argument("include_downlinks", type=inputs.boolean, default=True, location="args")
export_parser.add_argument("include_descriptions", type=inputs.boolean, default=True, location="args")


class InterfaceApi(Resource):
    @login_required
    def get(self, hostname):
        """List all interfaces"""
        result = empty_result()
        result["data"] = {"interfaces": []}
        with sqla_session() as session:  # type: ignore
            dev = session.query(Device).filter(Device.hostname == hostname).one_or_none()
            if not dev:
                return empty_result("error", "Device not found"), 404
            result["data"]["hostname"] = dev.hostname
            intfs = session.query(Interface).filter(Interface.device == dev).all()
            intf: Interface
            interfaces = []
            for intf in intfs:
                ifdict = intf.as_dict()
                ifdict["indexnum"] = Interface.interface_index_num(ifdict["name"])
                interfaces.append(ifdict)
            result["data"]["interfaces"] = sorted(interfaces, key=lambda i: i["indexnum"])
        return result

    @login_required
    @api.expect(interfaces_model)
    def put(self, hostname):
        """Take a map of interfaces and associated values to update.
        Example:
            {"interfaces": {"Ethernet1": {"configtype": "ACCESS_AUTO"}}}
        """
        json_data = request.get_json()
        data = {}
        errors = []
        device_settings = None
        with sqla_session() as session:  # type: ignore
            dev: Optional[Device] = session.query(Device).filter(Device.hostname == hostname).one_or_none()
            if not dev:
                return empty_result("error", "Device not found"), 404

            updated = False
            if "interfaces" in json_data and isinstance(json_data["interfaces"], dict):
                for if_name, if_dict in json_data["interfaces"].items():
                    if not isinstance(if_dict, dict):
                        errors.append("Each interface must have a dict with data to update")
                        continue
                    intf: Optional[Interface] = (
                        session.query(Interface)
                        .filter(Interface.device == dev)
                        .filter(Interface.name == if_name)
                        .one_or_none()
                    )
                    if not intf:
                        errors.append(f"Interface {if_name} not found")
                        continue
                    if intf.data and isinstance(intf.data, dict):
                        intfdata_original: dict[str, Any] = dict(intf.data)
                        intfdata: dict[str, Any] = dict(intf.data)
                    else:
                        intfdata_original = {}
                        intfdata = {}
                    configtype_original = intf.configtype

                    if "configtype" in if_dict and if_dict["configtype"]:
                        try:
                            configtype = if_dict["configtype"].upper()
                        except AttributeError:
                            errors.append("configtype is not a string")
                        else:
                            if InterfaceConfigType.has_name(configtype):
                                if intf.configtype != InterfaceConfigType[configtype]:
                                    intf.configtype = InterfaceConfigType[configtype]
                                    data[if_name] = {"configtype": configtype}
                            else:
                                errors.append(f"Invalid configtype received: {configtype}")

                    if "data" in if_dict and if_dict["data"]:
                        # Verify that users do not specificy port tagged_vlan_list and tagged_vlan_groups at the same time
                        if if_dict.get("data", {}).get("tagged_vlan_list") and if_dict.get("data", {}).get(
                            "tagged_vlan_groups"
                        ):
                            errors.append(
                                "Cannot specify both tagged_vlan_list and tagged_vlan_groups for interface {}".format(
                                    if_name
                                )
                            )
                            intf.configtype = configtype_original
                            data.pop(if_name, None)
                            continue

                        # TODO: maybe this validation should be done via
                        #  pydantic if it gets more complex
                        if not device_settings:
                            device_settings, _ = get_settings(dev, dev.device_type)
                        if "vxlan" in if_dict["data"]:
                            vlan_id = resolve_existing_vlanid(if_dict["data"]["vxlan"], device_settings["vxlans"])
                            if vlan_id:
                                intfdata["vxlan"] = vlan_id
                            else:
                                errors.append(
                                    "Specified VXLAN {} is not present in {}".format(if_dict["data"]["vxlan"], hostname)
                                )
                        if "untagged_vlan" in if_dict["data"]:
                            if if_dict["data"]["untagged_vlan"] is None:
                                if "untagged_vlan" in intfdata:
                                    del intfdata["untagged_vlan"]
                            else:
                                vlan_id = resolve_existing_vlanid(
                                    if_dict["data"]["untagged_vlan"], device_settings["vxlans"]
                                )
                                if vlan_id:
                                    intfdata["untagged_vlan"] = vlan_id
                                else:
                                    errors.append(
                                        "Specified VLAN {} is not present in {}".format(
                                            if_dict["data"]["untagged_vlan"], hostname
                                        )
                                    )
                        if "tagged_vlan_list" in if_dict["data"]:
                            if isinstance(if_dict["data"]["tagged_vlan_list"], list):
                                vlan_id_list: list[int] = []
                                missing_vlans: list[str] = []
                                for vlan in if_dict["data"]["tagged_vlan_list"]:
                                    vlan_id = resolve_existing_vlanid(vlan, device_settings["vxlans"])
                                    if vlan_id is None:
                                        missing_vlans.append(str(vlan))
                                    else:
                                        vlan_id_list.append(vlan_id)
                                if not missing_vlans:
                                    intfdata["tagged_vlan_list"] = vlan_id_list
                                    # Reset tagged_vlan_groups
                                    intfdata["tagged_vlan_groups"] = None
                                else:
                                    errors.append(
                                        "Some VLANs {} are not present in {}".format(", ".join(missing_vlans), hostname)
                                    )
                            else:
                                errors.append(
                                    "tagged_vlan_list should be of type list, found {}".format(
                                        type(if_dict["data"]["tagged_vlan_list"])
                                    )
                                )
                        if "tagged_vlan_groups" in if_dict["data"]:
                            if isinstance(if_dict["data"]["tagged_vlan_groups"], list):
                                # Validate that the tagged_vlan_groups are all present in the devices settings
                                device_vlan_groups = device_settings.get("vlan_groups").keys()
                                for group in if_dict["data"]["tagged_vlan_groups"]:
                                    if group not in device_vlan_groups:
                                        errors.append(f"VLAN group {group} does not exist")
                                if not errors:
                                    intfdata["tagged_vlan_groups"] = if_dict["data"]["tagged_vlan_groups"]
                                    # Reset tagged_vlan_list
                                    intfdata["tagged_vlan_list"] = None
                            else:
                                errors.append(
                                    "tagged_vlan_groups should be of type list, found {}".format(
                                        type(if_dict["data"]["tagged_vlan_groups"])
                                    )
                                )
                        if "neighbor" in if_dict["data"]:
                            if isinstance(if_dict["data"]["neighbor"], str) and Device.valid_hostname(
                                if_dict["data"]["neighbor"]
                            ):
                                intfdata["neighbor"] = if_dict["data"]["neighbor"]
                            elif if_dict["data"]["neighbor"] is None:
                                if "neighbor" in intfdata:
                                    del intfdata["neighbor"]
                            else:
                                errors.append(
                                    "Neighbor must be valid hostname, got: {}".format(if_dict["data"]["neighbor"])
                                )
                        if "neighbor_id" in if_dict["data"]:
                            if isinstance(if_dict["data"]["neighbor_id"], int):
                                intfdata["neighbor_id"] = if_dict["data"]["neighbor_id"]
                            elif if_dict["data"]["neighbor_id"] is None:
                                if "neighbor_id" in intfdata:
                                    del intfdata["neighbor_id"]
                            else:
                                errors.append(
                                    "Neighbor_id must be valid integer, got: {}".format(if_dict["data"]["neighbor_id"])
                                )
                        if "description" in if_dict["data"]:
                            try:
                                description: str | None = TypeAdapter(InterfaceDescription | None).validate_python(
                                    if_dict["data"]["description"]
                                )
                            except ValidationError:
                                errors.append(
                                    f"Description for {if_name} must be a string of 0-64 characters without "
                                    f"double quotes, backslashes or control characters, got: "
                                    f"{if_dict['data']['description']!r}"
                                )
                            else:
                                if description:
                                    intfdata["description"] = description
                                elif "description" in intfdata:
                                    del intfdata["description"]
                        if "enabled" in if_dict["data"]:
                            if type(if_dict["data"]["enabled"]) is bool:
                                intfdata["enabled"] = if_dict["data"]["enabled"]
                            else:
                                errors.append(
                                    "Enabled must be a bool, true or false, got: {}".format(if_dict["data"]["enabled"])
                                )
                        if "aggregate_id" in if_dict["data"]:
                            if type(if_dict["data"]["aggregate_id"]) is int:
                                intfdata["aggregate_id"] = if_dict["data"]["aggregate_id"]
                            elif if_dict["data"]["aggregate_id"] is None:
                                if "aggregate_id" in intfdata:
                                    del intfdata["aggregate_id"]
                            else:
                                errors.append(
                                    "Aggregate ID must be an integer: {}".format(if_dict["data"]["aggregate_id"])
                                )
                        if "bpdu_filter" in if_dict["data"]:
                            if type(if_dict["data"]["bpdu_filter"]) is bool:
                                intfdata["bpdu_filter"] = if_dict["data"]["bpdu_filter"]
                            else:
                                errors.append(
                                    "bpdu_filter must be a bool, true or false, got: {}".format(
                                        if_dict["data"]["bpdu_filter"]
                                    )
                                )
                        if "redundant_link" in if_dict["data"]:
                            if type(if_dict["data"]["redundant_link"]) is bool:
                                intfdata["redundant_link"] = if_dict["data"]["redundant_link"]
                            else:
                                errors.append(
                                    "redundant_link must be a bool, true or false, got: {}".format(
                                        if_dict["data"]["redundant_link"]
                                    )
                                )
                        if "tags" in if_dict["data"]:
                            if isinstance(if_dict["data"]["tags"], list):
                                intfdata["tags"] = if_dict["data"]["tags"]
                            else:
                                errors.append(
                                    "tags should be of type list, found {}".format(type(if_dict["data"]["tags"]))
                                )
                        if "cli_append_str" in if_dict["data"]:
                            if isinstance(if_dict["data"]["cli_append_str"], str):
                                intfdata["cli_append_str"] = if_dict["data"]["cli_append_str"]
                            else:
                                errors.append(
                                    "cli_append_str must be a string, got: {}".format(if_dict["data"]["cli_append_str"])
                                )
                    elif "data" in if_dict and not if_dict["data"]:
                        intfdata: None = None  # type: ignore [no-redef]

                    # Previously unused VLAN fields becomes used when changing configtype,
                    # make sure they are still defined for the device
                    if intf.configtype != configtype_original:
                        if not device_settings:
                            device_settings, _ = get_settings(dev, dev.device_type)
                        undefined_vlans = find_undefined_interface_vlans(
                            intfdata, intf.configtype, device_settings["vxlans"]
                        )
                        if undefined_vlans:
                            errors.append(
                                "Interface {} has VLANs {} configured that are not present in {}, "
                                "update VLANs before changing configtype to {}".format(
                                    if_name,
                                    ", ".join(str(vlan) for vlan in undefined_vlans),
                                    hostname,
                                    intf.configtype.name,
                                )
                            )
                            intf.configtype = configtype_original
                            data.pop(if_name, None)
                    if intf.configtype != configtype_original:
                        updated = True

                    if intfdata != intfdata_original:
                        intf.data = intfdata
                        updated = True
                        if if_name in data:
                            data[if_name]["data"] = intfdata
                        else:
                            data[if_name] = {"data": intfdata}

            if updated:
                dev.synchronized = False
                add_sync_event(hostname, "interface_updated", get_identity())

        if errors:
            if data:
                ret = {"errors": errors, "updated": data}
            else:
                ret = {"errors": errors}
            return empty_result(status="error", data=ret), 400
        else:
            return empty_result(status="success", data={"updated": data})


class InterfaceExportApi(Resource):
    @login_required
    @api.expect(export_parser)
    def get(self, hostname):
        """Export all interfaces for local download"""
        args = export_parser.parse_args()
        result: dict[str, dict] = {"interfaces": {}}
        with sqla_session() as session:  # type: ignore
            dev = session.query(Device).filter(Device.hostname == hostname).one_or_none()
            if not dev:
                return empty_result("error", "Device not found"), 404
            intfs = session.query(Interface).filter(Interface.device == dev).all()
            intf: Interface
            for intf in intfs:
                session.expunge(intf)  # don't modify the database
                if not args["include_uplinks"] and intf.configtype == InterfaceConfigType.ACCESS_UPLINK:
                    continue
                if not args["include_downlinks"] and intf.configtype == InterfaceConfigType.ACCESS_DOWNLINK:
                    continue
                ifdict = intf.as_dict()
                del ifdict["name"]
                del ifdict["device_id"]
                if not args["include_descriptions"]:
                    if "data" in ifdict and ifdict["data"] and "description" in ifdict["data"]:
                        del ifdict["data"]["description"]
                result["interfaces"][intf.name] = ifdict

        response = make_response(result)
        response.headers["Content-type"] = "application/json"
        timestamp_str: str = datetime.datetime.isoformat(datetime.datetime.now(), timespec="seconds")
        response.headers["Content-Disposition"] = f"attachment; filename={hostname}-interfaces-{timestamp_str}.json"
        return response


class InterfaceStatusApi(Resource):
    @login_required
    def get(self, hostname):
        """List all interfaces status"""
        result = empty_result()
        try:
            result["data"] = {"interface_status": get_interface_states(hostname)}
        except ValueError as e:
            return empty_result("error", "Could not get interface states, invalid input: {}".format(e)), 400
        except Exception as e:
            return empty_result("error", "Could not get interface states, unknon exception: {}".format(e)), 400
        return result

    @login_required
    @api.expect(bounce_model)
    def put(self, hostname):
        """Bounce selected interfaces, optionally for a given interval"""
        json_data = request.get_json()

        if "bounce_interfaces" in json_data and isinstance(json_data["bounce_interfaces"], list):
            interfaces: List[str] = json_data["bounce_interfaces"]
            interval = json_data.get("interval")
            if interval is not None and (
                type(interval) is not int or not BOUNCE_INTERVAL_MIN <= interval <= BOUNCE_INTERVAL_MAX
            ):
                return (
                    empty_result(
                        status="error",
                        data="interval must be an integer between {} and {} seconds".format(
                            BOUNCE_INTERVAL_MIN, BOUNCE_INTERVAL_MAX
                        ),
                    ),
                    400,
                )
            try:
                bounce_success = bounce_interfaces(hostname, interfaces, interval=interval)
            except ValueError as e:
                return empty_result(status="error", data=str(e)), 400
            except Exception as e:
                return empty_result(status="error", data=str(e)), 500

            if bounce_success:
                return empty_result(status="success", data="Bounced interfaces: {}".format(", ".join(interfaces)))
            else:
                return empty_result(
                    status="success", data="No error, but no interfaces changed state: {}".format(", ".join(interfaces))
                )
        else:
            return empty_result(status="error", data="Unknown action"), 400


api.add_resource(InterfaceApi, "/<string:hostname>/interfaces")
api.add_resource(InterfaceExportApi, "/<string:hostname>/interfaces_export")
api.add_resource(InterfaceStatusApi, "/<string:hostname>/interface_status")
