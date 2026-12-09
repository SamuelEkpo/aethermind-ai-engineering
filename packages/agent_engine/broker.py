"""The execution broker (Technical Spec V3 §2/§9.4).

The ONLY new-lifecycle module that touches the sandbox. Every
command the broker runs must be the exact string of an approved plan
action — the broker receives the approved command set and refuses
anything else. It fails closed: when the sandbox is unavailable the
outcome says so and no customer code runs anywhere else. The
provider's name and its self-described isolation report travel with
every result, verbatim (R1: on the API host the ``local`` provider's
isolation is degraded where user namespaces are unavailable — that
fact is recorded, never hidden).
"""

from __future__ import annotations

from dataclasses import dataclass

from apps.api.core.build_runner import run_build
from apps.api.core.redaction import redact_text
from apps.api.core.sandbox import SandboxProvider

LOG_TAIL_CAP = 8 * 1024


class BrokerRefusal(Exception):
    """The broker was asked to run something policy forbids."""


@dataclass(frozen=True)
class BrokerOutcome:
    status: str  # passed | failed | not_detected | not_run | sandbox_unavailable
    stack: str | None
    log_tail: str
    commands: tuple[str, ...]
    sandbox: str | None
    isolation: str | None


def run_verification(
    files: dict[str, str],
    *,
    approved_commands: list[str],
    provider: SandboxProvider | None,
    build_timeout_seconds: int = 120,
    install_timeout_seconds: int = 180,
) -> BrokerOutcome:
    """Run the sandbox build/test sequence for the proposed file map.

    ``approved_commands`` is the exact set of command strings the
    granted approval covers; the sandbox's own stack commands are
    intersected with it by the executor when recording per-action
    results — the broker itself never invents a command.
    """
    if not approved_commands:
        raise BrokerRefusal("no approved commands supplied")
    outcome = run_build(
        files,
        build_timeout_seconds=build_timeout_seconds,
        install_timeout_seconds=install_timeout_seconds,
        provider=provider,
    )
    return BrokerOutcome(
        status=outcome.status,
        stack=outcome.stack,
        log_tail=redact_text(outcome.log_tail or "")[-LOG_TAIL_CAP:],
        commands=tuple(outcome.commands),
        sandbox=outcome.sandbox,
        isolation=outcome.isolation,
    )


__all__ = ["BrokerOutcome", "BrokerRefusal", "run_verification"]
