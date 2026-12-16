import asyncio
import json
import uuid
from typing import Literal

from nika.runtime.base import LabRuntime
from nika.service.lab.od_flows import (
    CLIENT_GRACE_SEC as CLIENT_GRACE_SEC,
)
from nika.service.lab.od_flows import (
    EXEC_MARGIN_SEC as EXEC_MARGIN_SEC,
)
from nika.service.lab.od_flows import (
    KILL_OWN_GROUP as KILL_OWN_GROUP,
)
from nika.service.lab.od_flows import (
    OD_START_PORT as OD_START_PORT,
)
from nika.service.lab.od_flows import (
    OD_WORKDIR as OD_WORKDIR,
)
from nika.service.lab.od_flows import (
    OUTPUT_MARKER as OUTPUT_MARKER,
)
from nika.service.lab.od_flows import (
    ODFlow as ODFlow,
)
from nika.service.lab.od_flows import (
    client_cmd as client_cmd,
)
from nika.service.lab.od_flows import (
    flow_group as flow_group,
)
from nika.service.lab.od_flows import (
    plan_od_flows as plan_od_flows,
)
from nika.service.lab.od_flows import (
    resolve_dst_ips as resolve_dst_ips,
)
from nika.service.lab.od_flows import (
    server_collect_cmd as server_collect_cmd,
)
from nika.service.lab.od_flows import (
    server_start_cmd as server_start_cmd,
)
from nika.service.lab.od_flows import (
    split_marked as split_marked,
)
from nika.service.lab.od_flows import (
    start_od_flows_background as start_od_flows_background,
)
from nika.service.lab.od_flows import (
    start_servers as start_servers,
)
from nika.utils.parallel import bounded_parallel_map


def to_json(x):
    if isinstance(x, list):
        x = "".join(x).strip()
    if isinstance(x, str):
        x = x.strip()
        # Tolerate diagnostics printed around the report (e.g. iperf3 warnings).
        start = x.find("{")
        if start >= 0:
            try:
                return json.JSONDecoder().raw_decode(x, start)[0]
            except json.JSONDecodeError:
                pass
        return {"raw": x}
    return x


