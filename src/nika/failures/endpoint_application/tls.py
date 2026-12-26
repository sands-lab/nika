"""Web server presents an expired TLS certificate."""

from __future__ import annotations

import calendar
import re
import shlex
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

from cryptography import x509
from cryptography.hazmat.primitives import serialization
from pydantic import BaseModel, Field, model_validator

from nika.failures.base import (
    CustomProbes,
    FailureDomain,
    HostFailure,
    build_verify_result,
)
from nika.failures.endpoint_application.tls_pki import reissue_certificate
from nika.failures.support.oracle import (
    Check,
    OraclePlaybook,
    contains,
    process_running,
    shell,
)
from nika.failures.support.recovery import FileSnapshot, checked_exec
from nika.net_env.net_env_pool import default_tls_ca_pem
from nika.utils.logger import system_logger

_WEB_SERVER_NODE = re.compile(r"web_server_(\d+)")


def _default_web_server_dns_name(host: str) -> str:
    """Default DNS zone name for indexed web servers (``web_server_2`` -> ``web2.local``)."""
    match = _WEB_SERVER_NODE.fullmatch(host)
    if match is None:
        raise ValueError(f"{host!r} is not a valid indexed web server name")
    return f"web{match.group(1)}.local"


# 2 KiB object that every campus web server's application serves through nginx
# on ports 80 and 443 (web.conf ``location /``), so probes stay cheap on every
# device profile, including 1 Mbit/s RouterOS links.
PROBE_PATH = "/small"

# curl exit code for a peer certificate that fails verification.
_CURLE_PEER_FAILED_VERIFICATION = 60
# OpenSSL X509_V_ERR_CERT_HAS_EXPIRED, as reported by curl's ssl_verify_result.
_X509_V_ERR_CERT_HAS_EXPIRED = 10
_HTTP_OK = "200"
_RELOAD_WAIT_SEC = 10.0
_POLL_SEC = 0.5
# Each load-state read may itself run this long, so a wait ends within
# _RELOAD_WAIT_SEC + _PROBE_TIMEOUT_SEC.
_PROBE_TIMEOUT_SEC = 10.0
# /proc reports process start times in clock ticks (10 ms).
_CLOCK_SLACK_SEC = 0.05

# Age of the newest nginx process and of the two files, from /proc and stat.
# nginx forks new workers on every reload, so a process younger than both files
# shows that nginx read them. Nothing is sent to nginx.
_LOAD_STATE_SCRIPT = """
import os, sys, time
hz = os.sysconf("SC_CLK_TCK")
uptime = float(open("/proc/uptime").read().split()[0])
ages = []
for pid in filter(str.isdigit, os.listdir("/proc")):
    try:
        if open(f"/proc/{pid}/comm").read().strip() == "nginx":
            fields = open(f"/proc/{pid}/stat").read().rsplit(")", 1)[1].split()
            ages.append(uptime - int(fields[19]) / hz)
    except (OSError, IndexError, ValueError):
        pass
now = time.time()
print("nginx_age=" + (f"{min(ages):.3f}" if ages else ""))
for label, path in zip(("cert_age", "key_age"), sys.argv[1:]):
    try:
        print(f"{label}={now - os.stat(path).st_mtime:.3f}")
    except OSError:
        print(label + "=")
"""

_EXPIRE_LINE = re.compile(r"expire date:\s*(.+?)\s*$", re.IGNORECASE | re.MULTILINE)
_EXPIRE_FORMATS = ("%b %d %H:%M:%S %Y %Z", "%a, %d %b %Y %H:%M:%S %Z")


def parse_expire_date(output: str) -> int | None:
    """Epoch seconds of the first ``expire date:`` line in ``curl -v`` output."""
    match = _EXPIRE_LINE.search(output or "")
    if not match:
        return None
    text = " ".join(match.group(1).split())
    for fmt in _EXPIRE_FORMATS:
        try:
            return calendar.timegm(time.strptime(text, fmt))
        except ValueError:
            continue
    return None


