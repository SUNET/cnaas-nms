from typing import Annotated, Self

from annotated_types import Ge, Le
from napalm import get_network_driver
from napalm.base.exceptions import ModuleImportError
from pydantic import BaseModel, Field, ValidationInfo, field_validator, model_validator
from pydantic.functional_validators import AfterValidator

from cnaas_nms.db.settings_fields.shared import (
    AccessListName,
    DomainName,
    Host,
    InterfaceName,
    NetName,
    TcpUdpPort,
    VlanId,
    VlanOptionEnum,
    vni_range_required_check,
)
from cnaas_nms.tools.log import get_logger


class f_ntp_server(BaseModel):
    host: Host


class f_radius_server(BaseModel):
    host: Host
    port: TcpUdpPort | None = None


class f_syslog_server(BaseModel):
    host: Host
    port: TcpUdpPort | None = None


class f_flow_collector(BaseModel):
    host: Host
    port: TcpUdpPort | None = None


class f_snmp_server(BaseModel):
    host: Host


class f_dns_server(BaseModel):
    host: Host


class f_dhcp_relay(BaseModel):
    host: Host


class f_internal_vlans(BaseModel):
    vlan_id_low: VlanId
    vlan_id_high: VlanId
    allocation_order: str = "ascending"

    @field_validator("vlan_id_high")
    @classmethod
    def vlan_id_high_greater_than_low(cls, v: int, info: ValidationInfo):
        if v and info.data["vlan_id_low"] >= v:
            raise ValueError("vlan_id_high must be greater than vlan_id_low")
        return v


class f_interface_tag(BaseModel):
    description: str = ""
    groups: list[str] | None = None


class f_port_template(BaseModel):
    description: str = ""
    vlan_config: VlanOptionEnum = VlanOptionEnum.TAGGED
    groups: list[str] | None = None


class f_port_mirror(BaseModel):
    ingress: list[InterfaceName] = []
    egress: list[InterfaceName] = []
    destination: InterfaceName

    @model_validator(mode="after")
    def validate_interfaces(self):
        if not self.ingress and not self.egress:
            raise ValueError("At least one ingress or egress interface is required")
        if self.destination in self.ingress + self.egress:
            raise ValueError("destination cannot also be an ingress or egress interface")
        return self


class f_user(BaseModel):
    username: str
    ssh_key: str | None = None
    uid: int | None = None
    password_hashes: dict[str, str] = Field(default_factory=dict)
    permissions: dict[str, str] = Field(default_factory=dict)

    # Legacy vendor-specific fields (deprecated)
    # Should be removed in a future version
    password_hash_arista: str | None = None
    password_hash_cisco: str | None = None
    password_hash_juniper: str | None = None
    permission_arista: str | None = None
    permission_cisco: str | None = None
    permission_juniper: str | None = None

    groups: list[str] = []

    def __init__(self, **data: object) -> None:
        if any(
            data.get(f"{field}_{vendor}") is not None
            for field in ("password_hash", "permission")
            for vendor in ("arista", "cisco", "juniper")
        ):
            get_logger().warning(
                "Vendor-specific user password_hash_* and permission_* fields are deprecated "
                "and will be removed in a future version. Use driver-keyed password_hashes and permissions instead."
            )
        super().__init__(**data)

    @field_validator("password_hashes", "permissions")
    @classmethod
    def validate_drivers(cls, values: dict[str, str]) -> dict[str, str]:
        for driver in values:
            try:
                get_network_driver(driver)
            except ModuleImportError as exc:
                raise ValueError(f"Unknown NAPALM driver: {driver!r}") from exc
        return values

    @model_validator(mode="after")
    def translate_legacy_fields(self) -> Self:
        for field, mapping_field, values in (
            ("password_hash", "password_hashes", self.password_hashes),
            ("permission", "permissions", self.permissions),
        ):
            for vendor, driver in (("arista", "eos"), ("cisco", "ios"), ("juniper", "junos")):
                legacy_field = f"{field}_{vendor}"
                legacy_value = getattr(self, legacy_field)
                if legacy_value is not None:
                    if driver in values and values[driver] != legacy_value:
                        raise ValueError(f"{legacy_field} conflicts with {mapping_field}.{driver}")
                    values[driver] = legacy_value
                elif driver in values:
                    setattr(self, legacy_field, values[driver])
        return self


class f_igmp_snooping(BaseModel):
    # Global igmp snooping variables
    enabled: Annotated[
        bool,
        Field(
            description="Global IGMP snooping toggle, should be left to true if you want IGMP snooping to be active."
        ),
    ] = True
    robustness_variable: Annotated[
        int, Ge(1), Le(3), Field(description="IGMP snooping robustness variable, must be between 1 and 3.")
    ] = 2


class f_base_system(BaseModel):
    ntp_servers: list[f_ntp_server] = []
    radius_servers: list[f_radius_server] = []
    syslog_servers: list[f_syslog_server] = []
    snmp_servers: list[f_snmp_server] = []
    dns_servers: list[f_dns_server] = []
    flow_collectors: list[f_flow_collector] = []
    dhcp_relays: list[f_dhcp_relay] | None = None
    internal_vlans: f_internal_vlans | None = None
    banner_login: str | None = None
    banner_motd: str | None = None
    dot1x_fail_vlan: VlanId | None = None
    igmp_snooping: f_igmp_snooping = Field(default_factory=f_igmp_snooping)
    cli_prepend_str: str = ""
    cli_append_str: str = ""
    organization_name: str = ""
    domain_name: DomainName | None = None
    users: list[f_user] = []
    dot1x_multi_host: bool = False
    poe_reboot_maintain: bool = False
    interface_tag_options: dict[str, f_interface_tag] = {}
    port_template_options: dict[str, f_port_template] = {}
    port_mirrors: dict[NetName, f_port_mirror] = {}
    vxlan_vni_range: Annotated[str, AfterValidator(vni_range_required_check)] | None = None
    arista_models_32bit: list[str] | None = None
    arista_models_arm: list[str] | None = None
    upgrade_post_waittime: dict[str, int] = {"default": 600}
    system_access_lists: list[AccessListName] = []
    # This is defined both in f_base_system and f_routing
    external_routing_policies: list[str] = []