class ODFLowGenerator:
    """Generate iperf3 OD-matrix traffic via backend-neutral ``LabRuntime``."""

    def __init__(self, runtime: LabRuntime):
        self.runtime = runtime

    def _extract_iperf3_summary(
        self, server_result: dict, client_result: dict, unit: str
    ) -> dict:
        for side, result in (("client", client_result), ("server", server_result)):
            if isinstance(result, dict) and result.get("error"):
                return {"error": f"iperf3 {side} error: {result['error']}"}
        try:
            start = server_result["start"]
            server_end = server_result["end"]

            local_host = start["connected"][0]["local_host"]
            server_port = start["connected"][0]["local_port"]
            remote_host = start["connected"][0]["remote_host"]
            remote_port = start["connected"][0]["remote_port"]

            protocol = start["test_start"]["protocol"]
            timestamp = start["timestamp"]["time"]
            duration = start["test_start"]["duration"]
            target_bps = start["test_start"]["target_bitrate"]

            if "sum_received" in server_end:
                summary = server_end["sum_received"]
            else:
                summary = server_end["sum"]

            avg_bps = summary["bits_per_second"]
            if "sum_sent" in client_result["end"]:
                client_summary = client_result["end"]["sum_sent"]
            else:
                client_summary = client_result["end"]["sum"]
            client_avg_bps = client_summary["bits_per_second"]

            if unit == "K":
                target_bits_per_sec = target_bps / 1000
                avg_recv_bits_per_sec = avg_bps / 1000
                avg_sent_bits_per_sec = client_avg_bps / 1000

            elif unit == "M":
                target_bits_per_sec = target_bps / 1_000_000
                avg_recv_bits_per_sec = avg_bps / 1_000_000
                avg_sent_bits_per_sec = client_avg_bps / 1_000_000
            else:
                raise ValueError(f"Unsupported bitrate unit: {unit!r}")

            jitter_ms = summary.get("jitter_ms", None)
            lost_percent = summary.get("lost_percent", None)
            packets = summary.get("packets", None)

            server_cpu_usage = server_end["cpu_utilization_percent"]["host_total"]
            client_cpu_usage = client_result["end"]["cpu_utilization_percent"][
                "host_total"
            ]

            return {
                "client_ip": remote_host,
                "client_port": remote_port,
                "server_ip": local_host,
                "server_port": server_port,
                "protocol": protocol,
                "timestamp": timestamp,
                "duration": duration,
                f"target_{unit}bits_per_sec": round(target_bits_per_sec, 2),
                f"avg_sent_{unit}bits_per_sec": round(avg_sent_bits_per_sec, 2),
                f"avg_recv_{unit}bits_per_sec": round(avg_recv_bits_per_sec, 2),
                # Only UDP reports carry jitter, loss, and packet counts.
                "jitter_ms": None if jitter_ms is None else round(jitter_ms, 6),
                "lost_percent": (
                    None if lost_percent is None else round(lost_percent, 2)
                ),
                "packets": None if packets is None else int(packets),
                "server_cpu_usage_percent": round(server_cpu_usage, 2),
                "client_cpu_usage_percent": round(client_cpu_usage, 2),
            }
        except Exception as e:  # noqa: BLE001 - return error payload for malformed iperf3 output
            return {
                "error": f"Failed to extract iperf3 summary: {e}.\n"
                f"server_result: {server_result}\n\n"
                f"client_result: {client_result}\n"
            }

    async def astart_generate_traffic(
        self,
        od_dicts: dict[str, dict[str, int]],
        interval: int = 5,
        unit: Literal["K", "M"] = "K",
        udp: bool = True,
        server_args: str = "",
        client_args: str = "",
        host_ips: dict[str, str] | None = None,
    ) -> list[dict]:
        return await asyncio.to_thread(
            self._generate_traffic,
            od_dicts,
            interval=interval,
            unit=unit,
            udp=udp,
            server_args=server_args,
            client_args=client_args,
            host_ips=host_ips,
        )

    def _generate_traffic(
        self,
        od_dicts: dict[str, dict[str, int]],
        *,
        interval: int,
        unit: Literal["K", "M"],
        udp: bool,
        server_args: str,
        client_args: str,
        host_ips: dict[str, str] | None,
    ) -> list[dict]:
        """Run every flow for ``interval`` seconds and summarize each one.

        Each host gets one exec per phase (start servers, run clients, collect
        server reports), so exec concurrency scales with hosts, not flows.
        """
        flows = plan_od_flows(od_dicts)
        if not flows:
            return []
        dst_ips = resolve_dst_ips(flows, host_ips, self.runtime.get_data_plane_host_ip)
        # Per-run report names: a late process from another run never touches
        # this run's files.
        run = uuid.uuid4().hex[:8]
        by_dst = start_servers(self.runtime.exec, flows, server_args, interval, run=run)
        by_src: dict[str, list[tuple[int, ODFlow]]] = {}
        for index, flow in enumerate(flows):
            by_src.setdefault(flow.src, []).append((index, flow))

        def run_clients(src: str) -> dict[str, str]:
            d = OD_WORKDIR
            parts = [f"mkdir -p {d};"]
            for index, flow in by_src[src]:
                client = client_cmd(
                    flow,
                    dst_ips[flow.dst],
                    unit=unit,
                    interval=interval,
                    udp=udp,
                    client_args=client_args,
                )
                # stderr stays out of the report (iperf3 warns about -l 1472).
                parts.append(f"{client} >{d}/{run}_c_{index}.json 2>/dev/null &")
            parts.append("wait;")
            for index, _ in by_src[src]:
                report = f"{d}/{run}_c_{index}.json"
                parts.append(
                    f"echo {OUTPUT_MARKER} {index}; cat {report}; echo; rm -f {report};"
                )
            output = self.runtime.exec(
                src, " ".join(parts), timeout=interval + EXEC_MARGIN_SEC
            )
            return split_marked(output)

        def collect_servers(dst: str) -> dict[str, str]:
            cmd = server_collect_cmd([flow.port for flow in by_dst[dst]], run)
            return split_marked(self.runtime.exec(dst, cmd, timeout=EXEC_MARGIN_SEC))

        # Every client exec must run at once: each blocks for the interval.
        client_reports: dict[str, str] = {}
        for reports in bounded_parallel_map(
            run_clients, list(by_src), max_workers=len(by_src)
        ):
            client_reports.update(reports)
        server_reports = dict(
            zip(
                by_dst,
                bounded_parallel_map(collect_servers, list(by_dst)),
                strict=True,
            )
        )
        return [
            self._extract_iperf3_summary(
                server_result=to_json(server_reports[flow.dst].get(str(flow.port), "")),
                client_result=to_json(client_reports.get(str(index), "")),
                unit=unit,
            )
            for index, flow in enumerate(flows)
        ]

    def start_traffic_background(
        self,
        od_dicts: dict[str, dict[str, int]],
        interval: int = 5,
        unit: Literal["K", "M"] = "K",
        udp: bool = True,
        server_args: str = "",
        client_args: str = "",
        host_ips: dict[str, str] | None = None,
    ) -> list[str]:
        return self.runtime.start_background_od_traffic(
            od_dicts,
            interval=interval,
            unit=unit,
            udp=udp,
            server_args=server_args,
            client_args=client_args,
            host_ips=host_ips,
        )
