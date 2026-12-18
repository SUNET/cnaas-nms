import re
from dataclasses import dataclass
from typing import List, Optional, TypeGuard

from cnaas_nms.db.device import Device, DeviceState, DeviceType
from cnaas_nms.db.helper import find_mgmtdomain_peer
from cnaas_nms.db.interface import Interface, InterfaceConfigType
from cnaas_nms.db.session import sqla_session
from cnaas_nms.db.settings import get_settings
from cnaas_nms.tools.log import get_logger


@dataclass(frozen=True)
class VlanGroupRef:
    """Reference to a VLAN group name in tagged_vlan_groups"""

    name: str

    def __str__(self) -> str:
        return "group {}".format(self.name)


VlanRef = tuple[str, "int | str | VlanGroupRef"]
BrokenVlanRefs = dict[str, set[VlanRef]]

# Changed files with these names can make existing VLAN references invalid
VLAN_REFERENCE_TRIGGER_FILES = {"vxlans.yml", "groups.yml"}

# VLAN fields used for each access interface configtype, other configtypes might have
# leftover VLAN fields from a previous configtype that are not used in config
ACCESS_CONFIGTYPE_VLAN_FIELDS: dict[InterfaceConfigType, tuple[str, ...]] = {
    InterfaceConfigType.ACCESS_UNTAGGED: ("untagged_vlan",),
    InterfaceConfigType.ACCESS_TAGGED: ("untagged_vlan", "tagged_vlan_list", "tagged_vlan_groups"),
}
ALL_VLAN_FIELDS = ("untagged_vlan", "tagged_vlan_list", "tagged_vlan_groups")
VLAN_RANGE_RE = re.compile(r"^\d+-\d+$")


class VlanReferenceError(Exception):
    pass


def vlan_references_affected(changed_files: set[str]) -> bool:
    """Check if any changed settings file can affect VLAN references"""
    return any(filename.rsplit("/", 1)[-1] in VLAN_REFERENCE_TRIGGER_FILES for filename in changed_files)


def resolve_vlanid(vlan_name: str, vxlans: dict) -> Optional[int]:
    logger = get_logger()
    if type(vlan_name) is int:
        return int(vlan_name)
    if not isinstance(vlan_name, str):
        return None
    for vxlan_name, vxlan_data in vxlans.items():
        try:
            if vxlan_data["vlan_name"] == vlan_name or vxlan_name == vlan_name:
                return int(vxlan_data["vlan_id"])
        except (KeyError, ValueError) as e:
            logger.error("Could not resolve VLAN ID for VLAN name {}: {}".format(vlan_name, str(e)))
            return None
    return None


def resolve_vlanid_list(vlan_name_list: List[str], vxlans: dict) -> List[int]:
    if not isinstance(vlan_name_list, list):
        return []
    ret = []
    for vlan_name in vlan_name_list:
        vlan_id = resolve_vlanid(vlan_name, vxlans)
        if vlan_id:
            ret.append(vlan_id)
    return ret


def _vlan_exists(vlan: int | str, vxlans: dict) -> bool:
    if isinstance(vlan, int):
        return any(vxlan_data.get("vlan_id") == vlan for vxlan_data in vxlans.values())
    return resolve_vlanid(vlan, vxlans) is not None


def _is_vlan_ref(vlan: object) -> TypeGuard[int | str]:
    """VLAN ID or name, ranges like "1-10" are not single references"""
    if isinstance(vlan, bool):
        return False
    return isinstance(vlan, int) or (isinstance(vlan, str) and not VLAN_RANGE_RE.match(vlan))


def _interface_vlans(
    intf_data: Optional[dict], fields: tuple[str, ...] = ALL_VLAN_FIELDS, groups_override_list: bool = True
) -> list[int | str | VlanGroupRef]:
    """Get untagged_vlan, tagged_vlan_list and tagged_vlan_groups entries in fields that are
    used in config, ranges like "1-10" are skipped.

    Only one of tagged_vlan_list and tagged_vlan_groups is used, same as when generating config:
    for access interfaces tagged_vlan_list has precedence, for dist/core tagged_vlan_groups.
    """
    if not intf_data:
        return []
    vlans: list[int | str | VlanGroupRef] = []
    untagged_vlan = intf_data.get("untagged_vlan")
    if "untagged_vlan" in fields and _is_vlan_ref(untagged_vlan):
        vlans.append(untagged_vlan)
    tagged_vlan_list = intf_data.get("tagged_vlan_list") if "tagged_vlan_list" in fields else None
    tagged_vlan_groups = intf_data.get("tagged_vlan_groups") if "tagged_vlan_groups" in fields else None
    use_groups = bool(tagged_vlan_groups) and (groups_override_list or not tagged_vlan_list)
    if use_groups and isinstance(tagged_vlan_groups, list):
        vlans.extend(VlanGroupRef(group) for group in tagged_vlan_groups if isinstance(group, str))
    elif not use_groups and isinstance(tagged_vlan_list, list):
        vlans.extend(vlan for vlan in tagged_vlan_list if _is_vlan_ref(vlan))
    return vlans


