import unittest

import nika

nika.__path__.append("nika/src/nika")
from nika.problems.support.oracle import Check, OraclePlaybook, OracleStep
from nika.agents.oracle.plan import FaultPlan

from static_s2 import classify, p4_witness
from trajectory import Call


class StaticS2Test(unittest.TestCase):
    def setUp(self):
        self.resource = {"kind": "node", "node": "dns_server"}
        self.case = {"root_causes": [{"resource": self.resource, "fault_type": "dns_port_blocked"}]}

    def classify(self, calls, feasibility="yes"):
        return classify(calls, "dns_port_blocked", self.resource, self.case, "sample",
                        feasibility, "forwarding_encapsulation_policy", [], {},
                        {"rules_present": {"udp dport 53 drop": True}})

    def call(self, command, output, host="dns_server", row=10):
        return Call(row, "exec_shell", {"host_name": host, "command": command}, [(row + 1, output)])

    def test_recorded_witness_is_output_row(self):
        call = self.call("nft list ruleset", '{"result":"udp dport 53 drop"}')
        self.assertEqual(self.classify([call])[:2], ("yes", [11]))

    def test_requires_target_and_rule_fields(self):
        cases = [
            self.call("nft list ruleset", "udp dport 53 drop", "other"),
            self.call("nft list ruleset", "udp dport 53 accept\nudp dport 54 drop"),
            self.call("iptables -L", "Chain INPUT (policy ACCEPT)"),
            self.call("nft list ruleset", "output of your last command was too long"),
        ]
        for call in cases:
            self.assertEqual(self.classify([call])[:2], ("unresolved", []))

    def test_rule_value_in_arguments_is_not_evidence(self):
        [state, rows, _] = self.classify([self.call("echo 'udp dport 53 drop'", "udp dport 53 drop")])
        self.assertNotEqual(state, "yes")
        self.assertEqual(rows, [])

    def test_omit_results_after_mutation(self):
        calls = [self.call("nft add rule example", "", row=1),
                 self.call("nft list ruleset", "udp dport 53 drop")]
        self.assertEqual(self.classify(calls)[:2], ("unresolved", []))

    def test_only_symptom_probe_is_no(self):
        call = Call(1, "run_pingmesh_snapshot", {}, [(2, "100% packet loss")])
        self.assertEqual(self.classify([call])[:2], ("no", []))
        self.assertEqual(self.classify([call], feasibility="partial")[:2], ("unresolved", []))

    def test_oracle_requires_matching_probe(self):
        command = "pgrep named"
        step = OracleStep("check", "exec_shell", {"host_name": "dns_server", "command": command},
                          Check("witness", lambda text: text == "no process"), evidence=True)
        plan = FaultPlan("dns_service_down", OraclePlaybook("witness", [step]), [])
        for command, verdict in (("pgrep named", "yes"), ("ps -aux", "unresolved")):
            calls = [self.call(command, "no process")]
            actual = classify(calls, "dns_service_down", self.resource, self.case, "sample",
                              "yes", "addressing_neighbor_naming", [plan], {}, {})
            self.assertEqual(actual[0], verdict)

    def test_p4_wrong_switch_is_not_a_witness(self):
        call = Call(1, "p4rt_exec", {"args": "read"})
        resource = {"kind": "node", "node": "leaf_1"}
        raw = '{"switches":{"leaf_2":{"pipeline":{"ok":true},"ipv4_lpm":[{"prefix":"10.0.0.1/32","group_id":1}]}}}'
        expect = {"prefix": "10.0.0.1/32", "expected_group_id": 1}
        self.assertFalse(p4_witness("p4_table_entry_misconfig", resource, call, raw, expect))
        self.assertTrue(p4_witness("p4_table_entry_misconfig", resource, call, raw.replace("leaf_2", "leaf_1"), expect))


if __name__ == "__main__":
    unittest.main()
