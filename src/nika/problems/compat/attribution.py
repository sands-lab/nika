"""Root-cause attribution used by published releases."""

from nika.problems.addressing_neighbor_naming.mac import MacAddressConflict
from nika.problems.forwarding_encapsulation_policy.flow_rules import FlowRuleLoop
from nika.problems.forwarding_encapsulation_policy.switch_internal_corruption import (
    DeviceForwardingPacketCorruption,
)
from nika.problems.rca import node_resource
from nika.problems.rca.inventory import interface_on
from nika.problems.routing_control_plane.bgp import (
    BGPAsnMisconfig,
    BGPMd5PasswordMismatch,
    BGPTtlSecurityMismatch,
)
from nika.problems.security.web import WebDoS


class PublishedBGPAsnMisconfig(BGPAsnMisconfig):
    root_cause_resource_match = "all"

    def root_cause_resources(self, params):
        return [node_resource(params.host_name)]


class PublishedBGPMd5PasswordMismatch(BGPMd5PasswordMismatch):
    root_cause_resource_match = "all"

    def root_cause_resources(self, params):
        return [node_resource(params.host_name)]


class PublishedBGPTtlSecurityMismatch(BGPTtlSecurityMismatch):
    root_cause_resource_match = "all"

    def root_cause_resources(self, params):
        return [node_resource(params.host_name)]


class PublishedDeviceForwardingPacketCorruption(DeviceForwardingPacketCorruption):
    root_cause_resource_match = "all"

    def root_cause_resources(self, params):
        return [node_resource(params.forwarding_device)]


class PublishedFlowRuleLoop(FlowRuleLoop):
    root_cause_resource_match = "all"

    def root_cause_resources(self, params):
        return [node_resource(min(params.host_name, params.host_name_2))]


class PublishedMacAddressConflict(MacAddressConflict):
    root_cause_resource_match = "all"

    def root_cause_resources(self, params):
        return [interface_on(self.net_env, params.host_name, "eth0")]


class PublishedWebDoS(WebDoS):
    def root_cause_resources(self, params):
        return [node_resource(params.host_name)]


PUBLISHED_ATTRIBUTION = {
    "bgp_asn_misconfig": PublishedBGPAsnMisconfig,
    "bgp_md5_password_mismatch": PublishedBGPMd5PasswordMismatch,
    "bgp_ttl_security_mismatch": PublishedBGPTtlSecurityMismatch,
    "device_forwarding_packet_corruption": PublishedDeviceForwardingPacketCorruption,
    "flow_rule_loop": PublishedFlowRuleLoop,
    "mac_address_conflict": PublishedMacAddressConflict,
    "web_dos_attack": PublishedWebDoS,
}
