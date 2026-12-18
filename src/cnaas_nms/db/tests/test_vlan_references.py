from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import pytest

from cnaas_nms.db import vlan_references
from cnaas_nms.db.device import DeviceType
from cnaas_nms.db.interface import InterfaceConfigType
from cnaas_nms.db.vlan_references import (
    VlanGroupRef,
    VlanReferenceError,
    check_new_broken_vlan_references,
    find_broken_vlan_references,
    vlan_references_affected,
)

VXLANS = {
    "student_vxlan": {"vlan_id": 500, "vlan_name": "STUDENT"},
    "staff_vxlan": {"vlan_id": 501, "vlan_name": "STAFF"},
}


def make_dev(hostname, device_type):
    dev = MagicMock()
    dev.hostname = hostname
    dev.device_type = device_type
    return dev


def make_intf(name, data, configtype=InterfaceConfigType.ACCESS_TAGGED):
    intf = MagicMock()
    intf.name = name
    intf.data = data
    intf.configtype = configtype
    return intf


def make_session(devices, access_interfaces):
    session = MagicMock()
    session.query.return_value.filter.return_value.filter.return_value.all.return_value = devices
    session.query.return_value.filter.return_value.all.return_value = access_interfaces

    @contextmanager
    def _session():
        yield session

    return _session


@pytest.mark.parametrize(
    "changed_files,expected",
    [
        ({"global/vxlans.yml"}, True),
        ({"devices/sw1/vxlans.yml"}, True),
        ({"global/groups.yml"}, True),
        ({"devices/sw1/interfaces.yml", "global/base_system.yml"}, False),
        (set(), False),
    ],
)
def test_vlan_references_affected(changed_files, expected):
    assert vlan_references_affected(changed_files) == expected


def test_find_broken_access_references():
    dev = make_dev("eosaccess", DeviceType.ACCESS)
    interfaces = [
        make_intf("Ethernet1", {"untagged_vlan": 500, "tagged_vlan_list": [501, 502]}),
        make_intf("Ethernet2", {"untagged_vlan": 600}),
        make_intf("Ethernet3", {"untagged_vlan": "STAFF", "tagged_vlan_list": ["student_vxlan"]}),
        make_intf("Ethernet4", None),
    ]
    with (
        patch.object(vlan_references, "sqla_session", make_session([dev], interfaces)),
        patch.object(vlan_references, "get_settings", return_value=({"vxlans": VXLANS}, {})),
    ):
        assert find_broken_vlan_references() == {"eosaccess": {("Ethernet1", 502), ("Ethernet2", 600)}}


def test_find_broken_access_only_checks_fields_used_by_configtype():
    dev = make_dev("eosaccess", DeviceType.ACCESS)
    leftover = {"untagged_vlan": 600, "tagged_vlan_list": [601]}
    interfaces = [
        make_intf("Ethernet1", leftover, InterfaceConfigType.ACCESS_AUTO),
        make_intf("Ethernet2", leftover, InterfaceConfigType.ACCESS_UPLINK),
        make_intf("Ethernet3", leftover, InterfaceConfigType.ACCESS_UNTAGGED),
        make_intf("Ethernet4", leftover, InterfaceConfigType.ACCESS_TAGGED),
    ]
    with (
        patch.object(vlan_references, "sqla_session", make_session([dev], interfaces)),
        patch.object(vlan_references, "get_settings", return_value=({"vxlans": VXLANS}, {})),
    ):
        assert find_broken_vlan_references() == {
            "eosaccess": {("Ethernet3", 600), ("Ethernet4", 600), ("Ethernet4", 601)}
        }


def test_find_broken_dist_references_skips_ranges():
    dev = make_dev("eosdist", DeviceType.DIST)
    settings = {
        "vxlans": VXLANS,
        "interfaces": [
            {"name": "Ethernet1", "untagged_vlan": 500, "tagged_vlan_list": [501, "1-10", 700, "GUEST-WIFI"]},
            {"name": "Ethernet2", "tagged_vlan_groups": ["all"]},
        ],
        "vlan_groups": {"all": [500, 501]},
    }
    with (
        patch.object(vlan_references, "sqla_session", make_session([dev], [])),
        patch.object(vlan_references, "get_settings", return_value=(settings, {})),
    ):
        assert find_broken_vlan_references() == {"eosdist": {("Ethernet1", 700), ("Ethernet1", "GUEST-WIFI")}}


def test_find_broken_access_vlan_groups():
    dev = make_dev("eosaccess", DeviceType.ACCESS)
    interfaces = [
        make_intf("Ethernet1", {"tagged_vlan_groups": ["exists"]}),
        make_intf("Ethernet2", {"tagged_vlan_groups": ["exists", "removed"]}),
        # tagged_vlan_list has precedence over tagged_vlan_groups for access interfaces
        make_intf("Ethernet3", {"tagged_vlan_list": [500], "tagged_vlan_groups": ["removed"]}),
        make_intf("Ethernet4", {"tagged_vlan_groups": ["removed"]}, InterfaceConfigType.ACCESS_UNTAGGED),
    ]
    settings = {"vxlans": VXLANS, "vlan_groups": {"exists": [500]}}
    with (
        patch.object(vlan_references, "sqla_session", make_session([dev], interfaces)),
        patch.object(vlan_references, "get_settings", return_value=(settings, {})),
    ):
        assert find_broken_vlan_references() == {"eosaccess": {("Ethernet2", VlanGroupRef("removed"))}}


