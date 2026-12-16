"""Shared performance threshold constants for failure verification and probes."""

from __future__ import annotations

# Sender CPU starvation / bottleneck throughput drop ceiling relative to baseline.
SENDER_THROUGHPUT_MAX_RATIO = 0.20

# web0 shares the campus farm uplink with VIP flood traffic, so mild inflation
# is expected. Require success and that control stays clearly healthier than VIP.
CONTROL_VS_VIP_MAX_RATIO = 0.5
