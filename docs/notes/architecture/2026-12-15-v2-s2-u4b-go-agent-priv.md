# V2-S2-U4b: Zero-CGo Go Privilege Wrapper (`stp-agent-priv`)

Status: implemented
Class: architecture
Date: 2026-12-15
Related: [ADR-0075](../../adr/ADR-0075-v2-go-agent-and-privilege-runtime.md), [ADR-0037](../../adr/ADR-0037-agent-host-privilege-boundary.md), [ADR-0040](../../adr/ADR-0040-deployment-artifact-digest-protocol.md), [ADR-0051](../../adr/ADR-0051-release-unit-and-content-addressing.md), [ADR-0063](../../adr/ADR-0063-vbus-cycle-flash-without-adb.md), [ADR-0066](../../adr/ADR-0066-unified-network-supply-and-usb-net.md)

## Decision

Deliver the V2 standalone static zero-CGo Go privilege-boundary binary `agent-go/cmd/stp-agent-priv/` (backed by `agent-go/internal/priv/`) per [ADR-0075](../../adr/ADR-0075-v2-go-agent-and-privilege-runtime.md) D3, preserving 100% parity with all 22 subcommands, 4 extra capability tokens, exit-code contract (`0`/`1`/`2`/`3`), and security invariants (D1–D10) of `backend/agent/stp_agent_priv.py`:

1. **Minimal Trusted Computing Base**: `cmd/stp-agent-priv` compiles statically with `CGO_ENABLED=0` (~3.5 MiB stripped ELF) and depends **only** on the Go standard library (`crypto/ed25519`, `net/netip`, `os/exec`, `os/user`) plus `golang.org/x/sys/unix` (already present in `agent-go/go.mod`; zero `nats.go`, `nats-server`, `protobuf`, or third-party crypto enters its production dependency graph).
2. **Strict CLI & Self-Verification Contract**: Implements a dedicated `allow_abbrev=False` parser rejecting single-dash long options, option prefix abbreviations, unknown flags, unexpected positional arguments, and retired subcommands/flags (`apply-resources`, `write-digest --kind`), paired with `selftest` bidirectional contract checking and exact 26-line `capabilities` output locked against Python by `parity_test.go`.
3. **Kernel-Enforced Symlink & Privilege Isolation**:
   - Component-wise `O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC` directory walks (`openDirectory`), `O_NOFOLLOW` regular-file and sysfs attribute reads (`readSysfsAttr` without `st_size` checks per `#2160`), bottom-up `fchownat(..., AT_SYMLINK_NOFOLLOW)` recursive ownership repair (`fix-ownership`), and atomic temp-file + `renameat` writes (`atomicWriteAt`).
   - `apply-code` passes duplicated directory file descriptors via `exec.Cmd.ExtraFiles` (`/proc/self/fd/3/`, `/proc/self/fd/4/`) and drops to the non-root `AGENT_USER` via `SysProcAttr.Credential` (including supplementary groups) with identical `FIXED_EXCLUDES` / `protect` filters.
4. **Hardware & USB-Net Narrow Surfaces (D5 / D7 / D8 / D9 / D10)**:
   - `ensure-udev-rule` (`dialout` membership check, idempotent `changed=0/1`), `usb-authorized` (`0e8d` vendor + `/sys/devices` + `O_NOFOLLOW` regular-file write), `read-kernel-log` (clean env, 30s timeout, 8 MiB hard cap with zero partial stdout on truncation/failure), `usb-power` (root-owned schema=1 slots JSON + `--expect-slot` pre-exec guard + trusted `uhubctl`), and `xhci-rebind` (zero args, `O_NOFOLLOW` driver attrs, bounded write budget, post-bind `enable != "0"` verification, 5 structured exit-3 markers).
   - Full `usbnet-*` suite (`status`, `ensure-bridge`, `attach`, `detach`, `revoke`, `teardown`): `/etc/stp-usbnet.conf` default fail-closed (`STP_USBNET_DISABLED`), RFC 8032 Ed25519 curve-point & grant signature verification (cross-verified with Python `stp_agent_priv.py`), `unix.Flock(LOCK_EX)` + `fsync` atomic ledger under `0700` run dir, 3-link sysfs identity checks, two-phase `down → master → isolated on → brport/isolated=="1" → recheck → up` attach with forced-down rollback, 3-branch safe detach, and zero-residue teardown persisting `min_allowed_iat_by_egress` before mutation.
