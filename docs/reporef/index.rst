====================
Repository Reference
====================

.. contents:: Table of Contents

templates
*********

Templates for switch configurations.

In the base of this repository there should be one directory for each network operating system
platform, like "eos", "junos" or "iosxr".

In each of these directories there needs to be a file called "mapping.yml", this file defines
what template files should be used for each device type. For example, in mapping.yml there
might be a definition of templates for an access switch specified like this:

.. code-block:: yaml

    ACCESS:
        entrypoint: access.j2
        dependencies:
            - access*.j2
            - managed-full.j2


This indicates that the starting point for the template of access switches for this platform
is deffined in the Jinja2 template file called "access.j2". Additionally, this template file
will depend on things defined in files "access*.j2" and "managed-full.j2".
The dependencies can use glob patterns, so "access*.j2" will match any file starting with "access"
and ending with ".j2".

The template files themselves are written using the Jinja2 templating language. Variables
that are exposed from CNaaS includes:

- hostname: Short hostname of device

- host: Short hostname of device (implicitly added by nornir-jinja2)

- mgmt_ip: IPv4 management address (ex 192.168.0.10)

- mgmt_ipif: IPv4 management address including prefix length (ex 192.168.0.10/24)

- mgmt_prefixlen: Just the prefix length (ex 24)

- mgmt_vlan_id: VLAN id for management (ex 10)

- mgmt_gw: IPv4 address for the default gateway in the management network

- uplinks: A list of uplink interfaces, each interface is a dictionary with these keys:

  * ifname: Name of the physical interface (ex Ethernet1)

- access_auto: A list of access_auto interfacs. Using same keys as uplinks.

- device_model: Device model string, same as "model" in the device API. Can be
  used if you need model specific configuration lines.

- device_os_version: Device OS version string, same as "os_version" in the
  device API. Can be used if you need OS version specific configuration lines.

- device_id: CNaaS-NMS internal ID number of the device

- stack_members: CNaaS-NMS stack members if they are include. Each stackmember has a hardware id, and member number, priority is optional.

Additional variables available for distribution switches:

- infra_ip: IPv4 infrastructure VRF address (ex 10.199.0.0)

- infra_ipif: IPv4 infrastructure VRF address inc prefix (ex 10.199.0.0/32)

- vrfs: A list of dictionaries with two keys: "name" and "rd" (rd as in Route Distinguisher).
  Populated from settings defined in routing.yml.

- bgp_ipv4_peers: A list of dictionaries with the keys: "peer_hostname", "peer_infra_lo", "peer_ip" and "peer_asn".
  Contains one entry per directly connected dist/core device, used to build an eBGP underlay for the fabric.
  Populated from the links database table.

- bgp_evpn_peers: A list of dictionaries with the keys: "peer_hostname", "peer_infra_lo", "peer_asn".
  Contains one entry per hostname specified in settings->evpn_peers. Used to build
  eBGP peering for EVPN between loopbacks.

- mgmtdomains: A list of dictionaries with the keys: "ipv4_gw", "vlan", "description", "esi_mac".
  Populated from the mgmtdomains database table.

- asn: A private unique Autonomous System number generated from the last two octets
  of the infra_lo IP address on the device.

All settings configured in the settings repository are also exposed to the templates.

.. _settings_repo_ref:

settings
********

Settings are defined at different levels and inherited (possibly overridden) in several steps.
For example, NTP servers might be defined in the "global" settings to impact the entire
managed network, but then overridden for a specific device type that needs custom NTP servers.
The inheritence is defined in these steps:
Global -> Fabric -> Core/Dist/Access -> Group -> Device specific.
One modification to this rule are fields defined in `SETTINGS_KEYS_TO_MERGE`, which instead will merge global settings with group settings.
It will prioritize group settings if the entries in the keys collide. The default settings to merge are `system_access_lists`, `prefix_sets` and `routing_policies`.
The directory structure looks like this:

- global

  * access_lists.yml: Definition of global access lists
  * groups.yml: Definition of custom device groups
  * routing.yml: Definition of global routing settings like fabric underlay and VRFs
  * vxlans.yml: Definition of VXLAN/VLANs
  * base_system.yml: Base system settings

- fabric (core+dist)

  * base_system.yml: Base system settings

- core

  * base_system.yml: Base system settings
  * interfaces_<model>.yml: Model specific default interface settings

- dist

  * base_system.yml: Base system settings
  * interfaces_<model>.yml: Model specific default interface settings

- access:

  * base_system.yml: Base system settings

- groups:

  * <group name>

    + base_system.yml
    + interfaces.yml
    + routing.yml

- devices:

  * <hostname>

    + base_system.yml
    + interfaces.yml
    + routing.yml

access_lists.yml
----------------

| Experimental feature built on top of `aerleon <https://aerleon.readthedocs.io/en/latest/>`_.
| Can contain the following dictionaries with specified keys:


