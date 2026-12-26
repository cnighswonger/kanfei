Codex review: Changes requested (round 1).

# Review: PR #575 — apply installed udev rules

Date: 2026-12-26
Reviewed: PR body and diff at 948d0a39d30fd6b67c6e4221e103fe93c1c56484; packaging on origin/deb
Round: 1
Label applied: changes-requested

## What Is Correct

The required head matched before review. `debian/postinst:33` guards an absent udevadm; both calls have `|| true`, so their failures do not abort configuration under `set -e`. Reload precedes the change trigger. The trigger intersects subsystem usb with device attribute idVendor=10c4, excluding other vendors and USB interfaces without that attribute. This meets the requested vendor/subsystem scope, although it includes Silicon Labs products beyond the rule's product list.

Repeated configuration reapplies the same ownership/mode grants without accumulating state. Existing rules accept change events. `debian/kanfei.udev:18` correctly removes the claim that dh_installudev supplies reload/trigger snippets: the inspected helper installs the rule only. `origin/deb` uses the standard dh sequence with no installudev override.

## Blockers

1. **Declare this production packaging change load-bearing.** The PR body explicitly says `Load-bearing: no`, contradicting the project criteria and this review's instructions. `debian/postinst:33-37` changes privileged device-event processing and permission application on production hosts. Change the declaration to yes and identify the affected host/device-permission contract. Retain the Reasoning section and obtain Chris's required human sign-off before merge.

## What Needs Attention

The new block tolerates missing/nonfunctional udev; it does not make the entire pre-existing postinst container-safe. Existing unguarded systemctl daemon-reload/enable calls can still fail in a container/chroot. This is outside the introduced change.

## Bloat / Non-Functional

No code bloat found. The blocking load-bearing declaration is the non-functional issue.

## Recommendations

Correct the PR metadata and route for human sign-off. No code correction identified in this round.

## Validation

`bash -n` passed for the pinned postinst. No packaging-specific tests were found. An isolated harness executed the exact added block under `set -e` with absent udevadm and with successful/failing mock commands, including repeat execution; all passed and exact arguments/order were asserted. A real scoped `udevadm trigger --dry-run --verbose` passed with no matching devices on this host. No real events were triggered; attached CP210x hardware behavior was not independently reproduced. Frontend/Python verifiers do not apply to this shell/comment diff.

Reference: [udevadm command semantics](https://www.freedesktop.org/software/systemd/man/latest/udevadm.html). The local dh_installudev implementation was inspected directly.

## Bottom Line

Request changes for the incorrect load-bearing declaration; the reviewed shell change passes the scoped checks above. Artifact: `docs/reviews/pr-575-round-1-codex.md`. The artifact-only commit follows the reviewed implementation SHA.
