from collections.abc import Mapping
from ipaddress import IPv4Address, IPv4Interface, IPv6Address, IPv6Interface
from typing import Annotated, Any, Literal, Self, cast

from annotated_types import Ge, Le
from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    SerializeAsAny,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)
from pydantic_core import InitErrorDetails

from cnaas_nms.db.settings_fields.base_system import f_dhcp_relay
from cnaas_nms.db.settings_fields.shared import (
    ConfigText,
    DeviceHostname,
    Mtu,
    NetName,
    ValidatedIPv4InterfaceString,
    ValidatedIPv6InterfaceString,
    VlanId,
    VlanIdRange,
    VxlanNetworkIdentifier,
    vlan_range_check,
)
from cnaas_nms.tools.log import get_logger


class f_vxlan_igmp_snooping_querier(BaseModel):
    enabled: bool = True
    query_interval: (
        Annotated[
            int,
            Ge(5),
            Le(3600),
            Field(description="IGMP snooping querier query interval in seconds, leave empty to use device defaults."),
        ]
        | None
    ) = None
    version: (
        Annotated[
            int,
            Ge(1),
            Le(3),
            Field(
                description="IGMP snooping querier version, must be between 1 and 3, leave empty to use device defaults."
            ),
        ]
        | None
    ) = None


class f_vxlan_igmp_snooping(BaseModel):
    enabled: bool = True
    querier: f_vxlan_igmp_snooping_querier | None = None

    @model_validator(mode="after")
    def validate_igmp_snooping_querier(self: Self) -> Self:
        if self.querier and not self.enabled:
            raise ValueError("IGMP snooping querier cannot be set if IGMP snooping is disabled")
        if not self.enabled and self.querier and self.querier.enabled:
            raise ValueError("IGMP snooping must be enabled if querier is enabled")
        return self


class f_vxlan(BaseModel):
    model_config = ConfigDict(extra="forbid")

    description: ConfigText | None = None
    vxlan_host_route: bool = True
    vni: VxlanNetworkIdentifier
    vlan_id: VlanId
    vlan_name: NetName
    cli_append_str: str = ""
    groups: list[str] = Field(default_factory=list)
    devices: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)


class f_vxlan_l2(f_vxlan):
    mode: Literal["l2"]
    igmp_snooping: f_vxlan_igmp_snooping = Field(default_factory=f_vxlan_igmp_snooping)


class f_vxlan_l3(f_vxlan):
    vrf: NetName | None = None
    enabled: Annotated[bool, Field(description="Whether the VLAN interface is enabled.")] = True
    ipv4_gw: ValidatedIPv4InterfaceString | None = None
    ipv4_secondaries: list[ValidatedIPv4InterfaceString] | None = None
    ipv6_gw: ValidatedIPv6InterfaceString | None = None
    dhcp_relays: list[f_dhcp_relay] | None = None
    mtu: Mtu | None = None
    acl_ipv4_in: str | None = None
    acl_ipv4_out: str | None = None
    acl_ipv6_in: str | None = None
    acl_ipv6_out: str | None = None

    @field_validator("ipv4_gw", "ipv6_gw", mode="after")
    @classmethod
    def vrf_required_if_ip_gw_set(
        cls, ip_if: ValidatedIPv4InterfaceString | ValidatedIPv6InterfaceString | None, info: ValidationInfo
    ) -> ValidatedIPv4InterfaceString | ValidatedIPv6InterfaceString | None:
        if not ip_if:
            return ip_if

        if ip_if and not info.data.get("vrf"):
            raise ValueError("VRF is required when specifying IP gateway")
        return ip_if


class f_vxlan_l3_anycast(f_vxlan_l3):
    mode: Literal["l3_anycast"]

    @model_validator(mode="after")
    def validate_mode(self) -> Self:
        if not self.ipv4_gw and not self.ipv6_gw:
            raise ValueError("L3 anycast VXLAN requires an IP gateway")
        return self


class f_vxlan_l3_individual(f_vxlan_l3):
    mode: Literal["l3_individual"]
    device_ipv4: dict[DeviceHostname, ValidatedIPv4InterfaceString] | None = None
    device_ipv6: dict[DeviceHostname, ValidatedIPv6InterfaceString] | None = None

    @model_validator(mode="after")
    def validate_individual_addresses(self) -> Self:
        if not self.vrf:
            raise ValueError("VRF is required for individual VXLAN addresses")
        if not self.device_ipv4 and not self.device_ipv6:
            raise ValueError("Individual VXLAN requires device addresses")

        self._validate_address_family("ipv4", self.device_ipv4, self.ipv4_gw)
        self._validate_address_family("ipv6", self.device_ipv6, self.ipv6_gw)
        return self

    def _validate_address_family(
        self,
        family: Literal["ipv4", "ipv6"],
        addresses: Mapping[str, IPv4Interface | IPv6Interface] | None,
        gateway: IPv4Interface | IPv6Interface | None,
    ) -> None:
        if addresses is None:
            return
        if not addresses:
            raise ValueError(f"{family} device addresses cannot be empty")

        subnet = gateway.network if gateway else next(iter(addresses.values())).network
        seen: set[IPv4Address | IPv6Address] = set()
        for hostname, address in addresses.items():
            if address.network != subnet:
                raise ValueError(f"{hostname}: {family} address must use subnet {subnet}")
            if gateway and address.ip == gateway.ip:
                raise ValueError(f"{hostname}: {family} address must differ from the gateway")
            if family == "ipv4" and any(address.ip == secondary.ip for secondary in self.ipv4_secondaries or []):
                raise ValueError(f"{hostname}: {family} address must differ from secondary gateways")
            if address.ip in seen:
                raise ValueError(f"{hostname}: duplicate {family} address {address.ip}")
            seen.add(address.ip)


