from typing import Optional, Union

from cnaas_nms.db.device import Device, DeviceState, DeviceType
from cnaas_nms.db.interface import Interface
from cnaas_nms.db.session import sqla_session
from cnaas_nms.db.settings import get_settings
from cnaas_nms.tools.log import get_logger

VlanRef = tuple[str, Union[int, str]]
BrokenVlanRefs = dict[str, set[VlanRef]]

# Changed files with these names can make existing VLAN references invalid
VLAN_REFERENCE_TRIGGER_FILES = {"vxlans.yml", "groups.yml"}


class VlanReferenceError(Exception):
    pass


def vlan_references_affected(changed_files: set[str]) -> bool:
    """Check if any changed settings file can affect VLAN references"""
    return any(filename.rsplit("/", 1)[-1] in VLAN_REFERENCE_TRIGGER_FILES for filename in changed_files)


def _vlan_exists(vlan: Union[int, str], vxlans: dict) -> bool:
    for vxlan_name, vxlan_data in vxlans.items():
        if isinstance(vlan, int) and vxlan_data.get("vlan_id") == vlan:
            return True
        if isinstance(vlan, str) and vlan in (vxlan_name, vxlan_data.get("vlan_name")):
            return True
    return False


def _interface_vlans(intf_data: Optional[dict]) -> list[Union[int, str]]:
    """Get untagged_vlan and tagged_vlan_list entries, ranges like "1-10" are skipped"""
    if not intf_data:
        return []
    vlans: list[Union[int, str]] = []
    untagged_vlan = intf_data.get("untagged_vlan")
    if isinstance(untagged_vlan, (int, str)) and not isinstance(untagged_vlan, bool):
        vlans.append(untagged_vlan)
    tagged_vlan_list = intf_data.get("tagged_vlan_list")
    if isinstance(tagged_vlan_list, list):
        for vlan in tagged_vlan_list:
            if isinstance(vlan, int) and not isinstance(vlan, bool):
                vlans.append(vlan)
            elif isinstance(vlan, str) and "-" not in vlan:
                vlans.append(vlan)
    return vlans


def find_broken_vlan_references() -> BrokenVlanRefs:
    """Find interfaces referencing VLANs that are not defined in vxlans for that device.

    Access switch interfaces are read from the database, dist/core interfaces from settings.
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
                settings, _ = get_settings(dev, dev.device_type)
            except Exception as e:
                logger.debug("Could not read settings for {} to check VLAN references: {}".format(dev.hostname, e))
                continue
            vxlans = settings.get("vxlans") or {}

            interfaces: list[tuple[str, Optional[dict]]]
            if dev.device_type == DeviceType.ACCESS:
                access_intfs = session.query(Interface).filter(Interface.device_id == dev.id).all()
                interfaces = [(intf.name, intf.data) for intf in access_intfs]
            else:
                interfaces = [(intf.get("name", ""), intf) for intf in settings.get("interfaces") or []]

            for intf_name, intf_data in interfaces:
                for vlan in _interface_vlans(intf_data):
                    if not _vlan_exists(vlan, vxlans):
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
