# tempo-slow on a local Dagger engine

- Tree: 9697a2f (9697a2fcf2b1beea001d5ea100aef29d95f13359)
- Started: 2026-10-26 17:03:46 UTC; finished: 2026-10-26 18:01:56 UTC
- Jobs: 40 (peer-model shards 24, Icarus modules 15, collection count 1); parallel: none (all at once)
- Workflow: .github/workflows/tempo-slow.yaml (matrix: 8 shards, 15 modules); this run: 24 shards
- Dagger: v1.0.0-beta.21; image docker.io/library/ubuntu:24.04@sha256:68ee22004a9109b44973313b02ff7b1de250f1de0f5ecb628d73f579aaff33ac
- Versions in the container (aarch64): Python 3.12.3; pytest 8.4.2; cocotb 2.0.1; PyYAML 6.0.3; Icarus Verilog version 12.0 (stable) (); GNU Make 4.3
- Base build: 0.9 s (apt-get update cached, apt-get install cached, venv cached, pip install cached)
- Run id (cache bust of the test steps): 20261026-170346-c5d904a0
- Wall time: jobs 0:58:08; whole script 0:58:10

`run` is the test command inside its container; `wall` is the whole dagger process (connect, source upload, cache lookups, export). With no `--parallel` cap all jobs share the engine's CPUs at once, so `run` includes that contention.

## Jobs

| job | result | tests | expected | run | wall |
|---|---|---|---|---|---|
| collect | PASS | 3321 tests collected | - | 6.4 s | 10.1 s |
| icarus:test_system | PASS | 6: 6 passed | 6 | 26.5 s | 30.2 s |
| icarus:test_firmware | PASS | 11: 11 passed | 11 | 0:01:56 | 0:02:00 |
| icarus:test_fw_usb | PASS | 10: 10 passed | 10 | 0:09:06 | 0:09:10 |
| icarus:test_fw_eth | PASS | 8: 8 passed | 8 | 0:01:36 | 0:01:40 |
| icarus:test_fw_jtag_swd | PASS | 13: 13 passed | 13 | 0:01:05 | 0:01:08 |
| icarus:test_fw_ps2 | PASS | 3: 3 passed | 3 | 0:07:46 | 0:07:50 |
| icarus:test_fw_can | PASS | 9: 9 passed | 9 | 0:03:28 | 0:03:31 |
| icarus:test_fw_onewire | PASS | 10: 10 passed | 10 | 0:42:31 | 0:42:34 |
| icarus:test_fw_spi | PASS | 7: 7 passed | 7 | 0:04:55 | 0:04:59 |
| icarus:test_fw_i2c | PASS | 5: 5 passed | 5 | 0:04:22 | 0:04:26 |
| icarus:test_fw_uart | PASS | 11: 11 passed | 11 | 0:14:33 | 0:14:37 |
| icarus:test_fw_bridge | PASS | 10: 10 passed | 10 | 0:44:12 | 0:44:16 |
| icarus:test_fw_lin | PASS | 7: 7 passed | 7 | 0:48:59 | 0:49:02 |
| icarus:test_fw_ws2812 | PASS | 10: 10 passed | 10 | 0:03:33 | 0:03:37 |
| icarus:test_rp2040_host_rtl | PASS | 8: 8 passed | 8 | 0:25:38 | 0:25:41 |
| peer:0/24 | PASS | 136 passed, 3 xfailed | 139 | 0:43:56 | 0:43:59 |
| peer:1/24 | PASS | 136 passed, 3 xfailed | 139 | 0:45:07 | 0:45:11 |
| peer:2/24 | PASS | 136 passed, 3 xfailed | 139 | 0:43:56 | 0:44:00 |
| peer:3/24 | PASS | 135 passed, 4 xfailed | 139 | 0:38:48 | 0:38:52 |
| peer:4/24 | PASS | 135 passed, 4 xfailed | 139 | 0:37:09 | 0:37:13 |
| peer:5/24 | PASS | 136 passed, 3 xfailed | 139 | 0:36:27 | 0:36:31 |
| peer:6/24 | PASS | 135 passed, 4 xfailed | 139 | 0:42:41 | 0:42:45 |
| peer:7/24 | PASS | 135 passed, 4 xfailed | 139 | 0:45:23 | 0:45:27 |
| peer:8/24 | PASS | 135 passed, 4 xfailed | 139 | 0:51:30 | 0:51:34 |
| peer:9/24 | PASS | 135 passed, 3 xfailed | 138 | 0:41:33 | 0:41:37 |
| peer:10/24 | PASS | 135 passed, 3 xfailed | 138 | 0:40:13 | 0:40:17 |
| peer:11/24 | PASS | 135 passed, 3 xfailed | 138 | 0:39:08 | 0:39:12 |
| peer:12/24 | PASS | 135 passed, 3 xfailed | 138 | 0:36:56 | 0:36:59 |
| peer:13/24 | PASS | 134 passed, 4 xfailed | 138 | 0:39:27 | 0:39:31 |
| peer:14/24 | PASS | 134 passed, 4 xfailed | 138 | 0:44:16 | 0:44:20 |
| peer:15/24 | PASS | 134 passed, 4 xfailed | 138 | 0:39:52 | 0:39:55 |
| peer:16/24 | PASS | 133 passed, 5 xfailed | 138 | 0:40:57 | 0:41:01 |
| peer:17/24 | PASS | 132 passed, 6 xfailed | 138 | 0:40:47 | 0:40:51 |
| peer:18/24 | PASS | 132 passed, 6 xfailed | 138 | 0:43:47 | 0:43:50 |
| peer:19/24 | PASS | 133 passed, 5 xfailed | 138 | 0:40:38 | 0:40:41 |
| peer:20/24 | PASS | 131 passed, 6 xfailed, 1 skipped | 138 | 0:40:21 | 0:40:24 |
| peer:21/24 | PASS | 132 passed, 5 xfailed, 1 skipped | 138 | 0:46:54 | 0:46:58 |
| peer:22/24 | PASS | 132 passed, 5 xfailed, 1 skipped | 138 | 0:51:07 | 0:51:11 |
| peer:23/24 | PASS | 133 passed, 4 xfailed, 1 skipped | 138 | 0:58:05 | 0:58:08 |

## Peer-model shards

| passed | failed | error | xfailed | xpassed | skipped | sum |
|---|---|---|---|---|---|---|
| 3219 | 0 | 0 | 98 | 0 | 4 | 3321 |

All 24 shards ran: 3321 = 3321 collected (`pytest --collect-only --runslow`).

## Icarus modules

15 of 15 modules pass; 128 testcases in the JUnit files (0 skipped).

## Result: PASS
