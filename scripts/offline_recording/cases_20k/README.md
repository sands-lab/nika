# Case files behind the 20k dataset

These case files recorded the tasks added for the 20,000-token prompts. Each file ran as one `nika benchmark run --agent recorder` into its own result folder, because one run records each case once, and several healthy recordings of the same case need separate runs.

| Files | Result folder | Content |
| --- | --- | --- |
| `isp_healthy_light.yaml`, `isp_healthy_heavy.yaml` | `offline-isp-healthy-light`, `offline-isp-healthy-heavy` | one healthy task on each new ISP network |
| `isp_pdh_pilot.yaml` | `offline-isp-pilot-pdh` | SR Linux pilot: one healthy task and two IS-IS faults |
| `light_1.yaml` … `light_3.yaml`, `light_extra_1.yaml` | `offline-20k-light-1` … `-3`, `offline-20k-light-extra-1` | Kathara networks, run in parallel with `--batch-size 1` |
| `light_2_rest_1.yaml` … `_3.yaml` | `offline-20k-light-2-rest-1` … `-3` | the 19 cases of `light_2.yaml` left after that run stopped on a deployment error |
| `heavy*.yaml` | `offline-20k-heavy*` | Containerlab networks (SONiC, SR Linux), one task at a time; `heavy_rest.yaml` holds the 3 cases left after `heavy.yaml` stopped |

The dataset is exported from the four original result folders, the three `offline-isp-*` folders, and every `offline-20k-*` folder after `--keep-repeats`; see step 3 of [Record more tasks](../README.md#record-more-tasks).

Seven recordings were moved out of their result folder's `trials/` into `excluded/`, with the reason in `excluded/README.txt`: the first SR Linux healthy task, recorded before SR Linux views were split; three `dns_service_down` tasks whose target runs no DNS server, so the injection changed nothing; and three `link_detach` tasks on VPN hub routers, whose interface list is longer than a prompt view keeps. The export skips 13 more by itself: tasks whose scheduled fault was never confirmed during the recording, and tasks whose evidence views hold only a recorder timeout.
