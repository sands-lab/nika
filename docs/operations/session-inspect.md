# Browse sessions with `nika inspect`

To review an agent's diagnosis, open the session dashboard and select a session. You can follow tool calls on a timeline, inspect the submitted answer and compare scores across runs.

## Run

```shell
uv run nika inspect
```

Open <http://127.0.0.1:7580/>. The dashboard uses [`nika.result_dir`](configuration.md#nika-settings) unless you pass `--result-dir`. A benchmark run in an interactive terminal starts the viewer automatically and shows a link. If the dashboard does not load, see [Missing dashboard](#missing-dashboard).

![NIKA Inspect timeline of a cli.claude session on dc_clos link_down, with a selected tool call open in the event inspector](../../assets/images/nika-inspect-timeline.png)

## Review sessions

### Share a view

The address bar tracks the results root, open session, tab, source filter, selected event, and in-session search, for example `/?session=<id>&source=agent&event=agent-61&find=traceroute`. Copy the URL to share the exact event. If several runs use the same session ID, open the session from the list and share its full URL. Browser back and forward move between the list and sessions.

### Navigate a trajectory

The Timeline tab shows the agent and NIKA logs merged in time order. **All**, **Agent**, and **NIKA** in the session header narrow it to one source.

Long values in the inspector end with a `… [N chars total]` marker. **Show more** loads the full event from the log.

On the Timeline tab:

| Key | Action |
|-----|--------|
| `↓` / `↑` (or `j` / `k`) | Select the next or previous event |
| `/` | Focus **Find in trajectory** |
| `Enter` / `Shift+Enter` | Jump to the next or previous match |
| `Esc` | Leave the find box so the arrow keys work again |

Find matches the full agent and NIKA log records, including tool inputs and outputs, case-insensitively. The viewer highlights matching rows and shows the match count.

### Read the time breakdown

The Overview tab opens with a **Time breakdown** block built from the same merged log as the Timeline tab. Two stacked bars show where the wall clock went:

- **Session wall clock**: lab setup (`env_start`), fault inject, the agent run (`agent_start` to `agent_end`), lab teardown (`env_stop`), and the gaps between them.
- **Inside the agent run**: LLM requests, tool execution, sandbox setup, and the remaining agent overhead (CLI startup, MCP attach, parsing, idle).

Tool time takes priority over LLM time where the two overlap, so a Codex turn that runs tools reports the tool part as tool execution. The headline chips add the LLM share, the request count, average / median / max request latency, and output tokens per second of LLM time. Running sessions mark both bars `live` and refresh whenever the timeline poll brings new log rows.

Below the bars, **Tools** lists calls, errors, and total / average / max time per tool, and **Slowest operations** ranks the longest LLM requests, tool calls, and NIKA steps. Click an operation to open it on the Timeline tab.

### Search across sessions

**Search sessions** filters on the session id, scenario, agent, model, fault, case, benchmark fields, and tags. It does not read `ground_truth.json` or score files.

### Choose columns

By default the table shows, among others:

- **Root causes**: `found/expected +wrong`. For example, `1/2 +1` means the agent found 1 of the 2 ground-truth root causes and made 1 wrong guess. A guess counts only when both the resource and the fault type match. The column sorts and filters on the number found.
- **Steps** shows the diagnosis [step](../../GLOSSARY.md#step) count, including completed sub-agent requests when the proxy log is available. If the proxy log is absent, Inspect estimates the count from the transcript. The count can differ from the Timeline's dashed turn markers. An empty proxy log shows `0`. An unreadable proxy log or an unavailable count shows `—`, even when the transcript exists. See [Evaluator metrics and older runs](../agents/agent-reference.md#evaluator-metrics-and-older-runs) for how evaluator and Inspect counts can differ for older runs.
- **Tool calls**: tool calls during diagnosis.

Right-click the table header, or click **⋯** at the end of the header row, to choose columns, including detection, localization F1, token counts, backend, and tags. Score and count columns accept numeric filters such as `>=0.5`, `<10`, or `=0`. A bare number means `=`.

The browser keeps the column choice in `localStorage`, so it stays local to that browser.

### Tag sessions

Add free-form tags in the session header and filter the list by them in the Tags column.

The server writes tags to `annotations.json` in the session directory. Edits require a loopback `--host` and a session that has stopped running; otherwise the server refuses the write.

---

For another results directory or remote access, choose how to serve the dashboard. See [`nika inspect` options](cli-reference.md#nika-inspect) for the full command.

## Serve the dashboard

Only one dashboard runs on the default port. A second `nika inspect` errors out with the running dashboard's URL. To run another one alongside it, for example over a different results root, pass a port explicitly:

```shell
uv run nika inspect --result-dir results/other --port 7581
```

To reach a read-only dashboard from another machine on a trusted network, bind all interfaces and open the host address.

```shell
uv run nika inspect --result-dir results --host 0.0.0.0
# then open http://<this-host-ip>:7580/
```

`--host` accepts `127.0.0.1`, `localhost`, `::1`, `0.0.0.0`, or `::`. Specific interface IPs are rejected.

With `--host 0.0.0.0` or `--host ::`, the UI is read-only: **Delete** and annotation edits return `403`, and the folder picker cannot leave `--result-dir`. With a loopback `--host`, the server answers only requests addressed to `127.0.0.1`, `localhost`, or `::1`. To delete sessions from another machine, keep the loopback bind and forward the port:

```shell
ssh -L 7580:127.0.0.1:7580 <host>
```

The **Raw** tab lists top-level `.json`, `.jsonl`, `.txt`, `.log` and `.md` files, showing the first 16 MB of each. It skips subdirectories and symlinks that point outside the session.

## Missing dashboard

If the browser shows `Not Found` or `Inspect UI assets missing`, the built dashboard is missing from your installation. With a wheel install, reinstall NIKA. In a source checkout, restore the build from your current commit; this discards any local changes to those files:

```shell
git checkout HEAD -- :/src/nika/inspect/www/dist
```

Then restart `nika inspect` and reload the page.