- network_definitions: Dictionary of {<name>, [entries]}:

  | A network entry can be one of: an address, an include or a reference.
  | Address:

  * address: A IPv4 address, IPv6 address, IPv4 network or IPv6 network.
  * comment: A comment that describes the address.

  Include:

  * name: Name of another network object to include in this network definition

  Reference:

  * strip_cidr: Removes CIDR and treats all referenced IPs as host addresses. Useful for example in cases where only gateway-addresses are needed in an access list.

  * path: A jmespath string that will be used to get references from other device settings.
    Use a site like: `<https://play.jmespath.org/>`_ to test your jmespath string.
    The result of the jmespath search must be a list of addresses or networks, otherwise an error will be raised during access list generation.

    Two helper functions exist that can normalize null values to empty lists or objects. Use them with :code:`arr` or :code:`obj`.

    Here are some example jmespath strings:

    All IPv4 and IPv6 addresses from VXLANs in the STUDENT VRF:
    :code:`vxlans.* | [?vrf=='STUDENT'].[ipv4_gw, ipv4_secondaries, ipv6_gw][][]`

    All IPv4 and IPv6 addresses for vlan name: student2:
    :code:`vxlans.student2.[ipv4_gw, ipv4_secondaries, ipv6_gw][]`

    All IPv4 and IPv6 addresses for vlans student1 and student2:
    :code:`vxlans.[student1, student2][].[ipv4_gw, ipv4_secondaries, ipv6_gw][][]`

    All IPv4 and IPv6 addresses for vlans with vlan_id between 500 and 600:
    :code:`vxlans.* | [?vlan_id >= \`500\` && vlan_id <= \`600\`].[ipv4_gw, ipv4_secondaries, ipv6_gw][][]`

    All IPv4 and IPv6 addresses across all vxlans:
    :code:`vxlans.*.[ipv4_gw, ipv4_secondaries, ipv6_gw][][]`

    All ntp servers:
    :code:`ntp_servers[].host`

    Underlay infra loopback network:
    :code:`underlay.[infra_lo_net]`

    Underlay infra link network:
    :code:`underlay.[infra_link_net]`

    Underlay management loopback network:
    :code:`underlay.[mgmt_lo_net]`

    All interface IP addresses in the MGMT VRF:
    :code:`interfaces[?vrf == 'MGMT'].[ipv4_address, ipv6_address][]`

    All BGP IPv4 and IPv6 neighbors in the STUDENT VRF:
    :code:`arr(extroute_bgp.vrfs)[?name=='STUDENT'].[neighbor_v4[].peer_ipv4, neighbor_v6[].peer_ipv6][][]`

    All BGP IPv4 neighbors:
    :code:`arr(extroute_bgp.vrfs)[].neighbor_v4[].peer_ipv4`

    All BGP IPv4 and IPv6 neighbors
    :code:`arr(extroute_bgp.vrfs)[].[neighbor_v4[].peer_ipv4, neighbor_v6[].peer_ipv6][][]`

- service_definitions: Dictionary of {<name>, [entries]}:

  | A service entry can be one of: a port or an include.
  | Port:

  * port: A port or port range defined as start-end, eq 1024-65535.
  * protocol: A protocol name or number.
    Read more here: `<https://aerleon.readthedocs.io/en/latest/reference/generator_patterns/#protocol-support>`_.
  * comment: A comment that describes the service.

  Include:

  * name: Name of another service object to include in this service definition

- mac_definitions: Dictionary of {<name>, [entries]}:

  | Named lists of MAC addresses for templates, for example to render a Junos ethernet-switching filter.
  | Templates receive the addresses as written; access list terms do not use them.

  * address: A MAC address in colon notation with an optional prefix length, ex: 00:00:5e:00:53:01 or 00:00:5e:00:53:00/40
  * comment: A comment that describes the address.

- access_lists: Dictionary of {<name>, access_lists}:

  * skip_empty_network_definitions: If enabled, removes empty network definitions from acl terms and renders the access-list without them. If no network definitions remain, the term will be removed entirely.
  * comment: A comment that describes the access list.
  * inet_families: List of ipv4, ipv6 of which inet families the access list should be generated to, defaults to ipv4 only.
  * header_map: A dictionary of {<platform>, <header>} allowing for customization of the aerleon header.
    Can use two variables that will be substituted :code:`{ACL_NAME}` and :code:`{INET_FAMILY}`.
    By default for Cisco and Arista the IPv4 access list will be generated as an extended access list.
    To generate a standard access list you can set header_map to for example: :code:`{ios: "{ACL_NAME} standard"}`, one drawback is now the access list can only be generated to IPv4.
    Find more information about the header syntax for different platforms here: `<https://aerleon.readthedocs.io/en/latest/reference/generators/>`_.
    Aerleon header option `mixed` should not be used, use inet_families: :code:`[ipv4, ipv6]` instead.
  * terms: List of Aerleon terms. See more below.

- access_list - terms:

  | A term can be a term or an include.
  | Term:

  * name: A term must have a unique name.
    See here for full examples: `<https://aerleon.readthedocs.io/en/latest/reference/yaml_reference/#configuring-terms>`_

  Include:

  * include: Name of the included access list.

.. note::
   NMS will substitute napalm platforms to aerleon platforms so for example ios and eos can be used in access list syntax and will be automatically translated to the correct aerleon platform.

   Devices will generate ACLs found in system_access_lists and ACLs fetched dynamically from interfaces and for dist-switches vxlans.