def _int_after(label: str, output: str) -> int | None:
    match = re.search(rf"(?:^|\s){label}=(\d+)", output or "")
    return int(match.group(1)) if match else None


def _float_after(label: str, output: str) -> float | None:
    match = re.search(rf"(?:^|\s){label}=(-?\d+(?:\.\d+)?)", output or "")
    return float(match.group(1)) if match else None


def load_state_cmd(cert_path: str, key_path: str) -> str:
    """Process and file ages plus nginx's certificate directives; no request to nginx."""
    return (
        f"python3 -c {shlex.quote(_LOAD_STATE_SCRIPT)} "
        f"{shlex.quote(cert_path)} {shlex.quote(key_path)}; "
        "nginx -T 2>/dev/null | grep -E '^[[:space:]]*ssl_certificate(_key)?[[:space:]]'"
    )


def parse_load_state(output: str, cert_path: str, key_path: str) -> dict[str, Any]:
    """Whether nginx is configured with both files and started a process after them."""
    nginx_age = _float_after("nginx_age", output)
    cert_age = _float_after("cert_age", output)
    key_age = _float_after("key_age", output)

    def configured(directive: str, path: str) -> bool:
        values = re.findall(
            rf"^\s*{directive}\s+([^;\s]+)\s*;", output or "", re.MULTILINE
        )
        return path in values

    reloaded = (
        nginx_age is not None
        and cert_age is not None
        and key_age is not None
        and nginx_age <= min(cert_age, key_age) + _CLOCK_SLACK_SEC
    )
    return {
        "config_uses_cert": configured("ssl_certificate", cert_path),
        "config_uses_key": configured("ssl_certificate_key", key_path),
        "nginx_running": nginx_age is not None,
        "reloaded_after_write": reloaded,
    }


def parse_https_probe(output: str) -> dict[str, Any]:
    """Exit code, verify result, and HTTP status of :func:`https_probe_cmd`."""
    rc = _int_after("rc", output)
    verify = _int_after("verify", output)
    code = _int_after("code", output)
    lowered = (output or "").lower()
    return {
        "rc": rc,
        "ssl_verify_result": verify,
        "http_code": code,
        "validates": rc == 0 and verify == 0 and code == 200,
        "expired": rc == _CURLE_PEER_FAILED_VERIFICATION
        and (
            verify == _X509_V_ERR_CERT_HAS_EXPIRED
            or "certificate has expired" in lowered
        ),
    }


def https_probe_cmd(url: str) -> str:
    """HTTPS request that validates the peer against the system trust store."""
    return (
        f"curl -sS -m 10 -o /dev/null "
        f"-w 'verify=%{{ssl_verify_result}} code=%{{http_code}}\\n' {shlex.quote(url)} "
        "2>&1; echo rc=$?"
    )


def served_expiry_cmd(url: str) -> str:
    """Served certificate's validity end and the local clock, without validation."""
    return (
        f"curl -vsk -m 10 -o /dev/null {shlex.quote(url)} 2>&1 "
        "| grep -iE 'subject:|issuer:|expire date:'; echo now=$(date -u +%s)"
    )


def http_code_cmd(url: str) -> str:
    return f"curl -s -m 10 -o /dev/null -w '%{{http_code}}' {shlex.quote(url)} 2>/dev/null; true"


def served_expired(output: str) -> bool:
    """Whether :func:`served_expiry_cmd` shows a validity end before the local clock."""
    not_after = parse_expire_date(output)
    now = _int_after("now", output)
    return not_after is not None and now is not None and not_after < now


def _wait_until(probe: Callable[[], bool], timeout_sec: float) -> bool:
    """Poll ``probe`` until it holds or ``timeout_sec`` passes; probe at least once."""
    deadline = time.monotonic() + timeout_sec
    while True:
        if probe():
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(_POLL_SEC)


