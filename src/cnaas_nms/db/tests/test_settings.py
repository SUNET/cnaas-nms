import os
import unittest
from pathlib import Path

import pytest
from pydantic import ValidationError

import cnaas_nms.db.settings as db_settings_module
from cnaas_nms.db.device import Device, DeviceType
from cnaas_nms.db.session import redis_session, sqla_session
from cnaas_nms.db.settings import (
    DIR_STRUCTURE,
    AccessListGenerationError,
    NMSRedisLRU,
    SettingsSyntaxError,
    VerifyPathException,
    VlanConflictError,
    check_bgp_neighbor_routemaps,
    check_settings_syntax,
    check_system_access_lists,
    check_vlan_collisions,
    f_root,
    get_device_primary_groups,
    get_generated_access_lists,
    get_group_settings,
    get_groups_priorities_sorted,
    get_settings,
    rebuild_settings_cache,
    verify_dir_structure,
)
from cnaas_nms.db.settings_fields import f_access_list, f_group, f_groups, f_user
from cnaas_nms.tools.yaml import yaml_safe_load


class SettingsTests(unittest.TestCase):
    @pytest.fixture(autouse=True)
    def requirements(self, postgresql, redis):
        """Ensures database fixtures are loaded for all tests."""
        pass

    def setUp(self):
        data_dir = Path(__file__).parent / "data"
        with open(os.path.join(data_dir, "testdata.yml"), "r") as f_testdata:
            self.testdata = yaml_safe_load(f_testdata)
        self.required_setting_keys = ["ntp_servers", "radius_servers"]
        self.cleandb()

    def tearDown(self):
        self.cleandb()

    def cleandb(self):
        with redis_session() as redis:  # type: ignore
            cache = NMSRedisLRU(redis)
            cache.clear_all_cache()
        with sqla_session() as session:  # type: ignore
            for hostname in ["testgroup_dev1"]:
                device = session.query(Device).filter(Device.hostname == hostname).one_or_none()
                if device:
                    session.delete(device)
                    session.commit()
                    rebuild_settings_cache()

    @pytest.mark.integration
    @pytest.mark.usefixtures("settings_directory")
    def test_get_settings_global(self):
        settings, _ = get_settings()
        # Assert that all required settings are set
        self.assertTrue(all(k in settings for k in self.required_setting_keys))

    @pytest.mark.integration
    @pytest.mark.usefixtures("settings_directory")
    def test_get_settings_devicetype(self):
        settings, _ = get_settings(device_type=DeviceType.DIST)
        # Assert that all required settings are set
        self.assertTrue(all(k in settings for k in self.required_setting_keys))

    @pytest.mark.integration
    @pytest.mark.usefixtures("settings_directory")
    def test_get_settings_device(self):
        settings, _ = get_settings(device=Device(hostname=self.testdata["testdevice"]), device_type=DeviceType.DIST)
        # Assert that all required settings are set
        self.assertTrue(all(k in settings for k in self.required_setting_keys))

    @pytest.mark.integration
    @pytest.mark.usefixtures("settings_directory")
    def test_get_settings_merge_keys(self):
        testgroup_dev1 = Device(hostname="testgroup_dev1", state="MANAGED", device_type=DeviceType.DIST)
        with sqla_session() as session:
            session.add(testgroup_dev1)
            session.flush()
            session.expunge(testgroup_dev1)

        rebuild_settings_cache()

        settings, _ = get_settings(device=testgroup_dev1)

        self.assertTrue("DEFAULT" in settings["prefix_sets"])
        self.assertTrue("infra-cpe-loopbacks" in settings["prefix_sets"])
        self.assertTrue("allow_default" in settings["routing_policies"])
        self.assertTrue("allow_infra_loopback" in settings["routing_policies"])

    @pytest.mark.integration
    @pytest.mark.usefixtures("settings_directory")
    def test_get_settings_redis_hit(self):
        """
        Run get_settings twice with the same device should execute get_settings only once
        """
        # Clear redis_cache
        db_settings_module.redis_lru_cache.clear_all_cache()

        # Counter to track actual executions
        call_count = {"count": 0}

        # Save the original undecorated logic
        original_func = db_settings_module.get_settings.__wrapped__

        # Define a spy wrapper
        def spy_get_settings(*args, **kwargs):
            call_count["count"] += 1
            return original_func(*args, **kwargs)

        # Reapply NMSRedisLRU decorator to the spy
        db_settings_module.get_settings = db_settings_module.redis_lru_cache(spy_get_settings)

        # First call, executes get_settings
        settings1, _ = db_settings_module.get_settings(
            device=Device(hostname=self.testdata["testdevice"]), device_type=DeviceType.DIST
        )

        # Second call, should hit the cache
        settings2, _ = db_settings_module.get_settings(
            device=Device(hostname=self.testdata["testdevice"]), device_type=DeviceType.DIST
        )

        # Assert get_settings runs once
        assert call_count["count"] == 1

        # Assert results are identical
        assert settings1 == settings2

    def test_settings_pathverification(self):
        # Assert that directory structure is actually verified by making sure an
        # is raised when looking in the filesystem root
        self.assertRaises(VerifyPathException, verify_dir_structure, "", DIR_STRUCTURE)

    def test_vlan_collisions(self):
        mgmt_vlans = {100}
        # Check colliding mgmt vlan
        devices_dict = {
            "device1": {
                "vxlans": {
                    "vxlan1": {
                        "vni": 100100,
                        "vrf": "vrf1",
                        "vlan_id": 100,
                        "vlan_name": "vlanname1",
                        "ipv4_gw": "10.0.0.1/24",
                    }
                }
            }
        }
        self.assertRaises(VlanConflictError, check_vlan_collisions, devices_dict, mgmt_vlans)
        # Check colliding vxlan vni in same device
        devices_dict = {
            "device1": {
                "vxlans": {
                    "vxlan1": {
                        "vni": 100200,
                        "vrf": "vrf1",
                        "vlan_id": 200,
                        "vlan_name": "vlanname1",
                        "ipv4_gw": "10.0.0.1/24",
                    },
                }
            },
            "device2": {
                "vxlans": {
                    "vxlan2": {
                        "vni": 100200,
                        "vrf": "vrf1",
                        "vlan_id": 201,
                        "vlan_name": "vlanname1",
                        "ipv4_gw": "10.0.1.1/24",
                    }
                }
            },
        }
        self.assertRaises(VlanConflictError, check_vlan_collisions, devices_dict, mgmt_vlans)
        # Check colliding vlan_id in same device
        devices_dict = {
            "device1": {
                "vxlans": {
                    "vxlan1": {
                        "vni": 100200,
                        "vrf": "vrf1",
                        "vlan_id": 200,
                        "vlan_name": "vlanname1",
                        "ipv4_gw": "10.0.0.1/24",
                    },
                    "vxlan2": {
                        "vni": 100201,
                        "vrf": "vrf1",
                        "vlan_id": 200,
                        "vlan_name": "vlanname2",
                        "ipv4_gw": "10.0.1.1/24",
                    },
                }
            }
        }
        self.assertRaises(VlanConflictError, check_vlan_collisions, devices_dict, mgmt_vlans)
        # Check colliding vlan name in same device
        devices_dict = {
            "eosaccess": {
                "vxlans": {
                    "vxlan1": {
                        "vni": 100200,
                        "vrf": "vrf1",
                        "vlan_id": 200,
                        "vlan_name": "vlanname1",
                        "ipv4_gw": "10.0.0.1/24",
                    },
                    "vxlan2": {
                        "vni": 100201,
                        "vrf": "vrf1",
                        "vlan_id": 201,
                        "vlan_name": "vlanname1",
                        "ipv4_gw": "10.0.1.1/24",
                    },
                }
            }
        }
        self.assertRaises(VlanConflictError, check_vlan_collisions, devices_dict, mgmt_vlans)
        # Check valid config
        devices_dict = {
            "device1": {
                "vxlans": {
                    "vxlan1": {
                        "vni": 100200,
                        "vrf": "vrf1",
                        "vlan_id": 200,
                        "vlan_name": "vlanname1",
                        "ipv4_gw": "10.0.0.1/24",
                    },
                }
            },
            "device2": {
                "vxlans": {
                    "vxlan2": {
                        "vni": 100201,
                        "vrf": "vrf1",
                        "vlan_id": 201,
                        "vlan_name": "vlanname1",
                        "ipv4_gw": "10.0.1.1/24",
                    }
                }
            },
        }
        self.assertIsNone(check_vlan_collisions(devices_dict, mgmt_vlans))

    def test_vxlan_name_key_collision(self):
        """Test that vxlan name cannot be the same as another vxlan key"""
        settings = {
            "vxlans": {
                "vxlan1": {
                    "vni": 100100,
                    "vlan_id": 100,
                    "vlan_name": "vxlan1",  # Ok to have the same name as the key within the same vxlan
                },
                "vxlan2": {
                    "vni": 100200,
                    "vlan_id": 200,
                    "vlan_name": "vxlan1",  # Exact name as another vxlan key
                },
            }
        }
        # Validate
        f_root(**settings)  # type: ignore

        with self.assertRaises(VlanConflictError):
            check_vlan_collisions({"eosaccess": settings}, mgmt_vlans=set())

    def test_routing_policy(self):
        test_device_name = "policytest"
        test_vrfs = [
            {
                "name": "testvrf",
                "neighbor_v4": [{"route_map_in": "routemap1", "route_map_out": "routemap1"}],
                "neighbor_v6": [{"route_map_in": "routemap2", "route_map_out": "routemap2"}],
            }
        ]
        with self.assertRaises(ValueError, msg="Undefined route map routemap1 should raise error"):
            check_bgp_neighbor_routemaps(test_device_name, test_vrfs, set())
        check_bgp_neighbor_routemaps(test_device_name, test_vrfs, {"routemap1", "routemap2"})
        with self.assertRaises(KeyError):
            check_bgp_neighbor_routemaps(test_device_name, [{"name": "emptyvrf"}], set())

    def test_groups_priorities_sorted(self):
        group_settings_dict = {
            "groups": [
                {"name": "DEFAULT", "group_priority": 1},
                {"name": "HIGH", "group_priority": 100},
                {"name": "NONE", "group_priority": 0},
            ]
        }
        result = get_groups_priorities_sorted(settings=f_groups(**group_settings_dict))
        # Groups with priority 0 is not evaluated in selecting primary group
        self.assertEqual(list(result.keys()), ["HIGH", "DEFAULT"], "Unexpected ordering of groups sorted by priority")
        self.assertNotEqual(
            list(result.keys()), ["DEFAULT", "HIGH"], "Unexpected ordering of groups sorted by priority"
        )

    @pytest.mark.integration
    @pytest.mark.usefixtures("settings_directory")
    def test_get_device_primary_group(self):
        before = get_device_primary_groups()
        after = get_device_primary_groups(no_cache=True)
        self.assertEqual(before, after)

    def test_groups_priorities_collission(self):
        group_settings_dict = {
            "groups": [
                {"name": "DEFAULT", "group_priority": 1},
                {"name": "HIGH", "group_priority": 100},
                {"name": "DUPLICATE", "group_priority": 100},
            ]
        }

        with self.assertRaises(ValueError, msg="Groups with same priority should raise ValueError"):
            f_groups(**group_settings_dict)
        # Remove duplicate entry
        del group_settings_dict["groups"][2]
        f_groups(**group_settings_dict)

    def test_groups_names_collission(self):
        group_settings_dict = {
            "groups": [
                {"name": "DEFAULT", "group_priority": 1},
                {"name": "OTHER_GROUP"},
                {"name": "DEFAULT"},
            ]
        }

        with self.assertRaises(ValueError, msg="Groups with same name should raise ValueError"):
            f_groups(**group_settings_dict)
        # Remove duplicate entry
        del group_settings_dict["groups"][2]
        f_groups(**group_settings_dict)

    def test_groups_device_filter(self):
        group_settings_dict = {
            "groups": [
                {"name": "DEFAULT", "group_priority": 1},
                {"name": "GROUP1", "device_filter": {"hostname": "eosdist1$"}},
                {"name": "ERROR_GROUP", "device_filter": {"hostname": "eosdist1$("}},
            ]
        }

        with self.assertRaises(ValueError, msg="Groups with bad regex should raise ValueError"):
            f_groups(**group_settings_dict)
        # Remove bad entry
        del group_settings_dict["groups"][2]
        f_groups(**group_settings_dict)

    def test_groups_templates_branches(self):
        group_settings_dict = {
            "groups": [
                {"name": "DEFAULT", "group_priority": 1},
                {
                    "name": "TEMPLATE1",
                    "device_filter": {"hostname": "eosdist1$"},
                    "group_priority": 100,
                    "templates_branch": "test1",
                },
                {"name": "NOT_PRIMARY_GROUP", "templates_branch": "test2"},
            ]
        }
        with self.assertRaises(
            ValidationError,
            msg="Group with template_branch set but no group_priority value should raise ValidationError",
        ):
            f_groups(**group_settings_dict).model_dump()

        # Remove bad entry
        del group_settings_dict["groups"][2]
        f_groups(**group_settings_dict).model_dump()

    @pytest.mark.integration
    @pytest.mark.usefixtures("settings_directory")
    def test_group_settings(self):
        settings, _ = get_group_settings()
        for group in settings.groups:
            self.assertEqual(type(group), f_group)
            assert callable(group.matches)

    @pytest.mark.integration
    @pytest.mark.usefixtures("settings_directory")
    def test_access_list(self):
        """Generate global acls from integration-test repo"""
        for platform in ["ios", "eos", "junos"]:
            device = Device(hostname=self.testdata["testdevice"], platform=platform)
            get_generated_access_lists(device)

    def test_access_list_option(self):
        """Test validate and generate access list option"""
        settings = {
            "access_lists": {
                "TEST_ACL_ESTABLISHED": {
                    "terms": [
                        {
                            "name": "permit-established",
                            "protocol": ["tcp", "udp"],
                            "option": "established",
                            "action": "accept",
                        }
                    ]
                },
                "TEST_ACL_TCP_ESTABLISHED": {
                    "terms": [
                        {
                            "name": "permit-tcp-established",
                            "protocol": ["tcp"],
                            "option": "tcp-established",
                            "action": "accept",
                        }
                    ]
                },
            },
            "system_access_lists": ["TEST_ACL_ESTABLISHED", "TEST_ACL_TCP_ESTABLISHED"],
        }
        # Validate and generate
        f_root(**settings)
        acls = get_generated_access_lists(platform="eos", settings=settings)
        self.assertEqual(len(acls.keys()), 2)

    def test_access_list_invalid_definition(self):
        """Test invalid network definitions"""
        settings = {
            "network_definitions": {
                "ONEONEONEONE": [{"address": "1.1.1.1"}, {"address": "2606:4700:4700::1111"}],  # noqa: S1313
                "ONEZEROZEROONE": [{"address": "1.0.0.1"}, {"address": "2606:4700:4700::1001"}],  # noqa: S1313
                "BOTH": [{"name": "ONEONE"}, {"name": "ONEZEROZEROONE"}],
            },
            "access_lists": {
                "TEST_ACL": {"terms": [{"name": "permit-all", "source-address": "BOTH", "action": "accept"}]}
            },
            "system_access_lists": ["TEST_ACL"],
        }
        with self.assertRaises(AccessListGenerationError):
            get_generated_access_lists(platform="eos", settings=settings)

    def test_access_list_no_terms(self):
        """Test acl no terms"""
        settings = {
            "access_lists": {"TEST_ACL": {"terms": []}},
        }
        with self.assertRaises(ValidationError):
            f_root(**settings)

    def test_access_list_non_unique_terms(self):
        """Test acl non unique terms"""
        settings = {
            "access_lists": {"TEST_ACL": {"terms": [{"name": "same"}, {"name": "same"}]}},
        }
        with self.assertRaises(ValidationError):
            f_root(**settings)

    def test_access_list_include_not_found(self):
        """Test include acl not found"""
        settings = {
            "access_lists": {"TEST_ACL": {"terms": [{"include": "NOT-FOUND-ACL"}]}},
        }
        with self.assertRaises(ValidationError):
            f_root(**settings)

    def test_access_list_include(self):
        """Test include acl"""
        settings = {
            "access_lists": {
                "INCLUDE-ACL": {"terms": [{"name": "some-acl", "action": "accept"}]},
                "TEST_ACL": {"terms": [{"include": "INCLUDE-ACL"}]},
            },
            "system_access_lists": ["TEST_ACL"],
        }
        f_root(**settings)
        acls = get_generated_access_lists(platform="eos", settings=settings)
        self.assertIn("TEST_ACL", acls.keys())
        self.assertEqual(len(acls), 1)

    def test_access_list_nested_include(self):
        """Test include acl"""
        settings = {
            "access_lists": {
                "INCLUDE-ACL1": {"terms": [{"include": "INCLUDE-ACL2"}]},
                "INCLUDE-ACL2": {"terms": [{"include": "INCLUDE-ACL3"}]},
                "INCLUDE-ACL3": {"terms": [{"include": "INCLUDE-ACL4"}]},
                "INCLUDE-ACL4": {"terms": [{"name": "some-acl", "action": "accept"}]},
                "TEST_ACL": {"terms": [{"include": "INCLUDE-ACL1"}]},
            },
            "system_access_lists": ["TEST_ACL"],
        }
        f_root(**settings)
        acls = get_generated_access_lists(platform="eos", settings=settings)
        self.assertIn("TEST_ACL", acls.keys())
        self.assertEqual(len(acls), 1)
        self.assertIn("remark some-acl", acls["TEST_ACL"])
        self.assertIn("permit ip any any", acls["TEST_ACL"])

    def test_access_list_circular_include(self):
        """Test include acl when acls are circularly included"""
        settings = {
            "access_lists": {
                "INCLUDE-ACL1": {"terms": [{"include": "INCLUDE-ACL2"}]},
                "INCLUDE-ACL2": {"terms": [{"name": "some-acl", "action": "accept"}, {"include": "INCLUDE-ACL1"}]},
                "TEST_ACL": {"terms": [{"include": "INCLUDE-ACL1"}]},
            },
            "system_access_lists": ["TEST_ACL"],
        }
        with self.assertRaises(ValidationError) as ctx:
            f_root(**settings)
        self.assertIn("Infinite recursion detected in access-list includes", str(ctx.exception))

    def test_access_list_include_non_unique(self):
        """Test include acl where the included terms are not unique together with the parent term names"""
        settings = {
            "access_lists": {
                "INCLUDE-ACL": {"terms": [{"name": "not-unique"}]},
                "TEST_ACL": {"terms": [{"include": "INCLUDE-ACL"}, {"name": "not-unique"}]},
            },
        }
        with self.assertRaises(ValidationError):
            f_root(**settings)

    @pytest.mark.integration
    @pytest.mark.usefixtures("settings_directory")
    def test_access_list_redis_hit(self):
        """
        Run get_generated_access_lists twice with the same device should execute get_settings only once
        """
        # Clear redis_cache
        db_settings_module.redis_lru_cache.clear_all_cache()

        # Counter to track actual executions
        call_count = {"count": 0}

        # Save the original undecorated logic
        original_func = db_settings_module._generate_acl.__wrapped__

        # Define a spy wrapper
        def spy_generate_acl(*args, **kwargs):
            call_count["count"] += 1
            return original_func(*args, **kwargs)

        # Reapply NMSRedisLRU decorator to the spy
        db_settings_module._generate_acl = db_settings_module.redis_lru_cache(spy_generate_acl)

        # First call, executes get_settings
        # Both devices should get global settings
        acls1 = db_settings_module.get_generated_access_lists(Device(hostname="acl-testdevice-a1", platform="eos"))

        acls2 = db_settings_module.get_generated_access_lists(Device(hostname="acl-testdevice-a1", platform="eos"))

        # Assert _generate_acl runs once
        assert call_count["count"] == 1

        # Assert results are identical
        assert acls1 == acls2

    def test_access_list_system_acl(self):
        system_acls = ["ACL-TEST"]
        acls = {"ACL-TEST": {"terms": [{"name": "permit-any", "action": "accept"}]}}
        # Works because the system_access_list is defined in access_lists
        check_system_access_lists({"system_access_lists": system_acls, "access_lists": acls})

        with self.assertRaises(SettingsSyntaxError):
            check_system_access_lists({"system_access_lists": system_acls, "access_lists": {}})

    def test_access_list_auto_from_vxlans(self):
        """vxlan that is allocated to a DeviceType.DIST will be auto included to be generated"""
        settings = {
            "vrfs": [{"name": "SOME_VRF", "vrf_id": 101}],
            "vxlans": {
                "SOME_VXLAN": {
                    "vni": 100101,
                    "vrf": "SOME_VRF",
                    "vlan_id": 101,
                    "vlan_name": "SOME_VXLAN",
                    "ipv4_gw": "192.168.0.1/24",  # noqa: S1313
                    "acl_ipv4_in": "SOME_VXLAN_IN",
                    "devices": ["testdevice-d1"],
                }
            },
            "access_lists": {"SOME_VXLAN_IN": {"terms": [{"name": "permit-any", "action": "accept"}]}},
        }

        # Validate settings
        f_root(**settings)
        # For a dist-switch it will automatically get and generate vxlan access-lists if found in access_lists.
        dist_acls = get_generated_access_lists(
            Device(hostname="testdevice-d1", platform="eos", device_type=DeviceType.DIST), settings=settings
        )

        self.assertIn("SOME_VXLAN_IN", dist_acls.keys())
        self.assertEqual(len(dist_acls), 1)

        # For access it will not be generated
        access_acls = get_generated_access_lists(
            Device(hostname="testdevice-a1", platform="eos", device_type=DeviceType.ACCESS), settings=settings
        )

        self.assertNotIn("SOME_VXLAN_IN", access_acls.keys())
        self.assertEqual(len(access_acls), 0)

    def test_access_list_auto_from_interfaces(self):
        """interfaces that is allocated to a device will be auto included to be generated"""
        settings = {
            "vrfs": [{"name": "SOME_VRF", "vrf_id": 101}],
            "interfaces": [
                {
                    "name": "Ethernet1",
                    "ifclass": "custom",
                    "vrf": "SOME_VRF",
                    "ipv4_address": "192.168.0.1/24",  # noqa: S1313
                    "acl_ipv4_in": "SOME_INTF_IN",
                }
            ],
            "access_lists": {"SOME_INTF_IN": {"terms": [{"name": "permit-any", "action": "accept"}]}},
        }

        # Validate settings
        f_root(**settings)
        # For all device-types if access lists are set on interfaces it will automatically generate them
        for devtype in [DeviceType.ACCESS, DeviceType.CORE, DeviceType.DIST, DeviceType.FIREWALL]:
            acls = get_generated_access_lists(
                Device(hostname="testdevice-x1", platform="eos", device_type=devtype), settings=settings
            )

            self.assertIn("SOME_INTF_IN", acls.keys())
            self.assertEqual(len(acls), 1)

    def test_access_list_juniper_srx(self):
        settings = {
            "vrfs": [{"name": "SOME_VRF", "vrf_id": 101}],
            "interfaces": [
                {
                    "name": "Ethernet1",
                    "ifclass": "custom",
                    "vrf": "SOME_VRF",
                    "ipv4_address": "192.168.0.1/24",  # noqa: S1313
                    "acl_ipv4_in": "ALL_TO_ALL",
                }
            ],
            "access_lists": {
                "ALL_TO_ALL": {
                    "header_map": {"srx": "from-zone all to-zone all {INET_FAMILY}"},
                    "terms": [{"name": "permit-any", "action": "accept"}],
                }
            },
        }

        # Validate settings
        f_root(**settings)

        firewall_device = Device(
            hostname="test-fw1", platform="junos", device_type=DeviceType.FIREWALL, model="SRX380-POE-AC"
        )
        acls = get_generated_access_lists(firewall_device, settings=settings)
        self.assertIn("ALL_TO_ALL", acls.keys())
        self.assertEqual(len(acls), 1)

    def test_access_list_juniper_srx_error(self):
        settings = {
            "vrfs": [{"name": "SOME_VRF", "vrf_id": 101}],
            "interfaces": [
                {
                    "name": "Ethernet1",
                    "ifclass": "custom",
                    "vrf": "SOME_VRF",
                    "ipv4_address": "192.168.0.1/24",  # noqa: S1313
                    "acl_ipv4_in": "ALL_TO_ALL",
                }
            ],
            "access_lists": {"ALL_TO_ALL": {"terms": [{"name": "permit-any", "action": "accept"}]}},
        }

        # Validate settings
        f_root(**settings)

        firewall_device = Device(
            hostname="test-fw1", platform="junos", device_type=DeviceType.FIREWALL, model="SRX380-POE-AC"
        )

        # Cannot render SRX acl without a custom header map
        with self.assertRaises(AccessListGenerationError):
            get_generated_access_lists(firewall_device, settings=settings)

    def test_access_list_f_access_list_header_map(self):
        """Verify f_access_list header_map, can be in napalm or aerleon platform syntax."""
        data = {
            "header_map": {"ios": "", "eos": "", "srx": "", "nxos": "", "cisconx": ""},
            "terms": [{"name": "permit-any", "action": "accept"}],
        }
        f_access_list(**data)

    def test_access_list_f_access_list_header_map_error(self):
        """Verify f_access_list header_map error"""
        # Invalid header_map key
        data = {"header_map": {"abc": "abc"}, "terms": [{"name": "permit-any", "action": "accept"}]}
        with self.assertRaises(ValidationError):
            f_access_list(**data)

    def test_access_list_network_reference(self):
        """Test that network references work and that they are generated correctly"""
        settings = {
            "vrfs": [{"name": "SOME_VRF", "vrf_id": 101}],
            "vxlans": {
                "SOME_VXLAN": {
                    "vni": 100101,
                    "vrf": "SOME_VRF",
                    "vlan_id": 101,
                    "vlan_name": "SOME_VXLAN",
                    "ipv4_gw": "192.168.0.1/24",  # noqa: S1313
                    "acl_ipv4_in": "SOME_VXLAN_IN",
                    "devices": ["testdevice-d1"],
                }
            },
            "network_definitions": {"VXLAN_REF": [{"path": "vxlans.SOME_VXLAN.[ipv4_gw]"}]},
            "access_lists": {
                "SOME_ACL": {"terms": [{"name": "permit-any", "destination-address": "VXLAN_REF", "action": "accept"}]}
            },
            "system_access_lists": ["SOME_ACL"],
        }

        # Validate settings
        f_root(**settings)

        acls = get_generated_access_lists(
            Device(hostname="testdevice-x1", platform="eos", device_type=DeviceType.DIST), settings=settings
        )

        self.assertIn("SOME_ACL", acls.keys())
        self.assertEqual(len(acls), 1)
        self.assertIn("192.168.0.0/24", acls["SOME_ACL"])  # noqa: S1313

    def test_access_list_network_reference_invalid(self):
        settings = {
            "network_definitions": {
                "VXLAN_REF": [{"path": "vxlans.*.."}]  # Not a valid jmespath
            }
        }

        with self.assertRaises(ValidationError):
            f_root(**settings)

    def test_access_list_network_reference_no_list(self):
        settings = {
            "vxlans": {
                "SOME_VXLAN": {
                    "vni": 100101,
                    "vrf": "SOME_VRF",
                    "vlan_id": 101,
                    "vlan_name": "SOME_VXLAN",
                    "ipv4_gw": "192.168.0.1/24",  # noqa: S1313
                    "acl_ipv4_in": "SOME_VXLAN_IN",
                    "devices": ["testdevice-d1"],
                }
            },
            "network_definitions": {"VXLAN_REF": [{"path": "vxlans.SOME_VXLAN.ipv4_gw"}]},
            "access_lists": {
                "SOME_ACL": {"terms": [{"name": "permit-any", "destination-address": "VXLAN_REF", "action": "accept"}]}
            },
            "system_access_lists": ["SOME_ACL"],
        }

        # Validate settings
        f_root(**settings)

        # No address = cannot render acl
        with self.assertRaises(AccessListGenerationError):
            get_generated_access_lists(
                Device(hostname="testdevice-x1", platform="eos", device_type=DeviceType.DIST), settings=settings
            )

    def test_access_list_network_reference_list_no_address(self):
        settings = {
            "vxlans": {
                "SOME_VXLAN": {
                    "vni": 100101,
                    "vrf": "SOME_VRF",
                    "vlan_id": 101,
                    "vlan_name": "SOME_VXLAN",
                    "ipv4_gw": "192.168.0.1/24",  # noqa: S1313
                    "acl_ipv4_in": "SOME_VXLAN_IN",
                    "devices": ["testdevice-d1"],
                }
            },
            "network_definitions": {"VXLAN_REF": [{"path": "vxlans.SOME_VXLAN.acl_ipv4_in"}]},
            "access_lists": {
                "SOME_ACL": {"terms": [{"name": "permit-any", "destination-address": "VXLAN_REF", "action": "accept"}]}
            },
            "system_access_lists": ["SOME_ACL"],
        }

        # Validate settings
        f_root(**settings)

        with self.assertRaises(AccessListGenerationError):
            get_generated_access_lists(
                Device(hostname="testdevice-x1", platform="eos", device_type=DeviceType.DIST), settings=settings
            )

    def test_access_list_network_reference_strip_cidr(self):
        """Test that network references work and that they are generated correctly with stripped cidr"""
        settings = {
            "vrfs": [{"name": "SOME_VRF", "vrf_id": 101}],
            "vxlans": {
                "SOME_VXLAN": {
                    "vni": 100101,
                    "vrf": "SOME_VRF",
                    "vlan_id": 101,
                    "vlan_name": "SOME_VXLAN",
                    "ipv4_gw": "192.168.0.1/24",  # noqa: S1313
                    "ipv6_gw": "2001:db8::1/64",  # noqa: S1313
                    "acl_ipv4_in": "SOME_VXLAN_IN",
                    "devices": ["testdevice-d1"],
                }
            },
            "network_definitions": {
                "VXLAN_REF": [{"path": "vxlans.SOME_VXLAN.[ipv4_gw, ipv4_secondaries, ipv6_gw][]", "strip_cidr": True}]
            },
            "access_lists": {
                "SOME_ACL": {
                    "inet_families": ["ipv4", "ipv6"],
                    "terms": [{"name": "permit-any", "destination-address": "VXLAN_REF", "action": "accept"}],
                }
            },
            "system_access_lists": ["SOME_ACL"],
        }

        # Validate settings
        f_root(**settings)

        acls = get_generated_access_lists(
            Device(hostname="testdevice-x1", platform="eos", device_type=DeviceType.DIST), settings=settings
        )

        self.assertIn("SOME_ACL", acls.keys())
        self.assertEqual(len(acls), 1)
        self.assertIn("host 192.168.0.1", acls["SOME_ACL"])  # noqa: S1313
        self.assertIn("2001:db8::1", acls["SOME_ACL"])  # noqa: S1313

    def test_access_list_empty_network_term_is_skipped(self):
        """Test acl omits terms with empty network references"""
        settings = {
            "snmp_servers": [],
            "network_definitions": {
                "EMPTY": [{"path": "snmp_servers[].host"}]  # This will be empty
            },
            "system_access_lists": ["SOME_ACL"],
            "access_lists": {
                "SOME_ACL": {
                    "skip_empty_network_definitions": True,
                    "terms": [
                        {"name": "permit-empty", "destination-address": "EMPTY", "action": "accept"},
                        {"name": "permit-any", "action": "accept"},
                    ],
                },
            },
        }

        # Validate settings
        f_root(**settings)

        dist_device = Device(hostname="test-dist1", platform="eos", device_type=DeviceType.DIST)
        acls = get_generated_access_lists(dist_device, settings=settings)
        self.assertIn("SOME_ACL", acls.keys())
        self.assertEqual(len(acls), 1)

    def test_access_list_jmespath_functions(self):
        """Test acl omits terms with empty network references using JMESPath with helper functions"""
        settings = {
            "extroute_bgp": None,
            "network_definitions": {
                "BGP-EMPTY": [
                    {"path": "arr(extroute_bgp.vrfs)[].[neighbor_v4[].peer_ipv4, neighbor_v6[].peer_ipv6][][]"}
                ]  # This will be empty and not error
            },
            "system_access_lists": ["JMESPATH_FUNCTIONS"],
            "access_lists": {
                "JMESPATH_FUNCTIONS": {
                    "skip_empty_network_definitions": True,
                    "terms": [
                        {"name": "permit-bgp-empty", "destination-address": "BGP-EMPTY", "action": "accept"},
                        {"name": "permit-any", "action": "accept"},  # Will be the only term
                    ],
                },
            },
        }

        # Validate settings
        f_root(**settings)

        dist_device = Device(hostname="test-dist1", platform="eos", device_type=DeviceType.DIST)
        acls = get_generated_access_lists(dist_device, settings=settings)
        self.assertIn("JMESPATH_FUNCTIONS", acls.keys())
        # Will not have the term with empty network references
        self.assertNotIn("permit-bgp-empty", acls["JMESPATH_FUNCTIONS"])

    def test_access_list_jmespath_other(self):
        """Test acl omits terms with empty network references using JMESPath with helper functions"""
        settings = {
            "extroute_bgp": None,
            "network_definitions": {
                "SOME_SUBNET": [{"address": "192.168.0.0/24"}],  # noqa: S1313
                "BGP-EMPTY": [
                    {"path": "arr(extroute_bgp.vrfs)[].[neighbor_v4[].peer_ipv4, neighbor_v6[].peer_ipv6][][]"}
                ],  # This will be empty
            },
            "system_access_lists": ["JMESPATH_FUNCTIONS_OTHER"],
            "access_lists": {
                "JMESPATH_FUNCTIONS_OTHER": {
                    "skip_empty_network_definitions": True,
                    "terms": [
                        {
                            "name": "permit-bgp-empty",
                            "destination-address": ["SOME_SUBNET", "BGP-EMPTY"],
                            "action": "accept",
                        },
                        {"name": "permit-any", "action": "accept"},  # Will be the only term
                    ],
                },
            },
        }

        # Validate settings
        f_root(**settings)

        dist_device = Device(hostname="test-dist1", platform="eos", device_type=DeviceType.DIST)
        acls = get_generated_access_lists(dist_device, settings=settings)
        self.assertIn("JMESPATH_FUNCTIONS_OTHER", acls.keys())
        # Removes the empty network definition but keeps the entire term
        self.assertIn("permit-bgp-empty", acls["JMESPATH_FUNCTIONS_OTHER"])

    def test_access_list_jmespath_functions_bgp(self):
        """Test acl network references using JMESPath"""
        settings = {
            "extroute_bgp": {
                "vrfs": [
                    {
                        "name": "MGMT",
                        "local_as": 64551,
                        "neighbor_v4": [
                            {
                                "peer_ipv4": "192.168.0.0",  # noqa: S1313
                                "peer_as": 65656,
                                "route_map_in": "ANY",
                                "route_map_out": "ANY",
                                "description": "",
                                "bfd": None,
                                "graceful_restart": None,
                                "next_hop_self": None,
                                "update_source": None,
                                "ebgp_multihop": None,
                                "maximum_routes": None,
                                "auth_type": None,
                                "auth_string": None,
                                "remove_private_as": None,
                                "cli_append_str": "",
                            }
                        ],
                    }
                ]
            },
            "network_definitions": {
                "BGP_NEIGHBORS": [
                    {"path": "arr(extroute_bgp.vrfs)[].neighbor_v4[].peer_ipv4"},
                    {"path": "arr(extroute_bgp.vrfs)[].neighbor_v6[].peer_ipv6"},
                ],
            },
            "system_access_lists": ["SOME_ACL_BGP"],
            "access_lists": {
                "SOME_ACL_BGP": {
                    "terms": [
                        {
                            "name": "permit-bgp",
                            "destination-address": "BGP_NEIGHBORS",
                            "action": "accept",
                        },
                        {"name": "permit-any", "action": "accept"},
                    ],
                },
            },
        }

        # Validate settings
        f_root(**settings)

        dist_device = Device(hostname="test-dist1", platform="eos", device_type=DeviceType.DIST)
        acls = get_generated_access_lists(dist_device, settings=settings)
        self.assertIn("SOME_ACL_BGP", acls.keys())
        self.assertIn("permit-bgp", acls["SOME_ACL_BGP"])

    def test_vlan_groups(self):
        settings = {"vlan_groups": {"GROUP1": [1, 2, 3, 20, "30-40", 50, 60, 3900]}}
        # Validate settings
        settings = f_root(**settings)  # pyright: ignore[reportArgumentType]

        # Assert that the vlan_group ranges are expanded
        self.assertEqual(
            set([1, 2, 3, 20, 30, 31, 32, 33, 34, 35, 36, 37, 38, 39, 40, 50, 60, 3900]),
            set(settings.vlan_groups["GROUP1"]),
        )

    def test_vlan_groups_invalid_range(self):
        """Wrong vlan range format"""
        for vlan_range in [["20..30"], ["1-"], ["30-10"], ["a-b"]]:
            settings = {"vlan_groups": {"GROUP1": vlan_range}}
            with self.assertRaises(ValidationError):
                f_root(**settings)  # pyright: ignore[reportArgumentType]

    def test_vlan_groups_invalid_vlan_id(self):
        """VLAN ID exceeds the valid range (1-4094)"""
        for vlan_id in [-1, 0, 5000]:
            settings = {"vlan_groups": {"GROUP1": [vlan_id]}}
            with self.assertRaises(ValidationError):
                f_root(**settings)  # pyright: ignore[reportArgumentType]

    def test_vlan_groups_invalid_type(self):
        for invalid_type in ["invalid_type", 3.14, None, {"some-key1": "value"}, [{"some-key2": True}], ["1", "2"]]:
            settings = {"vlan_groups": {"GROUP1": invalid_type}}
            with self.assertRaises(ValidationError):
                f_root(**settings)  # pyright: ignore[reportArgumentType]

    def test_settings_validation_ipv6_gw(self):
        settings = {
            "vxlans": {
                "VXLAN1": {
                    "vlan_name": "test1",
                    "vlan_id": 11,
                    "vrf": "test-vrf",
                    "vni": 1001,
                    "ipv6_gw": "2000:23:2003::0/64",
                }
            }
        }

        f_root(**settings)  # pyright: ignore[reportArgumentType]

    def test_settings_validation_ipv6_gw_error(self):
        settings = {
            "vxlans": {
                "VXLAN2": {
                    "vlan_name": "test2",
                    "vlan_id": 12,
                    "vrf": "test-vrf",
                    "vni": 1002,
                    "ipv6_gw": "2001:6b0:2401::g555",
                }
            }
        }

        with self.assertRaises(ValidationError) as context:
            f_root(**settings)  # pyright: ignore[reportArgumentType]

        self.assertIn("Input is not a valid IPv6 interface", str(context.exception))

    def test_settings_vxlan_igmp_snooping(self):
        # Valid settings
        settings = {
            "vxlans": {
                "VXLAN1": {
                    "vlan_name": "test1",
                    "vlan_id": 11,
                    "vrf": "test-vrf",
                    "vni": 1001,
                    "igmp_snooping": {
                        "enabled": True,
                        "querier": {
                            "enabled": True,
                            "query_interval": 125,  # example value
                        },
                    },
                }
            }
        }

        f_root(**settings)  # pyright: ignore[reportArgumentType]

    def test_settings_vxlan_igmp_snooping_error(self):
        # Invalid settings
        settings = {
            "vxlans": {
                "VXLAN1": {
                    "vlan_name": "test1",
                    "vlan_id": 11,
                    "vrf": "test-vrf",
                    "vni": 1001,
                    "igmp_snooping": {
                        "enabled": False,
                        "querier": {
                            "enabled": True,
                            "query_interval": 125,  # example value
                        },
                    },
                }
            }
        }

        with self.assertRaises(ValidationError) as context:
            f_root(**settings)  # pyright: ignore[reportArgumentType]
        self.assertIn("IGMP snooping querier cannot be set if IGMP snooping is disabled", str(context.exception))

    def test_settings_vxlan_log_warning_l2(self):
        settings = {
            "vxlans": {
                "VXLAN1": {
                    "vlan_name": "test1",
                    "vlan_id": 11,
                    "vrf": "test-vrf",
                    "enabled": False,
                    "vni": 1001,
                    "acl_ipv4_in": "ACL_IN",
                    "acl_ipv4_out": "ACL_OUT",
                    "acl_ipv6_in": "ACL6_IN",
                    "acl_ipv6_out": "ACL6_OUT",
                    "dhcp_relays": [{"host": "192.0.2.2"}],
                    "mtu": 1500,
                }
            }
        }

        with self.assertLogs(level="WARNING") as caplog:
            f_root(**settings)  # pyright: ignore[reportArgumentType]

        log_messages = [record.getMessage() for record in caplog.records]

        self.assertIn("VXLAN 'test1': VXLAN is in L2 mode, setting enabled to False will have no effect.", log_messages)
        self.assertIn("VXLAN 'test1': ACLs are set but VXLAN is in L2 mode, ACLs will have no effect.", log_messages)
        self.assertIn(
            "VXLAN 'test1': DHCP relays are set but VXLAN is in L2 mode, DHCP relays will have no effect.", log_messages
        )
        self.assertIn("VXLAN 'test1': MTU is set but VXLAN is in L2 mode, MTU will have no effect.", log_messages)

    def test_settings_vxlan_log_warning_l3(self):
        settings = {
            "vxlans": {
                "VXLAN1": {
                    "vlan_name": "test1",
                    "vlan_id": 11,
                    "vrf": "test-vrf",
                    "vni": 1001,
                    "ipv4_gw": "192.0.2.1/24",
                    "igmp_snooping": {"enabled": True, "querier": {"enabled": True, "version": 3}},
                }
            }
        }

        with self.assertLogs(level="WARNING") as caplog:
            f_root(**settings)  # pyright: ignore[reportArgumentType]

        log_messages = [record.getMessage() for record in caplog.records]

        self.assertIn(
            "VXLAN 'test1': IGMP snooping querier is a L2 feature, will have no effect in L3 mode.", log_messages
        )

    def test_settings_bfd(self):
        settings = {
            "interfaces": [
                {
                    "name": "Ethernet1",
                    "ifclass": "fabric",
                    "peer_hostname": "peer1",
                    "ipv4if": "192.168.0.0/31",  # noqa: S1313
                    "bfd": {"tx_interval": 500, "rx_interval": 500, "multiplier": 5},
                }
            ],
        }
        f_root(**settings)  # pyright: ignore[reportArgumentType]

    def test_settings_bfd_invalid(self):
        settings = {
            "interfaces": [
                {
                    "name": "Ethernet2",
                    "ifclass": "fabric",
                    "peer_hostname": "peer2",
                    "ipv4if": "192.168.0.1/31",  # noqa: S1313
                    "bfd": {"tx_interval": 10, "rx_interval": 10, "multiplier": 2},
                }
            ],
        }
        with self.assertRaises(ValidationError):
            f_root(**settings)  # pyright: ignore[reportArgumentType]

    def test_settings_ip_addresses_reach_templates_as_strings(self):
        # Templates handle these values as strings, for example host.split(".")
        settings = {
            "snmp_servers": [{"host": "192.0.2.10"}, {"host": "2001:db8::10"}],
            "extroute_static": {
                "vrfs": [
                    {
                        "name": "VRF1",
                        "ipv4": [{"destination": "198.51.100.0/24", "nexthop": "192.0.2.1"}],
                        "ipv6": [{"destination": "2001:db8:1::/48", "nexthop": "2001:db8::1"}],
                    }
                ]
            },
            "extroute_bgp": {
                "vrfs": [
                    {
                        "name": "VRF1",
                        "local_as": 64512,
                        "neighbor_v4": [
                            {"peer_ipv4": "192.0.2.2", "peer_as": 64513, "route_map_in": "in", "route_map_out": "out"}
                        ],
                        "neighbor_v6": [
                            {"peer_ipv6": "2001:db8::2", "peer_as": 64513, "route_map_in": "in", "route_map_out": "out"}
                        ],
                    }
                ]
            },
        }

        dumped = f_root(**settings).model_dump()  # pyright: ignore[reportArgumentType]

        self.assertEqual([server["host"] for server in dumped["snmp_servers"]], ["192.0.2.10", "2001:db8::10"])
        static_vrf = dumped["extroute_static"]["vrfs"][0]
        self.assertEqual(static_vrf["ipv4"][0]["nexthop"], "192.0.2.1")
        self.assertEqual(static_vrf["ipv6"][0]["nexthop"], "2001:db8::1")
        bgp_vrf = dumped["extroute_bgp"]["vrfs"][0]
        self.assertEqual(bgp_vrf["neighbor_v4"][0]["peer_ipv4"], "192.0.2.2")
        self.assertEqual(bgp_vrf["neighbor_v6"][0]["peer_ipv6"], "2001:db8::2")

    def test_settings_mac_definitions_reach_templates_unchanged(self):
        addresses = ["00:00:5e:00:53:01", "00:00:5E:00:53:00/40"]
        settings = {"mac_definitions": {"GATEWAYS": [{"address": address} for address in addresses]}}
        dumped = f_root(**settings).model_dump()  # pyright: ignore[reportArgumentType]
        self.assertEqual([entry["address"] for entry in dumped["mac_definitions"]["GATEWAYS"]], addresses)

    def test_settings_mac_definitions_reject_invalid_address(self):
        for address in ["192.0.2.1", "00:00:5e:00:53", "00:00:5e:00:53:00/49", "00-00-5e-00-53-01"]:
            settings = {"mac_definitions": {"GATEWAYS": [{"address": address}]}}
            with self.subTest(address=address), self.assertRaises(ValidationError):
                f_root(**settings)  # pyright: ignore[reportArgumentType]

    def test_settings_port_mirrors_reach_templates_unchanged(self):
        settings = {
            "port_mirrors": {"IDS": {"ingress": ["ae10", "ge-0/0/1"], "egress": ["ae10"], "destination": "ge-0/0/47"}}
        }
        dumped = f_root(**settings).model_dump()  # pyright: ignore[reportArgumentType]
        self.assertEqual(dumped["port_mirrors"], settings["port_mirrors"])

    def test_settings_port_mirrors_reject_invalid_session(self):
        invalid = {
            "no source": {"IDS": {"destination": "ge-0/0/47"}},
            "destination is a source": {"IDS": {"egress": ["ge-0/0/47"], "destination": "ge-0/0/47"}},
            "name with a space": {"IDS SENSOR": {"ingress": ["ae10"], "destination": "ge-0/0/47"}},
            "source with a space": {"IDS": {"ingress": ["not an interface"], "destination": "ge-0/0/47"}},
            "destination with a newline": {
                "IDS": {"ingress": ["ae10"], "destination": "ge-0/0/47\nset system host-name changed"}
            },
        }
        for scenario, port_mirrors in invalid.items():
            settings = {"port_mirrors": port_mirrors}
            with self.subTest(scenario), self.assertRaises(ValidationError):
                f_root(**settings)  # pyright: ignore[reportArgumentType]

    def test_settings_syntax_error_says_what_the_field_should_be(self):
        vxlan = {"vni": 100100, "vlan_id": 100, "vlan_name": "STUDENT"}
        invalid = {
            "vxlan vlan_id": ({"vxlans": {"student": {**vxlan, "vlan_id": 5000}}}, "Numeric 802.1Q VLAN ID, 1-4094"),
            "vxlan enabled": (
                {"vxlans": {"student": {**vxlan, "enabled": "maybe"}}},
                "Whether the VLAN interface is enabled.",
            ),
            "interface description": (
                {"interfaces": [{"name": "Ethernet1", "ifclass": "custom", "description": "x" * 65}]},
                "Interface description, 0-64 characters",
            ),
            "interface ifclass": (
                {"interfaces": [{"name": "Ethernet1", "ifclass": "uplink"}]},
                "Interface class: custom, downlink, fabric, mirror, or a port template",
            ),
        }
        for scenario, (settings, field_description) in invalid.items():
            with self.subTest(scenario):
                with self.assertRaises(SettingsSyntaxError) as error:
                    check_settings_syntax(settings, {})
                self.assertIn(f"field should be: {field_description}", str(error.exception))

    def test_settings_interface_names_accept_ranges(self):
        for name in ["Ethernet[1-4]", "ge-0/0/[0-3,8]"]:
            settings = {"interfaces": [{"name": name, "ifclass": "custom"}]}
            with self.subTest(name=name):
                f_root(**settings)  # pyright: ignore[reportArgumentType]

    def test_settings_interface_names_reject_other_text(self):
        for name in ["Ethernet1 Ethernet2", "Ethernet1\n description changed", "Ethernet[1-4"]:
            settings = {"interfaces": [{"name": name, "ifclass": "custom"}]}
            with self.subTest(name=name), self.assertRaises(ValidationError):
                f_root(**settings)  # pyright: ignore[reportArgumentType]