Access list examples
^^^^^^^^^^^^^^^^^^^^
.. code-block:: yaml

  ---
  network_definitions:
    "ONEONEONEONE":
      - address: "1.1.1.1"
      - address: "2606:4700:4700::1111"
    "ONEZEROZEROONE":
      - address: "1.0.0.1"
      - address: "2606:4700:4700::1001"
    "CLOUDFLARE_ALL":
      - name: ONEONEONEONE
      - name: ONEZEROZEROONE
    "RFC_1918":
      - address: 10.0.0.0/8
      - address: 172.16.0.0/12
      - address: 192.168.0.0/16
    "BGP_PEERS":
      # This will contain all BGP neighbors for a device.
      - path: arr(extroute_bgp.vrfs)[].neighbor_v4[].peer_ipv4
      - path: arr(extroute_bgp.vrfs)[].neighbor_v6[].peer_ipv6
    "STUDENT_GWS":
      # This will only have host ips of the actual gateway.
      - path: vxlans.* | [?vrf=='STUDENT'].[ipv4_gw, ipv4_secondaries, ipv6_gw][][]
        strip_cidr: true
  service_definitions:
    "BGP":
      - port: 179
        protocol: tcp
    "DNS":
      - port: 53
        protocol: "udp"
        comment: "udp dns"
    "HIGH_PORTS":
      - port: 1024-65535
        protocol: tcp
      - port: 1024-65535
        protocol: udp
  mac_definitions:
    "GATEWAYS":
      - address: "00:00:5e:00:53:01"
        comment: "Gateway"
      - address: "00:00:5e:00:53:10/44"
  access_lists:
    "COUNTERS":
      comment: |
        Import this at the start of a access list
        to enable counters on eos or nxos
      terms:
        # This will render only on platforms: eos and nxos
        # and skipped for other platforms
        - name: "counters_per_entry"
          verbatim:
            eos: " counters per-entry"
            nxos: " statistics per-entry"
          platform:
            - "eos"
            - "nxos"
    "INCLUDED-ACL":
      terms:
        - name: "accept_cloudflare"
          destination-address: "CLOUDFLARE_ALL"
          action: "accept"
    "ACL-TEST":
      comment: "Some acl"
      header_map:
        # noverbose for Cisco IOS removes all comments
        # from the generated access list.
        ios: "{ACL_NAME} {INET_FAMILY} noverbose"
      inet_families:
        - "ipv4"
        - "ipv6"
      terms:
        - include: "COUNTERS"
        - include: "INCLUDED-ACL"
        - name: "accept-DNS"
          destination-address: ONEONEONEONE
          destination-port: "DNS"
          protocol: "udp"
          action: "accept"
    "ACL-STANDARD":
      comment: "A standard acl for ios"
      header_map:
        ios: "{ACL_NAME} standard"
      terms:
        # Syntax is different for standard and extended access lists.
        # Combine different platforms by using platform and platform-exclude.
        # For ios it will be generated as a standard access list
        # For other platforms it will be generated as normal to an extended access list
        - name: "accept standard from ONEONEONEONE"
          address: ONEONEONEONE
          action: "accept"
          platform:
            - ios
        - name: "accept extended from ONEONEONEONE"
          source-address: ONEONEONEONE
          action: "accept"
          platform-exclude:
            - ios
    "ACL-ALLOW-ESTABLISHED":
      comment: "Shows how to use the established option"
      terms:
       - name: "allow-all-established"
         protocol: [tcp, udp]
         option: "established"
         action: "accept"
    "JUNIPER-SRX-ACL":
      comment: |
        Shows how to create a Juniper SRX access-list
        Must have a custom header_map for srx otherwise it will not be able to render
      header_map:
        srx: "from-zone all to-zone all {INET_FAMILY}"
      terms:
        - name: "allow-all"
          action: "accept"
    "ALLOW-BGP":
      terms:
       - name: "allow-bgp-traffic-inbound"
         protocol: tcp
         source-address: BGP_PEERS
         destination-port: BGP
         action: "accept"
       - name: "allow-bgp-traffic-outbound"
         protocol: tcp
         destination-address: BGP_PEERS
         destination-port: BGP
         action: "accept"

groups.yml
----------

A device in CNaaS-NMS will be a member of exactly one primary group, and
optionally any number of secandary groups. Primary groups can be used to
configure settings per group. Secondary groups can be used to assign VXLAN
memberships, select devices for synchronization or firmware upgrade etc.

groups.yml contains a dictionary named "groups", that contains a list of groups.
Each group is defined as a dictionary with the following keys:

- name: A unique string representing a name. No spaces.
- device_filter: A dictionary of match conditions on the following fields: hostname, device_type, model, os_version and platform.
  If multiple match criteria are set all must match for a device to be included in the group.
  This field cannot be used together with devices list.
- devices: A list of device hostnames for direct matching.
  This field cannot be used together with device_filter.
- group_priority: Optional unique integer value 0-100. Specifies which group should
  have the highest priority when determining the primary group for a device.
  Higher value means higher priority. Defaults to 0, value of 1 is reserved
  for builtin group DEFAULT.
- templates_branch: Optional string that specifies an alternative git branch
  in the templates repository to use for devices in this primary group. Make
  sure the branch exists in the templates repository and that the templates
  repository is refreshed before setting this value or you will get an error.

There will always exist a group called DEFAULT with group_priority 1 even
if it's not specified in groups.yml.

