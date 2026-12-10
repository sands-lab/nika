# Dataset explorer

A local web dashboard for the [network incident dataset](../README.md). For each task it shows the network topology, the device state at the end of the recording and how it changed since before the fault, the monitoring data and network tests on one shared time axis, and the task's prompts. The answer stays hidden until you reveal it, so you can study the evidence blind.

![Dataset explorer: task list, topology graph, timeline with the alert, and per-second traffic rates](docs/screenshots/overview.png)

## Run with Docker

From the repository root, build the image and point the container at the dataset folder, the one that contains `index.csv` and `incidents/`:

```bash
docker build -t nika-dataset-explorer scripts/offline_recording/explorer
docker run --rm -p 8050:8050 -v "$PWD/dataset:/data:ro" nika-dataset-explorer
```

Then open <http://localhost:8050>. To build the image without cloning the repository, see [Explore it in your browser](../README.md#explore-it-in-your-browser).

## Run without Docker

You need `uv` and Node.js 20 or later. From `scripts/offline_recording/explorer`, build the web page once, then start the server with `EXPLORER_DATA` set to the dataset folder:

```bash
(cd frontend && npm ci && npm run build)
EXPLORER_DATA=<dataset> uv run uvicorn --app-dir backend explorer_backend.app:app --port 8050
```

## What you can do

- **Pick a task** in the left sidebar. The list shows only the network and the task ID. **Reveal answer** in the header shows whether there is a fault, its type, the faulty component and the fault time.
- **Inspect a device**: click it in the topology graph to read and search its state files (routes, interfaces, BGP and so on), and turn on **Diff vs before fault** to see what changed. Click a link to see the traffic counters at each end. **Diagram** shows the task's `topology.png`.
- **Follow the timeline**: drag on the time bar under the header to zoom every chart and table to a window, and double-click it to reset. Charts mark the alert time, and the fault time once revealed.
- **Browse monitoring data and network tests** in the bottom tabs: counters, syslog, flow records (NetFlow), network tests (ping mesh, web and DNS checks, throughput tests, traceroutes), per-packet measurements (INT) and controller state. A tab appears only when the task has that data.
- **Read the prompts**: each prompt budget has its own tab, such as **Prompts (30k)**, that lists the task's prompts with their token counts. Select one to read and search its text.

![Prompts tab: the task's 10 prompts with token counts, and the text of the selected one](docs/screenshots/prompts.png)

---

## For developers

This part describes the code and known gaps in the data shown.

| Path | Contents |
| --- | --- |
| `backend/explorer_backend/dataset.py` | Reads `index.csv` and each task folder, and caches the files. Large files (Prometheus CSVs, INT JSONL) are read on first request and aggregated on the server. Every `prompts_<budget>/` folder of a task gets its own prompts tab. |
| `backend/explorer_backend/app.py` | FastAPI app. [API.md](API.md) documents the endpoints. |
| `frontend/` | Vite, React and TypeScript app that uses Cytoscape.js and ECharts. For development, keep the backend running and start `npm run dev` here; Vite serves on port 5173 and forwards `/api` to port 8050. |
| `tests/` | Backend tests on a synthetic dataset: `uv run --group dev pytest`. |

Known limitations:

- The INT collector keeps only the last few seconds of hop reports under load ([#391](https://github.com/sands-lab/nika/issues/391)), so in `p4_dc_gateway` tasks the reports can fall after the end of the recording, outside the time window. The INT tab warns when this happens.
- INT `switch_id` values are shown as numbers, because the dataset does not map them to device names.
- Interface counters come from node_exporter (`node_network_*`) or SONiC (`sonic_interface_*`, where `ethN` maps to `Ethernet{4(N-1)}`). Devices with neither, such as the `campus_lan` web servers, have no counters ([#392](https://github.com/sands-lab/nika/issues/392)).
- The ping mesh heatmap filters to the time window but does not take part in the synced crosshair.