class TestUserSettings:
    @pytest.mark.parametrize("vendor,driver", [("arista", "eos"), ("cisco", "ios"), ("juniper", "junos")])
    @pytest.mark.parametrize("field,mapping", [("password_hash", "password_hashes"), ("permission", "permissions")])
    @pytest.mark.parametrize("legacy_input", [True, False])
    def test_user_fields_translate_both_ways(self, caplog, vendor, driver, field, mapping, legacy_input):
        legacy_field = f"{field}_{vendor}"
        value = "example-value"
        data = {legacy_field: value} if legacy_input else {mapping: {driver: value}}

        user = f_user(username="admin", **data)

        assert ("deprecated" in caplog.text) == legacy_input
        assert value not in caplog.text
        dumped = user.model_dump()
        assert dumped[legacy_field] == value
        assert dumped[mapping] == {driver: value}
        assert f_user.model_validate(dumped).model_dump() == dumped

    @pytest.mark.parametrize("vendor,driver", [("arista", "eos"), ("cisco", "ios"), ("juniper", "junos")])
    @pytest.mark.parametrize("field,mapping", [("password_hash", "password_hashes"), ("permission", "permissions")])
    def test_conflicting_user_fields_are_rejected(self, vendor, driver, field, mapping):
        legacy_field = f"{field}_{vendor}"
        with pytest.raises(ValidationError, match=rf"{legacy_field} conflicts with {mapping}\.{driver}"):
            f_user(username="admin", **{legacy_field: "legacy", mapping: {driver: "new"}})

    @pytest.mark.parametrize(
        "mapping,legacy_field", [("password_hashes", "password_hash_cisco"), ("permissions", "permission_cisco")]
    )
    def test_cisco_drivers_remain_independent(self, mapping, legacy_field):
        values = {driver: driver for driver in ("ios", "nxos", "nxos_ssh", "iosxr")}
        settings = {"users": [{"username": "admin", mapping: values}]}
        user = check_settings_syntax(settings, {})["users"][0]

        assert user[mapping] == values
        assert user[legacy_field] == "ios"

        values.pop("ios")
        user = f_user(username="admin", **{legacy_field: "legacy", mapping: values}).model_dump()
        assert user[mapping] == {**values, "ios": "legacy"}
        assert values == {driver: driver for driver in ("nxos", "nxos_ssh", "iosxr")}

        user = f_user(username="admin", **{mapping: values}).model_dump()
        assert user[legacy_field] is None

    @pytest.mark.parametrize("mapping", ["password_hashes", "permissions"])
    @pytest.mark.parametrize("driver", ["not_a_napalm_driver", ""])
    def test_unknown_user_drivers_are_rejected(self, mapping, driver):
        with pytest.raises(ValidationError, match="Unknown NAPALM driver"):
            f_user(username="admin", **{mapping: {driver: "value"}})
        with pytest.raises(SettingsSyntaxError, match="Unknown NAPALM driver"):
            check_settings_syntax({"users": [{"username": "admin", mapping: {driver: "value"}}]}, {})

    @pytest.mark.parametrize("mapping", ["password_hashes", "permissions"])
    @pytest.mark.parametrize("value", [None, "not-a-dictionary", {"ios": None}, {"ios": 15}])
    def test_invalid_user_mappings_are_rejected(self, mapping, value):
        with pytest.raises(ValidationError):
            f_user(username="admin", **{mapping: value})

    def test_null_legacy_fields_do_not_warn(self, caplog):
        user = f_user(username="admin", permission_cisco=None, password_hash_cisco=None)
        assert user.permissions == {}
        assert user.password_hashes == {}
        assert "deprecated" not in caplog.text


if __name__ == "__main__":
    unittest.main()