Migrate to new group format
^^^^^^^^^^^^^^^^^^^^^^^^^^^
To migrate to the new group-format you can run the following command.
Prerequisites: install `yq <https://github.com/mikefarah/yq>`_.

.. code-block:: bash

  # cd to your settings-repo
  # view what changes the command will do
  yq '.groups |= map(
    .group | {
      "name": .name,
      "device_filter":
        {"hostname": .regex},
      "group_priority": .group_priority,
      "templates_branch": .templates_branch
    } | with_entries(select(.value != null))
  )' global/groups.yml

  # modify file inplace
  yq -i '.groups |= map(
    .group | {
      "name": .name,
      "device_filter":
        {"hostname": .regex},
      "group_priority": .group_priority,
      "templates_branch": .templates_branch
    } | with_entries(select(.value != null))
  )' global/groups.yml

Group examples
^^^^^^^^^^^^^^
.. code-block:: yaml

  ---
  groups:
    - name: 'ALL'
      device_filter:
        hostname: '.*'
    - name: 'BORDER_DIST'
      devices:
        - south-dist01
        - south-dist02
        - north-dist01
        - north-dist02
    - name: 'DIST_EVEN'
      device_filter:
        hostname: '[0-9][02468]'
        device_type: 'DIST'
    - name: 'DIST_ODD'
      device_filter:
        hostname: '[0-9][13579]'
        device_type: 'DIST'
    - name: 'ACCESS_EOS_POE'
      device_filter:
        model: '.*DP.*'
        platform: 'eos'
        device_type: 'ACCESS'
    - name: 'E1'
      device_filter:
        hostname: 'eosdist1$'
      group_priority: 100
      templates_branch: "new_dist_features"
    - name: 'E'
      device_filter:
        hostname: 'eosdist.*'
      group_priority: 99


routing.yml
-----------

Can contain the following dictionaries with specified keys:

- underlay:

  * infra_link_net: A /16 of IPv4 addresses that CNaaS-NMS can use to automatically assign
    addresses for infrastructure links from (ex /31 between dist-core).
  * infra_lo_net: A /16 of IPv4 addresses that CNaaS-NMS can use to automatically assign
    addresses for infrastructure loopback interfaces from.
  * mgmt_lo_net: A subnet for management loopbacks for dist/core devices.
  * bgp_asn: Optional BGP autonomous system number, useful for iBGP underlay.

- evpn_peers:

  * hostname: A hostname of a CORE (or DIST) device from the device database.
    The other DIST switches participating in the VXLAN/EVPN fabric will establish
    eBGP connections to these devices. If an empty list is provided all CORE
    devices will be added as evpn_peers instead.

- vrfs:

  * name: The name of the VRF. Should be one word (no spaces).
  * vrf_id: An integer between 1-65535. This ID can be used to generate unique VNI, RD and RT
    values for this VRF.
  * groups: A list of groups this VRF should be provisioned on.
  * import_route_targets: A list of strings containing extra route targets to import
    for route leaking (optional)
  * export_route_targets: A list of strings containing extra route targets to export
    for route leaking (optional)
  * import_policy: A string containing route policy/route map to define import
    behavior, useful in route leaking scenarios (optional)
  * export_policy: A string containing route policy/route map to define export
    behavior, useful in route leaking scenarios (optional)

* extroute_static:

  * vrfs:

    * name: Name of the VRF
    * ipv4:

      * destination: IPv4 prefix
      * nexthop: IPv4 nexthop address
      * interface: Exiting interface (optional)
      * name: Name of the route, one word without double quotes, backslashes or control characters (optional, defaults to "undefined")
      * cli_append_str: Custom configuration to append to this route (optional)

    * ipv6:

      * destination: IPv6 prefix
      * nexthop: IPv6 nexthop address
      * other options are the same as ipv4

* extroute_ospfv3:

  * vrfs:

    * name: Name of the VRF
    * ipv4_redist_routefilter: Name of a route filter (route-map) that filters what should be redistributed into OSPF
    * ipv6_redist_routefilter: Name of a route filter (route-map) that filters what should be redistributed into OSPF
    * cli_append_str: Custom configuration to add for this VRF (optional)

* extroute_bgp:

  * vrfs:

    * name: Name of the VRF
    * local_as: AS number that CNaaS NMS devices will present themselves as
    * cli_append_str: Custom configuration to append to BGP VRF config (optional)
    * neighbor_v4:

      * peer_as: AS number the remote peer
      * peer_ipv4: IPv4 address of peer
      * route_map_in: Route-map to filter incoming routes
      * route_map_out: Route-map to filter outgoing routes
      * ebgp_multihop: Configure eBGP multihop/TTL security, integer 1-255
      * bfd: Set to true to enable Bidirectional Forward Detection (BFD)
      * graceful_restart: Set to true to enable capability graceful restart
      * next_hop_self: Set to true to always advertise this router's address as the BGP next hop
      * maximum_routes: Maximum routes to receive from peer, integer 0-4294967294
      * update_source: Specify local source interface for the BGP session
      * auth_string: String used to calculate MD5 hash for authentication (password)
      * description: Description of remote peer without double quotes, backslashes or control characters (optional, defaults to "undefined")
      * remove_private_as: Optional, if set must be either "all" or "replace".
        Remove all private AS numbers from AS_PATH, or replace private AS numbers with local AS.
      * cli_append_str: Custom configuration to append to this peer (optional)
    * neighbor_v6:

      * peer_ipv6: IPv6 address of peer
      * other options are the same as neighbor_v4

