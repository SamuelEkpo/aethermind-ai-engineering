"""Engineering Lab experiments (Rev 2.0 Capability 9, T13).

One table: ``lab_experiments`` — the unified experiment record for
the Lab workspace. Each row carries the experiment kind (test |
debug | api — the modules whose engines exist), its declared inputs
as JSON (the full recipe, so a run can be re-run from its record),
its lifecycle status, and its recorded outputs as JSON. Debug
experiments link to the Debugging Lab task that carries the
investigation via ``task_id`` (a value reference, the audit_events
rule); re-runs carry their lineage in ``rerun_of_id``.

Frozen static DDL in the style of 0002/0005/0006/0010/0011/0012.
Downgrade reverses exactly this addition. Production runs
PERSISTENCE_DDL_MODE=ensure, where this table is created by the
shared-metadata ``create_all`` path (registered on persistence's
metadata in ``apps/api/core/task_store.py``); this migration serves
the migration regime.

Revision ID: 0014
Revises: 0013
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0014"
down_revision: str | None = "0013"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_UP = [
    "CREATE TABLE lab_experiments (\n\tid VARCHAR(36) NOT NULL, \n\tproject_id VARCHAR(36) NOT NULL, \n\towner_user_id VARCHAR(36) NOT NULL, \n\trepository_id VARCHAR(36), \n\tkind VARCHAR(16) NOT NULL, \n\ttitle VARCHAR(200) NOT NULL, \n\tinputs_json TEXT NOT NULL, \n\tstatus VARCHAR(16) NOT NULL, \n\toutputs_json TEXT, \n\ttask_id VARCHAR(36), \n\trerun_of_id VARCHAR(36), \n\tcreated_at VARCHAR(40) NOT NULL, \n\tfinished_at VARCHAR(40), \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(project_id) REFERENCES projects (id) ON DELETE CASCADE, \n\tFOREIGN KEY(owner_user_id) REFERENCES users (id)\n)",
    "CREATE INDEX ix_lab_experiments_project_id ON lab_experiments (project_id)",
]

_DOWN = [
    "DROP TABLE lab_experiments",
]


def upgrade() -> None:
    for statement in _UP:
        op.execute(statement)


def downgrade() -> None:
    for statement in _DOWN:
        op.execute(statement)
