# tempo-slow on a local Dagger engine

- Tree: HEAD (fd12bdcdf3184949ad31b1a0e73d42ad6aee5180)
- Started: 2026-12-08 12:14:28 UTC; finished: 2026-12-08 13:13:03 UTC
- Jobs: 44 (peer-model shards 24, Icarus modules 19, collection count 1); parallel: none (all at once)
- Workflow: .github/workflows/tempo-slow.yaml (matrix: 8 shards, 19 modules); this run: 24 shards
- Dagger: v1.0.0-beta.21; image docker.io/library/ubuntu:24.04@sha256:168a88cc61bdd95c8f871e3903d4e0a525e340c2b28a70dadd6d1503ecc7c391
- Versions in the container (aarch64): Python 3.12.3; pytest 8.4.2; cocotb 2.0.1; PyYAML 6.0.3; Icarus Verilog version 12.0 (stable) (); GNU Make 4.3
- Base build: 37.9 s (apt-get update ran, apt-get install ran, venv ran, pip install ran)
- Run id (cache bust of the test steps): 20261208-121428-9cd5d86e
- Wall time: jobs 0:57:53; whole script 0:58:34

`run` is the test command inside its container; `wall` is the whole dagger process (connect, source upload, cache lookups, export). With no `--parallel` cap all jobs share the engine's CPUs at once, so `run` includes that contention.

## Jobs

| job | result | tests | expected | run | wall |
|---|---|---|---|---|---|
| collect | PASS | 3984 tests collected | - | 7.0 s | 12.2 s |
| icarus:test_system | PASS | 6: 6 passed | 6 | 24.3 s | 29.4 s |
| icarus:test_firmware | PASS | 11: 11 passed | 11 | 0:01:58 | 0:02:04 |
| icarus:test_fw_usb | PASS | 11: 11 passed | 11 | 0:10:46 | 0:10:51 |
| icarus:test_fw_eth | PASS | 8: 8 passed | 8 | 0:01:34 | 0:01:40 |
| icarus:test_fw_jtag_swd | PASS | 15: 15 passed | 15 | 0:01:41 | 0:01:46 |
| icarus:test_fw_ps2 | PASS | 3: 3 passed | 3 | 0:06:51 | 0:06:57 |
| icarus:test_fw_can | PASS | 9: 9 passed | 9 | 0:02:59 | 0:03:04 |
| icarus:test_fw_onewire | PASS | 10: 10 passed | 10 | 0:41:50 | 0:41:55 |
| icarus:test_fw_spi | PASS | 7: 7 passed | 7 | 0:04:33 | 0:04:38 |
| icarus:test_fw_i2c | PASS | 5: 5 passed | 5 | 0:03:42 | 0:03:47 |
| icarus:test_fw_uart | PASS | 11: 11 passed | 11 | 0:14:41 | 0:14:46 |
| icarus:test_fw_bridge | PASS | 10: 10 passed | 10 | 0:43:29 | 0:43:34 |
| icarus:test_fw_lin | PASS | 7: 7 passed | 7 | 0:48:06 | 0:48:11 |
| icarus:test_fw_ws2812 | PASS | 10: 10 passed | 10 | 0:03:23 | 0:03:28 |
| icarus:test_fw_sent | PASS | 7: 7 passed | 7 | 0:12:26 | 0:12:31 |
| icarus:test_fw_sent_rx | PASS | 4: 4 passed | 4 | 0:03:35 | 0:03:40 |
| icarus:test_fw_dmx512 | PASS | 6: 6 passed | 6 | 0:14:26 | 0:14:31 |
| icarus:test_rp2040_host_rtl | PASS | 8: 8 passed | 8 | 0:24:30 | 0:24:35 |
| icarus:test_errata_v015 | PASS | 1: 1 passed | 1 | 0:28:29 | 0:28:34 |
| peer:0/24 | PASS | 161 passed, 3 xfailed, 2 skipped | 166 | 0:44:58 | 0:45:03 |
| peer:1/24 | PASS | 161 passed, 3 xfailed, 2 skipped | 166 | 0:45:20 | 0:45:25 |
| peer:2/24 | PASS | 161 passed, 3 xfailed, 2 skipped | 166 | 0:44:48 | 0:44:53 |
| peer:3/24 | PASS | 160 passed, 4 xfailed, 2 skipped | 166 | 0:38:52 | 0:38:57 |
| peer:4/24 | PASS | 160 passed, 4 xfailed, 2 skipped | 166 | 0:39:24 | 0:39:29 |
| peer:5/24 | PASS | 161 passed, 3 xfailed, 2 skipped | 166 | 0:42:32 | 0:42:37 |
| peer:6/24 | PASS | 160 passed, 4 xfailed, 2 skipped | 166 | 0:41:51 | 0:41:56 |
| peer:7/24 | PASS | 160 passed, 4 xfailed, 2 skipped | 166 | 0:42:31 | 0:42:36 |
| peer:8/24 | PASS | 160 passed, 4 xfailed, 2 skipped | 166 | 0:50:27 | 0:50:32 |
| peer:9/24 | PASS | 161 passed, 3 xfailed, 2 skipped | 166 | 0:41:18 | 0:41:23 |
| peer:10/24 | PASS | 161 passed, 3 xfailed, 2 skipped | 166 | 0:40:18 | 0:40:23 |
| peer:11/24 | PASS | 162 passed, 3 xfailed, 1 skipped | 166 | 0:40:40 | 0:40:46 |
| peer:12/24 | PASS | 161 passed, 3 xfailed, 2 skipped | 166 | 0:40:41 | 0:40:46 |
| peer:13/24 | PASS | 160 passed, 4 xfailed, 2 skipped | 166 | 0:39:33 | 0:39:38 |
| peer:14/24 | PASS | 160 passed, 4 xfailed, 2 skipped | 166 | 0:42:28 | 0:42:33 |
| peer:15/24 | PASS | 160 passed, 4 xfailed, 2 skipped | 166 | 0:40:27 | 0:40:32 |
| peer:16/24 | PASS | 159 passed, 5 xfailed, 2 skipped | 166 | 0:42:20 | 0:42:24 |
| peer:17/24 | PASS | 158 passed, 6 xfailed, 2 skipped | 166 | 0:42:49 | 0:42:54 |
| peer:18/24 | PASS | 158 passed, 6 xfailed, 2 skipped | 166 | 0:46:17 | 0:46:22 |
| peer:19/24 | PASS | 159 passed, 5 xfailed, 2 skipped | 166 | 0:42:30 | 0:42:35 |
| peer:20/24 | PASS | 157 passed, 6 xfailed, 3 skipped | 166 | 0:43:03 | 0:43:08 |
| peer:21/24 | PASS | 158 passed, 5 xfailed, 3 skipped | 166 | 0:48:26 | 0:48:31 |
| peer:22/24 | PASS | 158 passed, 5 xfailed, 3 skipped | 166 | 0:50:42 | 0:50:46 |
| peer:23/24 | PASS | 159 passed, 4 xfailed, 3 skipped | 166 | 0:57:48 | 0:57:53 |

## Peer-model shards

| passed | failed | error | xfailed | xpassed | skipped | sum |
|---|---|---|---|---|---|---|
| 3835 | 0 | 0 | 98 | 0 | 51 | 3984 |

All 24 shards ran: 3984 = 3984 collected (`pytest --collect-only --runslow`).

## Icarus modules

19 of 19 modules pass; 149 testcases in the JUnit files (0 skipped).

## Result: PASS