* prefix_sets: Dictionary of {<name>, <entry>}:

  * mode: String, either "ipv4", "ipv6" or "mixed"
  * prefixes: list of

    * prefix: String for ipv4 or ipv6 prefix, ex: 10.0.0.0/8
    * masklength_range: Optional string defining range of prefixes to match, ex: 24-32 or 32-32

.. note::
   By default merges global and group settings, see `settings_keys_to_merge` in :ref:`configuration_api_ref`.

* routing_policies: Dictionary of {<name>, <entry>}:

  * statements: List of:

    * action: Action to perform on match, either "accept" or "reject"
    * conditions: List of:

      * match_type: String, ex "ipv4 prefix-set"
      * match_target: String, referring to prefix-set for example: "default-route"
    * set_attributes: Optional list of:

      * set_type: String identifying the attribute to set, ex "local-preference"
      * set_target: String containing the value, ex "200"

  Set attributes are passed to platform templates; they do not generate configuration on their own.
  Templates must render and validate supported types and values, or pass them to the device for validation.

.. note::
   By default merges global and group settings, see `settings_keys_to_merge` in :ref:`configuration_api_ref`.

- external_routing_policies: List of strings, referring to routing policies defined in external
  sources such as templates repository. BGP neighbor route maps must refer to a policy defined in
  either this list or the routing_policies setting described above.


routing.yml examples
^^^^^^^^^^^^^^^^^^^^

.. code-block:: yaml

   ---
   extroute_bgp:
     vrfs:
       - name: OUTSIDE
         local_as: 64667
         neighbor_v4:
           - peer_ipv4: 10.0.255.1
             peer_as: 64666
             route_map_in: fw-lab-in
             route_map_out: default-only-out
             description: "fw-lab"
             bfd: true
             graceful_restart: true
   extroute_static:
     vrfs:
       - name: MGMT
         ipv4:
           - destination: 172.12.0.0/24
             nexthop: 10.0.254.1
             name: cnaas-mgmt
   prefix_sets:
     "default":
       mode: "ipv4"
       prefixes:
         - prefix: 0.0.0.0/0
           masklength_range: 0
     "24_or_longer":
       mode: "ipv4"
       prefixes:
         - prefix: 0.0.0.0/0
           masklength_range: 24-32
     "v6default":
       mode: "ipv6"
       prefixes:
         - prefix: ::/0
     "all-ipv6":
       mode: "ipv6"
       prefixes:
         - prefix: ::/0
           masklength_range: 0-128
   routing_policies:
     "allow_default":
       statements:
         - action: "accept"
           conditions:
             - match_type: "ipv4 prefix-set"
               match_target: "default"
           set_attributes:
             - set_type: "local-preference"
               set_target: "200"
     "allow_all_v6":
       statements:
         - action: "accept"
           conditions:
             - match_type: "ipv6 prefix-set"
               match_target: "all-ipv6"

vxlans.yml
----------

Contains a dictinary called "vxlans", which in turn has one dictinoary per vxlan, vxlan
name is the dictionary key and dictionaly values are:

- vxlans: Dictionary of {<name>, <entry>}:

  * vni: VXLAN ID, 1-16777215
  * vrf: VRF name. Optional unless ipv4_gw is also specified.
  * vlan_id: VLAN ID, 1-4095
  * vlan_name: VLAN name, single word/no spaces, max 31 characters
  * description: Description of the VLAN interface, without double quotes, backslashes or control characters. Optional.
  * enabled: Set to false to disable the VLAN interface. Default true.
  * ipv4_gw: IPv4 gateway address in CIDR notation, ex: 192.168.0.1/24. Optional.
  * ipv4_secondaries: List of IPv4 addresses in CIDR notation. Optional.
  * ipv6_gw: IPv6 address, ex: fe80::1. Optional.
  * dhcp_relays: DHCP relay address. Optional.
  * mtu: Define custom MTU. Optional.
  * mode: ``l2``, ``l3_anycast``, or ``l3_individual``. Optional: inferred from the address fields when omitted.
  * device_ipv4, device_ipv6: In ``l3_individual`` mode, mappings from distribution-switch hostnames to individual IP addresses with prefix lengths. Keys must match the inventory hostname exactly, including case and any trailing dot. Specify at least one address family.
  * vxlan_host_route: For ``l3_individual``, set to false to disable host route advertisement. Default true.
  * acl_ipv4_in: Access control list to apply for ingress IPv4 traffic to routed interface. Optional.
  * acl_ipv4_out: Access control list to apply for egress IPv4 traffic from routed interface. Optional.
  * acl_ipv6_in: Access control list to apply for ingress IPv6 traffic to routed interface. Optional.
  * acl_ipv6_out: Access control list to apply for egress IPv6 traffic from routed interface. Optional.
  * igmp_snooping: IGMP snooping settings for an L2 VXLAN. Optional.

    * enabled: Set to false to disable IGMP snooping for the VXLAN. Defaults to true.
    * querier: IGMP snooping querier settings for the VXLAN. Optional.

      * enabled: Set to false to disable the IGMP snooping querier for the VXLAN. Defaults to true.
      * query_interval: Set a custom query_interval. Leave empty to use device defaults.
      * version: IGMP version to use 1 to 3. Optional. Leave empty to use device defaults.
  * cli_append_str: Optional. Custom configuration to append to this interface.
  * tags: List of custom strings to tag this VXLAN with. Optional.
  * groups: List of group names where this VXLAN/VLAN should be provisioned. If you select an
    access switch the parent dist switch should be automatically provisioned.
  * devices: List of device names where this VXLAN/VLAN should be provisioned. Optional.

