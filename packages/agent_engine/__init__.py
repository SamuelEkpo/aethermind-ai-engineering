"""AetherMind agent engine — the Phase 1 agent foundation.

Implemented per ``TECHNICAL_SPEC_V3_PHASE1_2026-12-09.md``: the tool
registry (``tools``), the plan-only planner (``planner``), the
approval engine (``approvals``), the executor and execution broker
(``executor`` / ``broker``), verification (``verification``), the
untrusted-content context builder (``context``) and the audit-event
writer (``audit``). The pure diff machinery stays in
``apps/api/core/agent.py`` and is re-exported by the planner; this
package never imports FastAPI or ``apps/api/routes``.
"""

__all__: list[str] = []
