FROM kathara/p4:latest@sha256:62d4511908530028e275420b644d05e45ed9b4f5d786b56a63b5fb287dcce6ef

# BMv2 switch image. Telemetry agents (node_exporter and socat for Prometheus)
# export the switch's kernel interface counters next to its pipeline counters;
# they stay idle unless a case enables them.
RUN apt-get update && \
    apt-get install -y --no-install-recommends \
        prometheus-node-exporter=1.5.0-1+b6 socat=1.7.4.4-2 && \
    apt-get clean && rm -rf /var/lib/apt/lists/*
