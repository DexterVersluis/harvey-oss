"""Dry run: Harvey goes through one cycle and nothing leaves the machine.

``harvey run --dry-run`` sets ``HARVEY_DRY_RUN=1`` for its own process. Then:

- the Sender sees a sending hold, the same way the kill switch works, so no
  Outbox item is handed to a provider;
- every mail provider's ``send_email`` refuses (a second, independent guard);
- Instantly write calls (create, add leads, activate) are skipped;
- the heartbeat stops after its first cycle instead of sleeping.

Nothing here is persisted: the kill switch in the database is not touched,
so a later normal ``harvey run`` behaves as before.
"""

import os

ENV = "HARVEY_DRY_RUN"
REASON = "Dry run: nothing is sent (harvey run --dry-run)"


class DryRunBlocked(RuntimeError):
    """A send was attempted during a dry run."""


def active() -> bool:
    return os.environ.get(ENV, "").strip().lower() in ("1", "true", "yes", "on")


def enable() -> None:
    os.environ[ENV] = "1"
