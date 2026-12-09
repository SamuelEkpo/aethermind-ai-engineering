"""The append-only audit_events evidence store (Technical Spec V3
§3.4), as its own revision so it can be reviewed independently.

Revision ID: 0003
Revises: 0002
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_UP = [
    'CREATE TABLE audit_events (\n\tseq BIGINT NOT NULL, \n\tid VARCHAR(36) NOT NULL, \n\towner_user_id VARCHAR(36), \n\tproject_id VARCHAR(36), \n\tsession_id VARCHAR(36), \n\ttask_id VARCHAR(36), \n\tplan_id VARCHAR(36), \n\tapproval_id VARCHAR(36), \n\ttool_execution_id VARCHAR(36), \n\tevent_type VARCHAR(48) NOT NULL, \n\tactor VARCHAR(16) NOT NULL, \n\tpayload_json TEXT NOT NULL, \n\tcreated_at VARCHAR(40) NOT NULL, \n\tPRIMARY KEY (seq), \n\tUNIQUE (id)\n)',
    'CREATE INDEX ix_audit_events_owner_user_id ON audit_events (owner_user_id)',
    'CREATE INDEX ix_audit_events_task_id ON audit_events (task_id)',
    'CREATE INDEX ix_audit_events_plan_id ON audit_events (plan_id)',
    'CREATE INDEX ix_audit_events_event_type ON audit_events (event_type)',
]

_DOWN_TABLES = [
    "audit_events",
]


def upgrade() -> None:
    for statement in _UP:
        op.execute(statement)


def downgrade() -> None:
    for table in _DOWN_TABLES:
        op.execute(f"DROP TABLE IF EXISTS {table}")