5. **Strict Strangler-Fig Coexistence**: `backend/agent/stp_agent_priv.py` and production host `/usr/local/sbin/stp-agent-priv` remain completely untouched; `stp-agent-priv` remains root-deployed out-of-band (never updated by `stp-agent`'s self-updater).

## Alternatives

- **Keep Python `stp_agent_priv.py` permanently alongside Go `stp-agent`**: Rejected by ADR-0075 D3 because V2 targets removing the host Python runtime dependency for agent core execution while keeping identical `sudoers` ruleset and zero-dependency static deployment.
- **Use Go `flag` or a third-party CLI framework (`cobra`/`pflag`)**: Rejected because stdlib `flag` accepts single-dash long flags and stops at the first non-flag positional token, while third-party CLI packages expand the root-privileged TCB unnecessarily; a ~180-line strict parser guarantees exact `allow_abbrev=False` parity and minimal audit surface.
- **Shell out to `chown -R -h` or `iptables-restore` via `/bin/sh`**: Rejected to preserve ADR-0037's zero-shell invariant and prevent argument/path injection inside a root binary.

## Verification

- **Go Static Analysis & Unit Tests (`agent-go/`)**:
  - `go vet ./...` — 0 warnings.
  - `go test -race -count=5 ./internal/priv` — all unit, boundary, hardware, `usbnet-*`, RFC 8032, and Python cross-parity tests pass with zero data races.
  - `go test -race -count=1 ./...` — all 13 packages in `agent-go` pass.
  - `CGO_ENABLED=0 go build -ldflags="-s -w" ./cmd/stp-agent-priv` — produces a ~3.5 MiB statically linked ELF binary; `go list -deps ./cmd/stp-agent-priv` confirms zero third-party deps beyond `golang.org/x/sys/unix`.
- **Isolated Root Container Smoke Parity (`python:3.11-slim`, `--rm`, read-only repo mount)**:
  - Substituted compiled Go `stp-agent-priv` at `/usr/local/sbin/stp-agent-priv` and executed all 11 stages of `tools/dev/stp_agent_priv_smoke.sh` plus `capabilities` byte-for-byte `diff -u` against `backend/agent/stp_agent_priv.py`, `write-digest`, `dialout` vs non-`dialout` udev rule modes, and `usbnet-status` disabled fail-closed check — `ALL_GO_DOCKER_SMOKE_OK` (including real `rsync` with `ExtraFiles` `/proc/self/fd/3/` `/proc/self/fd/4/` and `SysProcAttr.Credential` drop to `agentuser`).
- **Repository Gates**: `tools/dev/check-internal-ip-leak.py --check`, `tools/dev/gen_proto_v2.py --check`, and `scripts/run_gates.py check:quick` (19/19 gates) verified cleanly.

## Revisit

- **Real-Host Hardware & Kernel Acceptance (ADR-0075 D6)**: Validate `usb-authorized`, `read-kernel-log` (real `journalctl -k`), `usb-power` (real `uhubctl` hub cut), `xhci-rebind` (real `xhci_hcd` controller), and live `usbnet-*` (`ip`/`bridge`/`iptables`/`dnsmasq` kernel L2 isolation) on the non-production staging host before any Ansible rollout replaces `/usr/local/sbin/stp-agent-priv` on production hosts.
- **Ansible Deployment Wiring**: Once ADR-0075 D6 passes, wire optional Go `stp-agent-priv` binary installation in `tools/ansible/` and retire `backend/agent/stp_agent_priv.py` only after fleet-wide cutover and rollback window close.