def _vlan_ref_exists(vlan: int | str | VlanGroupRef, vxlans: dict, vlan_groups: dict) -> bool:
    if isinstance(vlan, VlanGroupRef):
        return vlan.name in vlan_groups
    return _vlan_exists(vlan, vxlans)


def _resolve_mirror_interfaces(session, dev: Device, interfaces: list[dict]) -> list[tuple[str, Optional[dict]]]:
    """Replace ifclass mirror interfaces with the interface settings of the mgmtdomain peer,
    the same way as when generating config"""
    if not any(intf.get("ifclass") == "mirror" for intf in interfaces):
        return [(intf.get("name", ""), intf) for intf in interfaces]
    logger = get_logger()
    peer_interfaces: dict[str, dict] = {}
    try:
        peer_device = find_mgmtdomain_peer(session, dev)
        peer_settings, _ = get_settings(peer_device, peer_device.device_type, peer_device.model)
        peer_interfaces = {intf.get("name", ""): intf for intf in peer_settings.get("interfaces") or []}
    except Exception as e:
        logger.debug("Could not read mirror interfaces of {} peer to check VLAN references: {}".format(dev.hostname, e))
    ret: list[tuple[str, Optional[dict]]] = []
    for intf in interfaces:
        name = intf.get("name", "")
        if intf.get("ifclass") == "mirror":
            ret.append((name, peer_interfaces.get(name)))
        else:
            ret.append((name, intf))
    return ret


def find_broken_vlan_references() -> BrokenVlanRefs:
    """Find interfaces referencing VLANs that are not defined in vxlans for that device,
    or VLAN groups that are not defined in vlan_groups.

    Access switch interfaces are read from the database, only VLAN fields used by the
    interface configtype are checked. Dist/core interfaces are read from settings.
    Mirror interfaces use the interface settings of the mgmtdomain peer.
    Devices where settings can not be read are skipped, so this does not raise on
    missing or invalid settings.
    """
    logger = get_logger()
    broken: BrokenVlanRefs = {}
    with sqla_session() as session:  # type: ignore
        devices = (
            session.query(Device)
            .filter(Device.state == DeviceState.MANAGED)
            .filter(Device.device_type.in_([DeviceType.ACCESS, DeviceType.DIST, DeviceType.CORE]))
            .all()
        )
        for dev in devices:
            try:
                settings, _ = get_settings(dev, dev.device_type, dev.model)
            except Exception as e:
                logger.debug("Could not read settings for {} to check VLAN references: {}".format(dev.hostname, e))
                continue
            vxlans = settings.get("vxlans") or {}
            vlan_groups = settings.get("vlan_groups") or {}
            groups_override_list = dev.device_type != DeviceType.ACCESS

            interfaces: list[tuple[str, Optional[dict], tuple[str, ...]]]
            if dev.device_type == DeviceType.ACCESS:
                access_intfs = session.query(Interface).filter(Interface.device_id == dev.id).all()
                interfaces = [
                    (intf.name, intf.data, ACCESS_CONFIGTYPE_VLAN_FIELDS.get(intf.configtype, ()))
                    for intf in access_intfs
                ]
            else:
                interfaces = [
                    (name, data, ALL_VLAN_FIELDS)
                    for name, data in _resolve_mirror_interfaces(session, dev, settings.get("interfaces") or [])
                ]

            for intf_name, intf_data, fields in interfaces:
                for vlan in _interface_vlans(intf_data, fields, groups_override_list):
                    if not _vlan_ref_exists(vlan, vxlans, vlan_groups):
                        broken.setdefault(dev.hostname, set()).add((intf_name, vlan))
    return broken


def check_new_broken_vlan_references(before: BrokenVlanRefs) -> None:
    """Raise VlanReferenceError if there are broken VLAN references that did not exist before.

    Broken references that existed before are only logged as warnings.
    """
    logger = get_logger()
    after = find_broken_vlan_references()
    new_broken: list[str] = []
    existing_broken: list[str] = []
    for hostname, refs in sorted(after.items()):
        for intf_name, vlan in sorted(refs, key=str):
            ref_str = "{} {} VLAN {}".format(hostname, intf_name, vlan)
            if (intf_name, vlan) in before.get(hostname, set()):
                existing_broken.append(ref_str)
            else:
                new_broken.append(ref_str)
    if existing_broken:
        logger.warning("Interfaces already referencing undefined VLANs: {}".format(", ".join(existing_broken)))
    if new_broken:
        raise VlanReferenceError(
            "Settings update would remove VLANs still used by interfaces: {}".format(", ".join(new_broken))
        )