- vlan_groups: Dictionary of {<name>, <list of VLAN IDs or VLAN ranges>}:

Setting VXLAN modes with yq
^^^^^^^^^^^^^^^^^^^^^^^^^^^

Use `mikefarah/yq <https://github.com/mikefarah/yq>`_ v4 to set explicit
modes. A non-null ``device_ipv4`` or ``device_ipv6`` sets ``l3_individual``.
Otherwise, an IPv4 or IPv6 gateway sets ``l3_anycast``; missing, null, or
empty gateways set ``l2``. First preview the result:

.. code-block:: shell

  yq '(.vxlans[].mode) = "l2" |
      (.vxlans[] | select((.ipv4_gw // "") != "" or (.ipv6_gw // "") != "") | .mode) = "l3_anycast" |
      (.vxlans[] | select(.device_ipv4 != null or .device_ipv6 != null) | .mode) = "l3_individual"' global/vxlans.yml

Add ``-i`` after ``yq`` to update the file in place after reviewing the output.
The command overwrites existing modes and does not remove fields incompatible
with the resulting mode or validate address mappings; empty mappings are
invalid. Review and adjust the settings before validating them.

Individual VXLAN addresses
^^^^^^^^^^^^^^^^^^^^^^^^^^

Individual mode supports a shared gateway and individual switch addresses, or
individual addresses without a gateway for a BGP linknet. Configure IPv4 and
IPv6 independently. If a family has a gateway, its individual addresses must
use the same subnet and prefix. Each configured address family must include
every distribution switch receiving the VXLAN. Settings refresh checks managed
distribution switches, including those receiving a VXLAN from downstream access
devices; non-managed switches are not checked.

.. code-block:: yaml

  vxlans:
    bgp_linknet:
      mode: l3_individual
      vni: 10100
      vlan_id: 100
      vlan_name: BGP_LINKNET
      vrf: TENANT
      vxlan_host_route: false
      device_ipv4:
        dist1: 192.0.2.5/24
        dist2: 192.0.2.6/24
      groups: [ALL_DEVICES]

    clients:
      vni: 10200
      vlan_id: 200
      vlan_name: CLIENTS
      vrf: TENANT
      ipv4_gw: 198.51.100.1/24
      ipv6_gw: 2001:db8:200::1/64
      device_ipv4:
        dist1: 198.51.100.2/24
        dist2: 198.51.100.3/24
      device_ipv6:
        dist1: 2001:db8:200::2/64
        dist2: 2001:db8:200::3/64
      groups: [ALL_DEVICES]

The second example infers ``l3_individual`` from its device addresses.
Explicit modes reject fields that do not belong to that mode. Older settings
without a mode can still be inferred; fields not used by the inferred mode are
ignored with a warning.
Addresses are configured explicitly and are not automatically allocated.
Refresh settings after membership or topology changes so the existing settings
cache is rebuilt and address completeness is checked.

The settings API and device template variables contain the configured address
maps. Production templates must render the individual addresses and any shared
gateway appropriately.

.. note::
  Changing the name of a VLAN group will impact all access-interfaces that point to that group-name resulting in loss of configuration.
  It is recommended to carefully plan VLAN group names to avoid unintended configuration changes.

  Only VLANs that are actually defined on a switch will be configured for interfaces that reference VLAN groups.

.. note::
  For L2 vxlans that participate in multicast, IGMP snooping querier should be enabled to efficiently manage multicast traffic in the EVPN.
  See the following vendor documentation for more details:

  * Arista: https://www.arista.com/en/support/toi/eos-4-25-1f/14669-layer-2-multicast-evpn
  * Cisco Nexus: https://www.cisco.com/c/en/us/td/docs/dcn/nx-os/nexus9000/106x/configuration/vxlan/cisco-nexus-9000-series-nx-os-vxlan-configuration-guide-release-106x/optimized-layer-2-overlay-multicast.html#_4cc34282-e9de-4e52-8c41-a9821503db64
  * Juniper: https://www.juniper.net/documentation/us/en/software/junos/evpn/topics/example/evpn-vxlan-igmp-snooping-configuring-qfx-series.html

  For L2 multicast vlans(for example Dante networks) the recommended settings are:

  .. code-block:: yaml

    # vxlan igmp snooping settings
    igmp_snooping:
      enabled: true
      querier:
        enabled: true
        query_interval: 30

    # base-system igmp_snooping settings
    igmp_snooping:
      enabled: true
      robustness-variable: 3

vxlan.yml examples
^^^^^^^^^^^^^^^^^^

.. code-block:: yaml

  ---
  vxlans:
    student1:
      vni: 100500
      vrf: STUDENT
      vlan_id: 500
      vlan_name: STUDENT
      ipv4_gw: 10.200.1.1/24
      groups:
        - ALL_DEVICES
    student2:
      vni: 100501
      vrf: STUDENT
      vlan_id: 501
      vlan_name: STUDENT2
      ipv4_gw: 10.201.1.1/24
      ipv4_secondaries:
        - 172.16.1.1/24
      dhcp_relays: []
      mtu: 9100
      tags: ["multicast"]
      devices:
        - eosaccess
    vlan_groups:
      GROUP1:
        - 500
        - 501
        - 550-560


interfaces.yml
--------------

For dist and core devices interfaces are configured in YAML files. The
interface configuration can either be done per device, or per device model.
If there is a device specific folder under devices/ then the model
interface settings will be ignored. Model specific YAML files
should be named like the device model as listed in the devices API, but in
all lower-case and with all whitespaces replaced with underscore ("_").

Keys for interfaces.yml or interfaces_<model>.yml:

* interfaces: List of dicctionaries with keys:

  * name: Interface name, like "Ethernet1". Can also be an interface range like "Ethernet[1-4]".
  * ifclass: Interface class, one of: downlink, fabric, custom, mirror, port_template_*
  * config: Optional. Raw CLI config used in case "custom" ifclass was selected

* Additional interface options for port_template type:

  * untagged_vlan: Optional. Numeric VLAN ID for untagged frames.
  * tagged_vlan_list: Optional. List of allowed VLAN IDs, can be single values or ranges, ex: [1, 5, "10-15"]
  * tagged_vlan_groups: Optional. List of VLAN group names
  * description: Optional. Description for the interface, this should be a string of 0-64 characters without double quotes, backslashes or control characters.
  * enabled: Optional. Set the administrative state of the interface. Defaults to true if not set.
  * aggregate_id: Optional. Identifier for configuring LACP etc. Integer value.
    Special value -1 means configure MLAG and use ID based on indexnum.
  * tags: Optional list of strings, custom user defined tags to apply.
  * vrf: Optional VRF instance, must be specified if IP adress is specified
  * ipv4_address: Optional IPv4 address for the interface
  * ipv6_address: Optional IPv6 address for the interface
  * mtu: Optional integer specifying MTU size
  * acl_ipv4_in: Access control list to apply for ingress IPv4 traffic to interface. Optional.
  * acl_ipv4_out: Access control list to apply for egress IPv4 traffic from interface. Optional.
  * acl_ipv6_in: Access control list to apply for ingress IPv6 traffic to interface. Optional.
  * acl_ipv6_out: Access control list to apply for egress IPv6 traffic from interface. Optional.
  * bfd: Optional. BFD (Bidirectional Forwarding Detection) configuration for the interface.

    * echo: Optional. Enable or disable BFD echo function. Defaults to False.
    * tx_interval: Optional. Transmit interval for BFD packets, defaults to 300 ms.
    * rx_interval: Optional. Receive interval for BFD packets, defaults to 300 ms.
    * multiplier: Optional. Detection multiplier for BFD sessions, defaults to 3.

  * metric: Optional integer specifying metric for this interface.
  * cli_append_str: Optional. Custom configuration to append to this interface.

* For downlink and fabric type ports these options are available with same function as above:

  * aggregate_id
  * enabled
  * cli_append_str
  * metric
  * mtu
  * tags

*  For mirror type ports these options are available with same function as above:

  * description
  * enabled


The "downlink" ifclass is used on DIST devices to specify that this interface
is used to connect access devices. The "fabric" ifclass is used to specify that
this interface is used to connect DIST or CORE devices with each other to form
the switch (vxlan) fabric. Linknet data will only be configured on interfaces
specified as "fabric". If no linknet data is available in the database then
the fabric interface will be configured for ZTP of DIST/CORE devices by
providing DHCP (relay) access.
"port_template_*" is used to specify a user defined port template. This can then
be used to apply some site-specific configuration via Jinja templates. For
example specify "port_template_hypervisor" and build a corresponding Jinja
template by matching on that ifclass.
"mirror" ifclass can be used on DIST devices that are part of the same management
domain to copy interface settings from one device to the other, this way you
don't have to maintain the list of allowed vlans on both devices for example.
On one device you configure ports normally with port_template or custom ifclass,
and on the other device in the same management domain you can use ifclass mirror
without any other settings (but you can optionally override description and enabled
status).

base_system.yml
---------------

Contains base system settings like:

- ntp_servers: List of

  * host: IP address or hostname of NTP server

- radius_servers: List of

  * host: IP address or hostname of RADIUS server
  * port: Port number. Optional

- snmp_servers: List of

  * host: IP address or hostname of SNMP trap target
  * port: Port number. Optional

- dns_servers: List of

  * host: IP address to DNS server

- syslog_servers: List of

  * host: IP address or hostname to syslog server
  * port: Port number. Optional

- flow_collectors: List of

  * host: IP address or hostname to flow collector
  * port: Port number. Optional

- dhcp_relays: List of

  * host: IP address or hostname to DHCP relay

- users: List of

  * username: Username string
  * ssh_key: SSH public key string. Optional
  * uid: UserID number. Optional
  * password_hash_arista: Hashed password string for Arista devices. Optional
  * password_hash_cisco: Hashed password string for Cisco devices. Optional
  * password_hash_juniper: Hashed password string for Juniper devices. Optional
  * permission_arista: String to specify user access level for Arista, ex "privilege 15 role network-admin". Optional
  * permission_cisco: String to specify user access level for Cisco, ex "privilege 15". Optional
  * permission_juniper: String to specify user access level for Juniper, ex "superuser". Optional
  * groups: A list of device groups that this user should be provisioned on

- internal_vlans:

  * vlan_low: Low end of internal VLAN range
  * vlan_high: High end of internal VLAN range
  * allocation_order: Allocation order, default "ascending"

- banner_login: Optional string containing the login banner to be displayed on the console.
- banner_motd: Optional string containing the message of the day banner to be displayed on the console.
- dot1x_fail_vlan: Numeric ID of authentication fail VLAN
- dot1x_multi_host: Allow multiple clients behind a dot1x authenticated port. Default false
- poe_reboot_maintain: Maintain POE supply during reboot of the switch. Default false
- organization_name: Free format string describing organization name
- domain_name: DNS domain (suffix)
- interface_tag_options: Dictionary of {<name>, {description: <description>, groups: <list of groups>}:

  * name: Name of the tag, as defined in templates
  * description: Description of the tag to be displayed in WebUI etc.
  * groups: Optional list of groups where tag should be limited to

- port_template_options: Dictionary of {<name>, {description: <description>, groups: <list of groups>,
  vlan_option: <vlan_option>}:

  * name: Name of the port_template, as defined in templates but without "port_template_" prefix
  * description: Description of the port template to be displayed in WebUI etc.
  * vlan_option: VLAN option to be used for this port template, default "tagged" but can be "untagged"
  or "none". This describes if untagged_vlan or tagged_vlan_list settings should be used for this
  port template.
  * groups: Optional list of groups where port template should be limited to

- port_mirrors: Dictionary of {<name>, {ingress: <list of interfaces>, egress: <list of interfaces>,
  destination: <interface>}}. Local port mirror sessions, for example to feed a security monitoring sensor.
  Each session needs at least one ingress or egress interface. Templates should render each session and
  leave the destination out of the regular port configuration.

  * name: Name of the mirror session, max 32 characters (letters, digits, - and _) beginning with a letter
  * ingress: List of interfaces whose received traffic is mirrored
  * egress: List of interfaces whose transmitted traffic is mirrored
  * destination: Interface that receives the mirrored traffic, cannot also be an ingress or egress interface

- vxlan_vni_range: Define a range of VNIs to be used for VXLANs, ex "10000-99999". If any VXLANs are
  configured with VNIs outside of this range an error will be raised when refreshing settings.
- arista_models_32bit: Optional list of strings of Arista models that should be upgraded with 32-bit
  firmware instead of the default 64-bit firmware in /firmware/upgrade API endpoint.
  If not specified use list of models provided by NMS. If set to empty list always use 64-bit firmware.
- arista_models_arm: Optional list of strings of Arista models that should be upgraded with ARM
  firmware when using /firmware/upgrade API endpoint. If not specified use list of models provided by NMS.
- upgrade_post_waittime: Optional dictionary of {<string>, <waittime>} to specify a how long to wait
  after upgrade before testing if the upgrade was successful, waittime is specified in seconds.
  String can be a model number, a platform or "default". If matching model is found, that wait time
  will be used, otherwise if matching platform is found that wait time will be used, otherwise
  default wait time will be used.
- system_access_lists: List of system access-lists that should be generated and passed to templates.
- cli_prepend_str: Optional string containing CLI commands that will be prepended in the generated template.
- cli_append_str: Optional string containing CLI commands that will be appended in the generated template.

Example of base_system.yml
^^^^^^^^^^^^^^^^^^^^^^^^^^

.. code-block:: yaml

   ---
   ntp_servers:
     - host: 10.255.0.1
     - host: 10.255.0.2
   snmp_servers:
     - host: 10.255.0.11
   dns_servers:
     - host: 10.255.0.1
     - host: 10.255.0.2
   syslog_servers:
     - host: 10.255.0.21
     - host: 10.255.0.22
   flow_collectors:
     - host: 10.255.0.30
       port: 6343
   dhcp_relays:
     - host: 10.255.1.1
     - host: 10.255.1.2
   internal_vlans:
     vlan_id_low: 3006
     vlan_id_high: 4094
   banner_login: |
     Unauthorized access is prohibited.
   banner_motd: |
     Welcome to the CNaaS-NMS managed network.
     All activity is logged and monitored.
   dot1x_fail_vlan: 13
   system_access_lists:
     - SNMP-ACCESS
   port_mirrors:
     ids:
       ingress:
         - Port-Channel10
       egress:
         - Port-Channel10
       destination: Ethernet48
   cli_append_str: |
     interface Ethernet1
        speed forced 10000full

internal_vlans can optionally be specified if you want to manually define
the range of internal VLANs on L3 switches. You can also specify the option
"allocation_order" under internal_vlans which is a custom string that defaults
to "ascending". If internal_vlans is specified then a collision check will
be performed for any defined vlan_ids in vxlans settings.

etc
***

Configuration files for system daemons

Directory structure:

- dhcpd/

  * dhcpd.conf: Used for ZTP DHCPd