def test_find_broken_access_vlan_groups_section_removed():
    dev = make_dev("eosaccess", DeviceType.ACCESS)
    interfaces = [make_intf("Ethernet1", {"tagged_vlan_groups": ["servers"]})]
    with (
        patch.object(vlan_references, "sqla_session", make_session([dev], interfaces)),
        patch.object(vlan_references, "get_settings", return_value=({"vxlans": VXLANS}, {})),
    ):
        assert find_broken_vlan_references() == {"eosaccess": {("Ethernet1", VlanGroupRef("servers"))}}


def test_find_broken_dist_vlan_groups_override_list():
    dev = make_dev("eosdist", DeviceType.DIST)
    settings = {
        "vxlans": VXLANS,
        "vlan_groups": {"exists": [500]},
        "interfaces": [
            # tagged_vlan_groups has precedence over tagged_vlan_list for dist/core interfaces
            {"name": "Ethernet1", "tagged_vlan_list": [700], "tagged_vlan_groups": ["exists"]},
            {"name": "Ethernet2", "tagged_vlan_groups": ["removed"]},
        ],
    }
    with (
        patch.object(vlan_references, "sqla_session", make_session([dev], [])),
        patch.object(vlan_references, "get_settings", return_value=(settings, {})),
    ):
        assert find_broken_vlan_references() == {"eosdist": {("Ethernet2", VlanGroupRef("removed"))}}


def test_find_broken_mirror_vlan_groups_uses_own_vlan_groups():
    dev = make_dev("eosdist1", DeviceType.DIST)
    peer = make_dev("eosdist2", DeviceType.DIST)
    dev_settings = {
        "vxlans": VXLANS,
        "vlan_groups": {},
        "interfaces": [{"name": "Ethernet1", "ifclass": "mirror"}],
    }
    peer_settings = {
        "vxlans": VXLANS,
        "vlan_groups": {"servers": [500]},
        "interfaces": [{"name": "Ethernet1", "ifclass": "port_template_trunk", "tagged_vlan_groups": ["servers"]}],
    }

    def fake_get_settings(device, device_type, model=None):
        return (dev_settings if device is dev else peer_settings), {}

    with (
        patch.object(vlan_references, "sqla_session", make_session([dev], [])),
        patch.object(vlan_references, "get_settings", side_effect=fake_get_settings),
        patch.object(vlan_references, "find_mgmtdomain_peer", return_value=peer),
    ):
        assert find_broken_vlan_references() == {"eosdist1": {("Ethernet1", VlanGroupRef("servers"))}}


def test_find_broken_mirror_uses_peer_interfaces():
    dev = make_dev("eosdist1", DeviceType.DIST)
    peer = make_dev("eosdist2", DeviceType.DIST)
    dev_settings = {
        "vxlans": {"staff_vxlan": VXLANS["staff_vxlan"]},
        "interfaces": [{"name": "Ethernet1", "ifclass": "mirror"}, {"name": "Ethernet2", "ifclass": "mirror"}],
    }
    peer_settings = {
        "vxlans": VXLANS,
        "interfaces": [
            {"name": "Ethernet1", "ifclass": "port_template_access", "untagged_vlan": 500},
            {"name": "Ethernet2", "ifclass": "port_template_access", "untagged_vlan": 501},
        ],
    }

    def fake_get_settings(device, device_type, model=None):
        return (dev_settings if device is dev else peer_settings), {}

    with (
        patch.object(vlan_references, "sqla_session", make_session([dev], [])),
        patch.object(vlan_references, "get_settings", side_effect=fake_get_settings),
        patch.object(vlan_references, "find_mgmtdomain_peer", return_value=peer),
    ):
        assert find_broken_vlan_references() == {"eosdist1": {("Ethernet1", 500)}}


def test_find_broken_mirror_without_peer_is_skipped():
    dev = make_dev("eosdist1", DeviceType.DIST)
    settings = {"vxlans": {}, "interfaces": [{"name": "Ethernet1", "ifclass": "mirror"}]}
    with (
        patch.object(vlan_references, "sqla_session", make_session([dev], [])),
        patch.object(vlan_references, "get_settings", return_value=(settings, {})),
        patch.object(vlan_references, "find_mgmtdomain_peer", side_effect=Exception("no mgmtdomain")),
    ):
        assert find_broken_vlan_references() == {}


def test_find_broken_skips_unreadable_settings():
    dev = make_dev("eosdist", DeviceType.DIST)
    with (
        patch.object(vlan_references, "sqla_session", make_session([dev], [])),
        patch.object(vlan_references, "get_settings", side_effect=Exception("settings missing")),
    ):
        assert find_broken_vlan_references() == {}


def test_check_new_broken_raises_only_for_new():
    before = {"eosaccess": {("Ethernet2", 600)}}
    after = {"eosaccess": {("Ethernet2", 600), ("Ethernet1", 501)}}
    with patch.object(vlan_references, "find_broken_vlan_references", return_value=after):
        with pytest.raises(VlanReferenceError, match="eosaccess Ethernet1 VLAN 501") as exc:
            check_new_broken_vlan_references(before)
    assert "600" not in str(exc.value)


def test_check_new_broken_allows_existing():
    before = {"eosaccess": {("Ethernet2", 600)}}
    with patch.object(vlan_references, "find_broken_vlan_references", return_value=before):
        check_new_broken_vlan_references(before)


def test_check_new_broken_vlan_group_message():
    after = {"eosaccess": {("Ethernet1", VlanGroupRef("servers"))}}
    with patch.object(vlan_references, "find_broken_vlan_references", return_value=after):
        with pytest.raises(VlanReferenceError, match="eosaccess Ethernet1 VLAN group servers"):
            check_new_broken_vlan_references({})
