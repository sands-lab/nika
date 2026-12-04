import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from s1 import targets_resource
from trajectory import Call, read_calls


class S1Test(unittest.TestCase):
    def test_exact_node(self):
        node = {"kind": "node", "node": "r1"}
        self.assertTrue(targets_resource(Call(1, "srl_exec_cli", {"device_name": "r1"}), node))
        self.assertFalse(targets_resource(Call(1, "exec_shell", {"host_name": "r10", "command": "echo r1"}), node))
        self.assertFalse(targets_resource(Call(1, "ToolSearch", {"query": "r1"}), node))

    def test_p4_switch_selector(self):
        leaf = {"kind": "node", "node": "leaf_1"}
        for args in ("read --switch leaf_1", "read-table --switch=leaf_1 --table ipv4_lpm"):
            self.assertTrue(targets_resource(Call(1, "p4rt_exec", {"args": args}), leaf))
        self.assertFalse(targets_resource(Call(1, "p4rt_exec", {"args": "read --switch leaf_10"}), leaf))

    def test_interface_scope(self):
        eth0 = {"kind": "interface", "node": "r1", "name": "eth0"}
        for command in ("ip -br link", "ip addr show dev eth0", "ethtool eth0"):
            self.assertTrue(targets_resource(Call(1, "exec_shell", {"host_name": "r1", "command": command}), eth0))
        for command in ("ip route", "ip addr show dev eth01"):
            self.assertFalse(targets_resource(Call(1, "exec_shell", {"host_name": "r1", "command": command}), eth0))
        self.assertFalse(targets_resource(Call(1, "packet_capture_start", {"device": "r2", "interface": "eth0"}), eth0))

    def test_either_link_endpoint(self):
        link = {"kind": "link", "name": "r1:eth0--r2:eth3"}
        for node in ("r1", "r2"):
            self.assertTrue(targets_resource(Call(1, "run_pingmesh_snapshot", {"targets": [node]}), link))
        self.assertFalse(targets_resource(Call(1, "run_pingmesh_snapshot", {}), link))

    def test_k8s_kind_name_namespace(self):
        service = {"kind": "k8s", "k8s_kind": "Service", "name": "kube-dns", "namespace": "kube-system"}
        for command in ("kubectl -n kube-system get svc/kube-dns -o yaml", "kubectl get services kube-dns --namespace=kube-system"):
            self.assertTrue(targets_resource(Call(1, "exec_shell", {"command": command}), service))
        for command in ("kubectl get svc kube-dns", "kubectl get deployment kube-dns -n kube-system", "echo kube-dns"):
            self.assertFalse(targets_resource(Call(1, "exec_shell", {"command": command}), service))

    def test_tool_records_exclude_final_text_and_submission(self):
        rows = [
            {"phase": "diagnosis", "event": "assistant", "claude_event": {"message": {"content": [
                {"type": "tool_use", "id": "a", "name": "exec_shell", "input": {"host_name": "r1"}},
                {"type": "text", "text": "My conclusion"},
            ]}}},
            {"phase": "diagnosis", "event": "user", "claude_event": {"message": {"content": [
                {"type": "tool_result", "tool_use_id": "a", "content": "result"},
            ]}}},
            {"phase": "diagnosis", "event": "tool_start", "tool_call_id": "b", "tool": {"name": "exec_shell"}, "input": "{}"},
            {"phase": "diagnosis", "event": "tool_end", "tool_call_id": "b", "tool": {"name": "exec_shell"}, "output": "other"},
            {"phase": "submission", "event": "tool_start", "tool_call_id": "c", "tool": {"name": "submit"}},
        ]
        rows[0]["claude_event"]["type"] = "assistant"
        rows[1]["claude_event"]["type"] = "user"
        with TemporaryDirectory() as folder:
            trace = Path(folder) / "messages.jsonl"
            trace.write_text("\n".join(map(json.dumps, rows)))
            self.assertEqual(
                [(call.row, call.outputs) for call in read_calls(trace)],
                [(1, [(2, "result")]), (3, [(4, "other")])],
            )


if __name__ == "__main__":
    unittest.main()
