"""Root-cause attribution used by published releases."""

from nika.problems.forwarding_encapsulation_policy.switch_internal_corruption import (
    DeviceForwardingPacketCorruption,
)
from nika.problems.rca import node_resource


class PublishedDeviceForwardingPacketCorruption(DeviceForwardingPacketCorruption):
    root_cause_resource_match = "all"

    def root_cause_resources(self, params):
        return [node_resource(params.forwarding_device)]
