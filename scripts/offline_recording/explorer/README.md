# Dataset explorer

A local web dashboard for browsing the offline-recording dataset. For each incident you can see the network topology, what every device looked like at the alert (and how that changed since before the fault), the recorded metrics, logs and flows on one shared time axis, and the prompt samples built from the recording. The answer stays hidden until you ask for it.

![Explorer overview](docs/screenshots/overview.png)

## Run with Docker

From the repository root, point the container at the dataset folder (the one that contains `index.csv` and `incidents/`):

```bash
docker build -t nika-dataset-explorer scripts/offline_recording/explorer
docker run --rm -p 8050:8050 -v "$PWD/dataset:/data:ro" nika-dataset-explorer
```

Open <http://localhost:8050>. The [dataset README](../README.md#explore-it-in-your-browser) shows how to build the image straight from GitHub without cloning.

## Run without Docker

You need `uv` and Node.js 20 or later. From `scripts/offline_recording/explorer`:

```bash
(cd frontend && npm ci && npm run build)
EXPLORER_DATA=<dataset> uv run uvicorn --app-dir backend explorer_backend.app:app --port 8050
```

`EXPLORER_DATA` is the dataset folder. For frontend development, keep the backend running and start `npm run dev` in `frontend/`; Vite serves on port 5173 and forwards `/api` to port 8050.

## What you can do

- **Pick an incident** in the left sidebar. The list shows only the network and the task ID, so you can study the evidence blind. **Reveal answer** in the header shows whether there is a fault, its type, the faulty component and the injection time.
- **Inspect a device**: click it in the topology graph to read its state files (routes, interfaces, BGP and so on), search them, and turn on **Diff vs before fault** to see what changed. Click a link to see the traffic counters at each end. **Diagram** shows the pre-rendered topology picture.
- **Follow the timeline**: drag on the time bar under the header to zoom every chart and table to a window, and double-click it to reset. Charts mark the alert time, and the fault injection time once revealed.
- **Browse telemetry** in the bottom tabs: a metric browser, syslog, NetFlow, probes (pingmesh, HTTP/DNS, iperf, traceroute), INT and controller dumps. A tab appears only when the incident has that data.
- **Read the prompts**: the **Prompts (30k)** tab lists the prompt samples of the incident with their token counts. Select one to read and search its text. Every `prompts_<budget>/` folder in an incident gets its own tab.

![Prompt samples](docs/screenshots/prompts.png)

## Layout

| Path | Contents |
| --- | --- |
| `backend/explorer_backend/dataset.py` | Reads `index.csv` and each incident folder, and caches the files. Large files (Prometheus CSVs, INT JSONL) are read on first request and aggregated on the server. |
| `backend/explorer_backend/app.py` | FastAPI app. [API.md](API.md) documents the endpoints. |
| `frontend/` | Vite, React and TypeScript app that uses Cytoscape.js and ECharts. |
| `tests/` | Backend tests on a synthetic dataset: `uv run --group dev pytest`. |

## Known limitations

- The INT collector keeps only the last few seconds of hop reports under load ([#391](https://github.com/sands-lab/nika/issues/391)), so in p4_dc_gateway incidents the reports can fall after `recording_end`, outside the time window. The INT tab warns when this happens.
- INT `switch_id` values are shown as numbers, because the dataset does not map them to device names.
- Interface counters come from node_exporter (`node_network_*`) or SONiC (`sonic_interface_*`, where `ethN` maps to `Ethernet{4(N-1)}`). Devices with neither, such as the campus_lan web servers, have no counters ([#392](https://github.com/sands-lab/nika/issues/392)).
- The pingmesh heatmap filters to the time window but does not take part in the synced crosshair.