class TlsCertificateExpiredParams(BaseModel):
    """Parameters for an expired certificate on an HTTPS web server.

    URLs left unset point at ``PROBE_PATH`` on the web server's campus DNS name.
    """

    host_name: str = Field(description="HTTPS web server whose certificate expires.")
    client_host: str = Field(description="Client that trusts the campus CA.")
    control_host: str | None = Field(
        default=None,
        description="Another web server with a certificate from the same CA.",
    )
    https_url: str | None = Field(
        default=None, description="HTTPS URL served by host_name."
    )
    http_url: str | None = Field(
        default=None, description="Plain HTTP URL served by host_name."
    )
    control_https_url: str | None = Field(
        default=None, description="HTTPS URL served by control_host."
    )
    backend_url: str = Field(
        default="http://127.0.0.1:8000/small",
        description="Application behind the TLS front end, probed on host_name.",
    )
    cert_path: str = Field(
        default="/etc/ssl/certs/campus-repository.crt",
        description="Certificate file the web server presents.",
    )
    key_path: str = Field(
        default="/etc/ssl/private/campus-repository.key",
        description="Private key file for cert_path; the fault leaves it unchanged.",
    )

    def probe_urls(self) -> tuple[str, str, str]:
        if (
            self.https_url is None
            or self.http_url is None
            or self.control_https_url is None
        ):
            raise ValueError("TLS probe URLs have not been resolved.")
        return self.https_url, self.http_url, self.control_https_url

    @model_validator(mode="after")
    def _derive_urls(self) -> TlsCertificateExpiredParams:
        if self.https_url is None or self.http_url is None:
            name = _default_web_server_dns_name(self.host_name)
            self.https_url = self.https_url or f"https://{name}{PROBE_PATH}"
            self.http_url = self.http_url or f"http://{name}{PROBE_PATH}"
        if self.control_https_url is None:
            if self.control_host is None:
                raise ValueError("control_host or control_https_url is required")
            control = _default_web_server_dns_name(self.control_host)
            self.control_https_url = f"https://{control}{PROBE_PATH}"
        for field in ("https_url", "control_https_url"):
            # urlsplit rejects malformed IPv6 literals; .port rejects bad ports.
            parts = urlsplit(getattr(self, field))
            _ = parts.port
            if parts.scheme != "https" or not parts.hostname:
                raise ValueError(f"{field} must be an https URL with a host")
        return self


