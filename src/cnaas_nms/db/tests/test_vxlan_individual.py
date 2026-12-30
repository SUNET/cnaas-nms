from contextlib import contextmanager

import pytest
from pydantic import ValidationError

import cnaas_nms.db.settings as settings_module
import cnaas_nms.devicehandler.sync_devices as sync_module
from cnaas_nms.db.device import Device, DeviceState, DeviceType
from cnaas_nms.db.settings import SettingsSyntaxError, check_settings_syntax, filter_yamldata
from cnaas_nms.db.settings_fields.vxlans import f_vxlans


def vxlan(**kwargs):
    return {"vni": 10100, "vlan_id": 100, "vlan_name": "TEST", **kwargs}


def parsed(**kwargs):
    return f_vxlans(vxlans={"test": vxlan(**kwargs)}).model_dump()["vxlans"]["test"]


def test_mode_inference_for_legacy_vxlans():
    assert parsed()["mode"] == "l2"
    assert parsed(vrf="TENANT", ipv4_gw="192.0.2.1/24")["mode"] == "l3_anycast"
    assert parsed(vrf="TENANT", ipv6_gw="2001:db8::1/64")["mode"] == "l3_anycast"


@pytest.mark.parametrize("model", [f_vxlans, settings_module.f_root])
def test_vxlan_schema_offers_all_modes_and_retains_discriminated_branches(model):
    schema = model.model_json_schema()
    vxlan_schema = schema["$defs"]["VXLAN"]
    modes = {"l2", "l3_anycast", "l3_individual"}
    assert set(vxlan_schema["properties"]["mode"]["enum"]) == modes
    mapping = vxlan_schema["discriminator"]["mapping"]
    assert set(mapping) == modes
    assert {branch["$ref"] for branch in vxlan_schema["oneOf"]} == set(mapping.values())
    for mode, reference in mapping.items():
        branch = schema["$defs"][reference.removeprefix("#/$defs/")]
        assert branch["properties"]["mode"]["const"] == mode
        assert branch["additionalProperties"] is False


def test_mode_specific_fields():
    l2 = parsed()
    anycast = parsed(vrf="TENANT", ipv4_gw="192.0.2.1/24")
    individual = parsed(vrf="TENANT", device_ipv4={"d1": "192.0.2.2/24"})
    assert "igmp_snooping" in l2
    assert "vrf" not in l2
    assert "ipv4_gw" not in l2
    assert "dhcp_relays" not in l2
    assert "igmp_snooping" not in anycast
    assert "igmp_snooping" not in individual
    assert individual["vxlan_host_route"] is True


def test_mode_less_host_route_false_is_preserved():
    assert parsed(vrf="TENANT", ipv4_gw="192.0.2.1/24", vxlan_host_route=False)["vxlan_host_route"] is False
    assert parsed(vxlan_host_route=False)["vxlan_host_route"] is False


def test_legacy_l3_igmp_error_location_includes_igmp_snooping():
    settings = {
        "vxlans": {
            "test": vxlan(
                vrf="TENANT",
                ipv4_gw="192.0.2.1/24",
                igmp_snooping={"querier": {"version": 4}},
            )
        }
    }
    with pytest.raises(SettingsSyntaxError, match=r"vxlans->test->igmp_snooping->querier->version"):
        check_settings_syntax(settings, {})


@pytest.mark.parametrize(
    "values",
    [
        {"mode": "l2", "ipv4_gw": "192.0.2.1/24", "vrf": "TENANT"},
        {"mode": "l3_anycast", "ipv4_gw": "192.0.2.1/24", "vrf": "TENANT", "device_ipv4": {}},
        {"mode": "l3_anycast", "ipv4_gw": "192.0.2.1/24", "vrf": "TENANT", "igmp_snooping": {}},
        {"mode": "l2", "unexpected_field": True},
        {"mode": "l3_individual", "vrf": "TENANT"},
        {"vrf": "TENANT", "device_ipv4": {}, "device_ipv6": {"d1": "2001:db8::2/64"}},
        {"vrf": "TENANT", "ipv4_gw": "192.0.2.1/24", "device_ipv4": {"d1": "192.0.2.1/24"}},
        {"vrf": "TENANT", "ipv4_gw": "192.0.2.1/24", "device_ipv4": {"d1": "192.0.3.2/24"}},
        {"vrf": "TENANT", "ipv6_gw": "2001:db8::1/64", "device_ipv6": {"d1": "2001:db8:1::2/64"}},
        {"vrf": "TENANT", "ipv4_secondaries": ["192.0.2.2/24"], "device_ipv4": {"d1": "192.0.2.2/24"}},
        {"vrf": "TENANT", "device_ipv4": {"d1": "192.0.2.2/24", "d2": "192.0.2.2/24"}},
        {"vrf": "TENANT", "device_ipv4": {"d1": "192.0.2.2/24", "d2": "192.0.2.3/25"}},
        {"vrf": "TENANT", "device_ipv6": {"d1": "2001:db8::2/64", "d2": "2001:db8::2/64"}},
        {"vrf": "TENANT", "device_ipv6": {"d1": "2001:db8::2/64", "d2": "2001:db8:1::2/64"}},
    ],
)
def test_invalid_vxlan_settings(values):
    with pytest.raises(ValidationError):
        parsed(**values)


