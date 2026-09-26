# Competition checklist

Source: https://blog.janestreet.com/protocol-emulator-asic-competition/ (read 2026-09-15).

| Item | Status |
|---|---|
| Sign-up form (updates, final submission link): https://docs.google.com/forms/d/e/1FAIpQLSeF7fq756MegxZRQxotBwUJYZx-cL9MrGjxV0z4uD_J0sADxQ/viewform | done (Dave, by 2026-09-18) — not a commitment, just for updates |
| Template: `ttihp-verilog-template` branch `cmos5l`, `tiles: "6x4"` | done (`info.yaml`) |
| Open source, build in public | repo is Apache-2.0; public GitHub push **TODO (Dave)** |
| Deadline: 2027-01-18 | – |
| Watch for 8x4 tile announcement (+30% area) | – |
| Questions: asic-competition@janestreet.com | – |
| Judged: novelty of functionality, design and verification methodology | see PRD §3, VERIFICATION.md |
| Tape-out target: March 2027 CMOS5L shuttle | – |

## What to submit (expected: a repo link via the final form)
* GDS built by the TT GitHub action (gds/precheck/gl_test green)
* `docs/info.md` datasheet, README with the architecture write-up
* Firmware + toolchain + tests demonstrating UART/SPI/I2C (+ stretch)
* Verification report: co-sim, formal, coverage, GL sim