class TlsCertificateExpired(HostFailure):
    failure_domain = FailureDomain.ENDPOINT_APPLICATION
    symptom_probe = "custom"
    symptom_class = "isolation"

    @staticmethod
    def custom_probes() -> CustomProbes:
        from nika.failures.endpoint_application import tls_probes as probes

        return CustomProbes(baseline=probes.tls_baseline, symptom=probes.tls_expired)

    root_cause_name = "tls_certificate_expired"
    description = "Web server presents an expired TLS certificate."
    symptom_desc = "HTTPS clients reject a web server's certificate."
    TAGS = ["web", "http"]
    # Only scenarios whose clients trust a CA that signs their web servers.
    required_scenario_capabilities = frozenset({"tls_web_server"})
    Params = TlsCertificateExpiredParams
    BENCHMARK_TARGETS = "canonical"

    @classmethod
    def benchmark_inject_params(cls, ctx):
        # The campus CA signs the named web servers; a distinct one serves as control.
        host, control = ctx.rng.sample(list(ctx.servers["web"]), 2)
        return {"host_name": host, "client_host": ctx.host0, "control_host": control}

    def __init__(self, scenario_name: str | None = None, **kwargs):
        super().__init__(scenario_name, **kwargs)
        self._cert_snapshot: FileSnapshot | None = None
        self._injected_cert: str | None = None

    def _expired_cert(self, source: x509.Certificate, now: datetime) -> str:
        cert_pem, key_pem = default_tls_ca_pem(getattr(self, "net_env", None))
        ca = x509.load_pem_x509_certificate(cert_pem)
        ca_key = serialization.load_pem_private_key(key_pem, password=None)
        end = now - timedelta(days=1)
        cert = reissue_certificate(
            source, ca, ca_key, not_before=end - timedelta(days=30), not_after=end
        )
        return cert.public_bytes(serialization.Encoding.PEM).decode()

    def _nginx_running(self, host: str) -> bool:
        out = self.runtime.exec(
            host, "pgrep -x nginx >/dev/null 2>&1 && echo OK || echo NO", timeout=10
        )
        return out.strip().endswith("OK")

    def _http_code(self, host: str, url: str) -> str:
        return self.runtime.exec(host, http_code_cmd(url), timeout=20).strip()

    def _load_state(self, params: TlsCertificateExpiredParams) -> dict[str, Any]:
        """Whether nginx on host_name loaded the files now at cert_path and key_path."""
        out = self.runtime.exec(
            params.host_name,
            load_state_cmd(params.cert_path, params.key_path),
            timeout=_PROBE_TIMEOUT_SEC,
        )
        state = parse_load_state(out, params.cert_path, params.key_path)
        state["loaded"] = all(state.values())
        return state

    def _https(self, client: str, url: str) -> dict[str, Any]:
        return parse_https_probe(
            self.runtime.exec(client, https_probe_cmd(url), timeout=20)
        )

    def symptom_sample(self, params: TlsCertificateExpiredParams) -> dict[str, Any]:
        """HTTPS, plain HTTP, and the control server from the client; the backend on the server.

        Test path only: these requests appear in the web servers' access logs.
        """
        https_url, http_url, control_url = params.probe_urls()
        http_code = self._http_code(params.client_host, http_url)
        backend_code = self._http_code(params.host_name, params.backend_url)
        return {
            "https": self._https(params.client_host, https_url),
            "http_code": http_code,
            "http_ok": http_code == _HTTP_OK,
            "backend_code": backend_code,
            "backend_ok": backend_code == _HTTP_OK,
            "control": self._https(params.client_host, control_url),
        }

    def _reload(self, host: str) -> None:
        checked_exec(self.runtime, host, "nginx -t 2>&1 && nginx -s reload")

    def _wait_loaded(self, params: TlsCertificateExpiredParams) -> bool:
        return _wait_until(lambda: self._load_state(params)["loaded"], _RELOAD_WAIT_SEC)

    def _restore_original(self, host: str) -> list[str]:
        """Write back the certificate snapshot; return the failures."""
        if self._cert_snapshot is None:
            return ["Original certificate snapshot is missing."]
        try:
            self._cert_snapshot.restore(self.runtime, host)
        except Exception as exc:  # noqa: BLE001 - reported to the caller
            return [f"{self._cert_snapshot.path}: {exc}"]
        return []

    def _roll_back(self, host: str) -> None:
        """Put the original certificate back after a failed injection; never raises."""
        errors = self._restore_original(host)
        if not errors:
            try:
                self._reload(host)
            except Exception as exc:  # noqa: BLE001 - keep the injection error
                errors.append(f"reload: {exc}")
        if errors:
            system_logger.error(
                "tls_certificate_expired rollback on %s incomplete: %s",
                host,
                "; ".join(errors),
            )

    def inject_fault(self, params: TlsCertificateExpiredParams):
        host = params.host_name
        if not self._nginx_running(host):
            raise RuntimeError(f"nginx is not running on {host}")
        # Restore state stays in this instance; no copies are left on the node.
        # A repeated injection keeps the original instead of the expired certificate.
        now = datetime.fromtimestamp(
            int(self.runtime.exec(host, "date -u +%s", timeout=10).strip()), tz=UTC
        )
        cert_snapshot = self._cert_snapshot
        if cert_snapshot is None:
            cert_snapshot = FileSnapshot.capture(self.runtime, host, params.cert_path)
        if cert_snapshot.content is None:
            raise RuntimeError(f"Certificate {params.cert_path} is missing on {host}")
        source = x509.load_pem_x509_certificate(cert_snapshot.content.encode())
        if source.not_valid_after_utc <= now:
            raise RuntimeError(
                f"{params.cert_path} on {host} already holds an expired certificate"
            )
        cert = self._expired_cert(source, now)
        self._cert_snapshot = cert_snapshot
        try:
            # Checked, read-back write; the key stays as it is.
            FileSnapshot(params.cert_path, cert).restore(self.runtime, host)
            self._reload(host)
            if not self._wait_loaded(params):
                raise RuntimeError(
                    f"nginx on {host} did not load the expired certificate "
                    f"within {_RELOAD_WAIT_SEC + _PROBE_TIMEOUT_SEC:g}s"
                )
        except Exception:
            self._roll_back(host)
            self._injected_cert = None
            raise
        self._injected_cert = cert
        system_logger.info(
            "Injected tls_certificate_expired on %s (%s)", host, params.cert_path
        )

    def verify_fault(self, params: TlsCertificateExpiredParams) -> dict:
        """The expired certificate is installed and nginx on the server loaded it.

        Reads files and process state only, so rechecks during a trial leave
        nothing in the server's logs.
        """
        host = params.host_name
        cert_installed = self._injected_cert is not None and FileSnapshot(
            params.cert_path, self._injected_cert
        ).matches(self.runtime, host)
        state = self._load_state(params)
        verified = bool(cert_installed and state["loaded"])
        return build_verify_result(
            self,
            verified,
            {
                "host": host,
                "cert_installed": cert_installed,
                **state,
            },
        )

    def recover_fault(self, params: TlsCertificateExpiredParams) -> dict:
        host = params.host_name
        if self._cert_snapshot is None:
            return build_verify_result(
                self, False, {"error": "Pre-injection certificate is unavailable."}
            )
        errors = self._restore_original(host)
        if errors:
            return build_verify_result(
                self, False, {"host": host, "restore_errors": errors}
            )
        try:
            self._reload(host)
        except Exception as exc:  # noqa: BLE001 - report instead of raising
            return build_verify_result(
                self, False, {"host": host, "reload_error": str(exc)}
            )
        # Read back files and process state only; a scheduled recovery can run
        # while the agent works, so it sends no requests either.
        self._wait_loaded(params)
        cert_restored = self._cert_snapshot.matches(self.runtime, host)
        state = self._load_state(params)
        return build_verify_result(
            self,
            bool(cert_restored and state["loaded"]),
            {
                "host": host,
                "cert_restored": cert_restored,
                **state,
            },
        )

    def oracle_playbook(self, params: TlsCertificateExpiredParams) -> OraclePlaybook:
        client, server = params.client_host, params.host_name
        https_url, http_url, control_url = params.probe_urls()
        return OraclePlaybook(
            finding=(
                f"{server} presents a certificate past its validity end; clients "
                "reject HTTPS while plain HTTP and other servers work."
            ),
            steps=[
                shell(
                    client,
                    https_probe_cmd(https_url),
                    f"Reproduce the user symptom: fetch {https_url} from {client}.",
                    contains(
                        r"certificate has expired|verify=10\b",
                        "certificate validation fails because it expired",
                    ),
                    evidence=True,
                ),
                shell(
                    client,
                    served_expiry_cmd(https_url),
                    "Read the served certificate's validity end and the client clock.",
                    Check(
                        "the served certificate ended before the client clock",
                        served_expired,
                    ),
                    evidence=True,
                ),
                shell(
                    client,
                    http_code_cmd(http_url),
                    "Plain HTTP to the same server still answers.",
                    contains(r"^200$", "HTTP returns 200"),
                    evidence=True,
                ),
                shell(
                    client,
                    https_probe_cmd(control_url),
                    "Another server with a certificate from the same CA validates.",
                    contains(r"verify=0 code=200", "the CA is still trusted"),
                    evidence=True,
                ),
                process_running(server, "nginx", f"The web server on {server} runs."),
            ],
        )