def test_validation_error_retains_field_location():
    settings = {"vxlans": {"test": vxlan(vlan_id=5000)}}
    with pytest.raises(SettingsSyntaxError, match="vxlans->test->l2->vlan_id"):
        check_settings_syntax(settings, {})


def test_legacy_l2_ignores_routed_fields_with_warning(caplog):
    config = parsed(vrf="TENANT", enabled=False)
    assert "vrf" not in config
    assert "enabled" not in config
    assert "ignoring unsupported fields" in caplog.text


@pytest.mark.filterwarnings("error::UserWarning")
def test_read_vxlans_file_before_validation(tmp_path):
    directory = tmp_path / "global"
    directory.mkdir()
    (directory / "vxlans.yml").write_text(
        "vxlans:\n  test:\n    vni: 10100\n    vlan_id: 100\n    vlan_name: TEST\n"
        "    vrf: TENANT\n    groups: [dist]\n    device_ipv4:\n      d1: 192.0.2.2/24\n"
        "  other:\n    vni: 10200\n    vlan_id: 200\n    vlan_name: OTHER\n    groups: [other]\n"
    )
    result, _ = settings_module.read_settings(str(tmp_path), ["global", "vxlans.yml"], "test", {}, {}, ["dist"], "d1")
    assert set(result["vxlans"]) == {"test"}
    assert check_settings_syntax(result, {})["vxlans"]["test"]["mode"] == "l3_individual"


def test_filter_preserves_device_address_mapping():
    data = {"vxlans": {"test": vxlan(groups=["dist"], device_ipv4={"devices": "192.0.2.2/24"})}}
    assert filter_yamldata(data, ["dist"], "d1")["vxlans"]["test"]["device_ipv4"] == {"devices": "192.0.2.2/24"}


def test_filter_does_not_preserve_vxlan_name_as_address_mapping():
    data = {"vxlans": {"device_ipv4": vxlan(groups=["dist"])}}
    assert "device_ipv4" not in filter_yamldata(data, ["dist-b"], "d1").get("vxlans", {})


def test_each_configured_family_requires_the_device_address():
    settings = {
        "vxlans": {
            "test": parsed(
                vrf="TENANT",
                device_ipv4={"d1": "192.0.2.2/24", "d2": "192.0.2.3/24"},
                device_ipv6={"d1": "2001:db8::2/64"},
            )
        }
    }
    settings_module.validate_individual_vxlans("d1", settings)
    with pytest.raises(SettingsSyntaxError, match="missing device_ipv6 address for d2"):
        settings_module.validate_individual_vxlans("d2", settings)
    with pytest.raises(SettingsSyntaxError, match="missing device_ipv4 address for d3"):
        settings_module.validate_individual_vxlans("d3", settings)


@pytest.mark.parametrize("hostname", ["dist1.123.example.org", "Dist1.example.org."])
def test_individual_addresses_preserve_inventory_hostname(hostname):
    assert Device.valid_hostname(hostname)
    settings = check_settings_syntax(
        {
            "vxlans": {
                "test": vxlan(
                    vrf="TENANT",
                    device_ipv4={hostname: "192.0.2.2/24"},
                    device_ipv6={hostname: "2001:db8::2/64"},
                )
            }
        },
        {},
    )
    assert list(settings["vxlans"]["test"]["device_ipv4"]) == [hostname]
    assert list(settings["vxlans"]["test"]["device_ipv6"]) == [hostname]
    settings_module.validate_individual_vxlans(hostname, settings)


