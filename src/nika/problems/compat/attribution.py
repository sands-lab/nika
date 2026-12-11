"""Root-cause attribution used by published releases."""

from nika.problems.forwarding_encapsulation_policy.flow_rules import FlowRuleLoop
from nika.problems.forwarding_encapsulation_policy.switch_internal_corruption import (
    DeviceForwardingPacketCorruption,
)
from nika.problems.rca import node_resource
from nika.problems.security.web import WebDoS


class PublishedDeviceForwardingPacketCorruption(DeviceForwardingPacketCorruption):
    root_cause_resource_match = "all"

    def root_cause_resources(self, params):
        return [node_resource(params.forwarding_device)]


class PublishedFlowRuleLoop(FlowRuleLoop):
    root_cause_resource_match = "all"

    def root_cause_resources(self, params):
        return [node_resource(min(params.host_name, params.host_name_2))]


class PublishedWebDoS(WebDoS):
    def root_cause_resources(self, params):
        return [node_resource(params.host_name)]


PUBLISHED_ATTRIBUTION = {
    "device_forwarding_packet_corruption": PublishedDeviceForwardingPacketCorruption,
    "flow_rule_loop": PublishedFlowRuleLoop,
    "web_dos_attack": PublishedWebDoS,
}