def _validate_legacy_l2_fields(value: dict[str, Any]) -> None:
    routed_fields = set(f_vxlan_l3.model_fields) - set(f_vxlan.model_fields)
    routed_fields.add("vxlan_host_route")
    if not any(value.get(field) is not None for field in routed_fields):
        return

    legacy = f_vxlan_l3.model_validate({key: item for key, item in value.items() if key in f_vxlan_l3.model_fields})
    logger = get_logger()
    if not legacy.enabled:
        logger.warning(
            f"VXLAN '{legacy.vlan_name}': VXLAN is in L2 mode, setting enabled to False will have no effect."
        )
    if legacy.acl_ipv4_in or legacy.acl_ipv4_out or legacy.acl_ipv6_in or legacy.acl_ipv6_out:
        logger.warning(f"VXLAN '{legacy.vlan_name}': ACLs are set but VXLAN is in L2 mode, ACLs will have no effect.")
    if legacy.dhcp_relays:
        logger.warning(
            f"VXLAN '{legacy.vlan_name}': DHCP relays are set but VXLAN is in L2 mode, DHCP relays will have no effect."
        )
    if legacy.mtu:
        logger.warning(f"VXLAN '{legacy.vlan_name}': MTU is set but VXLAN is in L2 mode, MTU will have no effect.")


def _validate_legacy_l3_fields(value: dict[str, Any]) -> None:
    if value.get("igmp_snooping") is None:
        return
    try:
        igmp = f_vxlan_igmp_snooping.model_validate(value["igmp_snooping"])
    except ValidationError as exc:
        errors = cast(
            list[InitErrorDetails],
            [{**error, "loc": ("igmp_snooping", *error["loc"])} for error in exc.errors(include_url=False)],
        )
        raise ValidationError.from_exception_data("VXLAN", errors) from exc
    if igmp.enabled and igmp.querier and igmp.querier.enabled:
        get_logger().warning(
            f"VXLAN '{value.get('vlan_name')}': IGMP snooping querier is a L2 feature, will have no effect in L3 mode."
        )


def infer_vxlan_mode(value: Any) -> Any:
    if not isinstance(value, dict):
        return value
    value = value.copy()
    if "mode" in value:
        return value

    model: type[f_vxlan]
    if any(value.get(key) is not None for key in ("device_ipv4", "device_ipv6")):
        value["mode"] = "l3_individual"
        model = f_vxlan_l3_individual
    elif value.get("ipv4_gw") or value.get("ipv6_gw"):
        value["mode"] = "l3_anycast"
        model = f_vxlan_l3_anycast
    else:
        value["mode"] = "l2"
        model = f_vxlan_l2

    if value["mode"] == "l2":
        _validate_legacy_l2_fields(value)
    else:
        _validate_legacy_l3_fields(value)

    ignored = value.keys() - model.model_fields.keys()
    if ignored:
        get_logger().warning(
            f"VXLAN '{value.get('vlan_name')}': ignoring unsupported fields: {', '.join(sorted(ignored))}"
        )
        value = {key: item for key, item in value.items() if key not in ignored}
    return value


def add_vxlan_mode_completion(schema: dict[str, Any]) -> None:
    # Offer every mode even when other fields narrow the matching union branch in an editor.
    schema.setdefault("properties", {})["mode"] = {
        "type": "string",
        "enum": list(schema["discriminator"]["mapping"]),
    }


type VXLAN = Annotated[
    Annotated[
        f_vxlan_l2 | f_vxlan_l3_anycast | f_vxlan_l3_individual,
        Field(discriminator="mode", json_schema_extra=add_vxlan_mode_completion),
    ],
    BeforeValidator(infer_vxlan_mode),
]


class f_vxlans(BaseModel):
    # Settings files are serialized before validation, when VXLANs are still dictionaries.
    vxlans: dict[str, SerializeAsAny[VXLAN]] = Field(default_factory=dict)
    vlan_groups: dict[str, list[VlanId]] = Field(
        default_factory=dict,
        description=(
            "Mapping of VLAN group names to sets of VLAN IDs or VLAN ranges. "
            "Use integers for individual VLANs, such as 10, and strings in "
            "'start-end' format for ranges, such as '20-30'."
        ),
        examples=[
            {
                "ACCESS_TRUNK_VLANS": [10, "20-30"],
                "SERVER_VLANS": [100, 200],
            }
        ],
    )

    @field_validator(
        "vlan_groups",
        mode="before",
        json_schema_input_type=dict[str, list[VlanId | VlanIdRange]],
    )
    @classmethod
    def normalize_vlan_groups(
        cls,
        value: Any,
    ) -> dict[str, list[VlanId]]:
        normalized: dict[str, list[VlanId]] = {}

        for group_name, entries in value.items():
            if isinstance(entries, int | str):
                entries = [entries]

            if not isinstance(entries, list | tuple):
                raise ValueError(f"VLAN group {group_name!r} must contain a list, or tuple")

            vlans: list[VlanId] = []

            for entry in entries:
                if isinstance(entry, str) and "-" in entry:
                    # Validate str range
                    vlan_range_check(entry)
                    start, end = map(int, entry.split("-"))

                    vlans.extend(range(start, end + 1))
                elif isinstance(entry, int):
                    vlans.append(int(entry))
                else:
                    raise ValueError(f"Invalid VLAN entry {entry!r} in group {group_name!r}")

            normalized[group_name] = list(set(vlans))

        return normalized