@pytest.mark.parametrize("family,address", [("device_ipv4", "192.0.2.2/24"), ("device_ipv6", "2001:db8::2/64")])
@pytest.mark.parametrize("hostname", ["-dist", "dist-", "dist..example", "dist.example..", "a" * 64])
def test_individual_addresses_reject_invalid_inventory_hostnames(family, address, hostname):
    assert not Device.valid_hostname(hostname)
    with pytest.raises(ValidationError, match="Invalid device hostname"):
        parsed(vrf="TENANT", **{family: {hostname: address}})


@pytest.mark.parametrize(
    ("device_type", "managed_address", "should_fail"),
    [(DeviceType.DIST, True, False), (DeviceType.DIST, False, True), (DeviceType.ACCESS, False, False)],
)
def test_settings_refresh_checks_dist_addresses(monkeypatch, device_type, managed_address, should_fail):
    managed = Device(id=1, hostname="d1", device_type=device_type, state=DeviceState.MANAGED)
    hostname = "d1" if managed_address else "d3"
    source = {"vxlans": {"test": parsed(vrf="TENANT", device_ipv4={hostname: "192.0.2.2/24"})}}

    class FakeQuery:
        def __init__(self, values):
            self.values = values

        def filter(self, *args):
            return self

        def all(self):
            return self.values

    class FakeSession:
        def query(self, model):
            return FakeQuery([managed] if model is Device else [])

    @contextmanager
    def fake_session():
        yield FakeSession()

    monkeypatch.setattr(settings_module, "sqla_session", fake_session)
    monkeypatch.setattr(settings_module, "get_settings", lambda *args: (source, {}))
    monkeypatch.setattr(settings_module, "check_vlan_collisions", lambda *args: None)
    monkeypatch.setattr(settings_module, "check_routing_policies", lambda *args: None)
    if should_fail:
        with pytest.raises(SettingsSyntaxError, match="missing device_ipv4 address for d1"):
            settings_module.check_settings_collisions()
    else:
        settings_module.check_settings_collisions()


def test_populate_device_vars_exposes_explicit_addresses(monkeypatch, tmp_path):
    device = Device(
        id=1,
        hostname="d1",
        device_type=DeviceType.DIST,
        state=DeviceState.MANAGED,
        platform="eos",
        management_ip="192.0.2.100",
        infra_ip="192.0.2.101",
    )
    config = parsed(
        vrf="TENANT",
        device_ipv4={"d1": "192.0.2.1/24", "d2": "192.0.2.2/24"},
    )
    source = {
        "vxlans": {"test": config},
        "interfaces": [],
        "evpn_peers": [],
        "access_lists": {},
        "network_definitions": {},
        "service_definitions": {},
        "system_access_lists": {},
    }

    (tmp_path / "eos").mkdir()
    (tmp_path / "eos" / "mapping.yml").write_text("DIST: {}\n")
    monkeypatch.setattr(sync_module, "get_settings", lambda *args: (source, {}))
    monkeypatch.setattr(sync_module, "get_generated_access_lists", lambda *args, **kwargs: {})
    monkeypatch.setattr(sync_module, "get_template_repo_path", lambda *args: str(tmp_path))
    monkeypatch.setattr(sync_module, "get_environment_secrets", lambda: {})
    monkeypatch.setattr(sync_module, "get_evpn_peers", lambda *args: [])
    monkeypatch.setattr(sync_module.cnaas_nms.db.helper, "get_all_mgmtdomains", lambda *args: [])
    monkeypatch.setattr(Device, "get_neighbors", lambda *args: [])
    monkeypatch.setattr(Device, "get_linknet_localif_mapping", lambda *args: {})
    result = sync_module.populate_device_vars(None, object(), device)
    assert result["vxlans"]["test"]["device_ipv4"] == {"d1": "192.0.2.1/24", "d2": "192.0.2.2/24"}


def test_failed_settings_read_restores_temporary_device_attributes(monkeypatch):
    device = Device(id=1, hostname="old", device_type=DeviceType.UNKNOWN, platform="eos")

    def fail_settings(*args):
        raise SettingsSyntaxError("invalid settings")

    monkeypatch.setattr(sync_module, "get_settings", fail_settings)
    with pytest.raises(SettingsSyntaxError, match="invalid settings"):
        sync_module.populate_device_vars(None, object(), device, "new", DeviceType.DIST)
    assert device.hostname == "old"
    assert device.device_type == DeviceType.UNKNOWN
