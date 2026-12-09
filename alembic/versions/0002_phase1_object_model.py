"""Phase 1 object model (Technical Spec V3 §3.2): the eleven lifecycle
tables plus the idempotency_keys table sanctioned by §6.1. Frozen
static DDL generated from the Table definitions at authoring time.
Downgrade drops only these new tables (they hold no pre-Phase-1 data).

Revision ID: 0002
Revises: 0001
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_UP = [
    'CREATE TABLE projects (\n\tid VARCHAR(36) NOT NULL, \n\towner_user_id VARCHAR(36) NOT NULL, \n\tname VARCHAR(120) NOT NULL, \n\tdescription TEXT, \n\tdefault_runtime VARCHAR(32) NOT NULL, \n\tstatus VARCHAR(16) NOT NULL, \n\tcreated_at VARCHAR(40) NOT NULL, \n\tupdated_at VARCHAR(40) NOT NULL, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(owner_user_id) REFERENCES users (id)\n)',
    'CREATE INDEX ix_projects_owner_user_id ON projects (owner_user_id)',
    'CREATE TABLE project_repositories (\n\tid VARCHAR(36) NOT NULL, \n\tproject_id VARCHAR(36) NOT NULL, \n\towner_user_id VARCHAR(36) NOT NULL, \n\tcustomer_id VARCHAR(64) NOT NULL, \n\trepo_id VARCHAR(32) NOT NULL, \n\tprovider VARCHAR(16) NOT NULL, \n\tgit_url TEXT NOT NULL, \n\tdefault_branch VARCHAR(120), \n\tcreated_at VARCHAR(40) NOT NULL, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(project_id) REFERENCES projects (id) ON DELETE CASCADE, \n\tFOREIGN KEY(owner_user_id) REFERENCES users (id)\n)',
    'CREATE INDEX ix_project_repositories_owner_user_id ON project_repositories (owner_user_id)',
    'CREATE UNIQUE INDEX uq_project_repositories_link ON project_repositories (project_id, customer_id, repo_id)',
    'CREATE INDEX ix_project_repositories_project_id ON project_repositories (project_id)',
    'CREATE TABLE sessions (\n\tid VARCHAR(36) NOT NULL, \n\tproject_id VARCHAR(36) NOT NULL, \n\towner_user_id VARCHAR(36) NOT NULL, \n\ttitle VARCHAR(160), \n\tstatus VARCHAR(16) NOT NULL, \n\tcreated_at VARCHAR(40) NOT NULL, \n\tupdated_at VARCHAR(40) NOT NULL, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(project_id) REFERENCES projects (id) ON DELETE CASCADE, \n\tFOREIGN KEY(owner_user_id) REFERENCES users (id)\n)',
    'CREATE INDEX ix_sessions_project_id ON sessions (project_id)',
    'CREATE INDEX ix_sessions_owner_user_id ON sessions (owner_user_id)',
    'CREATE TABLE tasks (\n\tid VARCHAR(36) NOT NULL, \n\tsession_id VARCHAR(36) NOT NULL, \n\tproject_id VARCHAR(36) NOT NULL, \n\trepository_id VARCHAR(36) NOT NULL, \n\towner_user_id VARCHAR(36) NOT NULL, \n\tdescription TEXT NOT NULL, \n\tstatus VARCHAR(24) NOT NULL, \n\tcurrent_plan_id VARCHAR(36), \n\tfailure_reason TEXT, \n\tcreated_at VARCHAR(40) NOT NULL, \n\tupdated_at VARCHAR(40) NOT NULL, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(session_id) REFERENCES sessions (id) ON DELETE CASCADE, \n\tFOREIGN KEY(project_id) REFERENCES projects (id) ON DELETE CASCADE, \n\tFOREIGN KEY(repository_id) REFERENCES project_repositories (id), \n\tFOREIGN KEY(owner_user_id) REFERENCES users (id)\n)',
    'CREATE INDEX ix_tasks_status ON tasks (status)',
    'CREATE INDEX ix_tasks_session_id ON tasks (session_id)',
    'CREATE INDEX ix_tasks_current_plan_id ON tasks (current_plan_id)',
    'CREATE INDEX ix_tasks_project_id ON tasks (project_id)',
    'CREATE INDEX ix_tasks_owner_user_id ON tasks (owner_user_id)',
    'CREATE INDEX ix_tasks_repository_id ON tasks (repository_id)',
    'CREATE TABLE plans (\n\tid VARCHAR(36) NOT NULL, \n\ttask_id VARCHAR(36) NOT NULL, \n\towner_user_id VARCHAR(36) NOT NULL, \n\tversion INTEGER NOT NULL, \n\tstatus VARCHAR(20) NOT NULL, \n\tplan_json TEXT NOT NULL, \n\taction_set_hash VARCHAR(64) NOT NULL, \n\tmodel_provider VARCHAR(64), \n\tmodel_id VARCHAR(64), \n\tsupersedes_plan_id VARCHAR(36), \n\tcreated_at VARCHAR(40) NOT NULL, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(task_id) REFERENCES tasks (id) ON DELETE CASCADE, \n\tFOREIGN KEY(owner_user_id) REFERENCES users (id), \n\tFOREIGN KEY(supersedes_plan_id) REFERENCES plans (id)\n)',
    'CREATE INDEX ix_plans_task_id ON plans (task_id)',
    'CREATE UNIQUE INDEX uq_plans_task_version ON plans (task_id, version)',
    'CREATE TABLE approvals (\n\tid VARCHAR(36) NOT NULL, \n\tplan_id VARCHAR(36) NOT NULL, \n\ttask_id VARCHAR(36) NOT NULL, \n\towner_user_id VARCHAR(36) NOT NULL, \n\taction_set_hash VARCHAR(64) NOT NULL, \n\tstatus VARCHAR(16) NOT NULL, \n\tdecided_by_user_id VARCHAR(36), \n\tdecision_note TEXT, \n\trequested_at VARCHAR(40) NOT NULL, \n\texpires_at VARCHAR(40) NOT NULL, \n\tdecided_at VARCHAR(40), \n\tconsumed_at VARCHAR(40), \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(plan_id) REFERENCES plans (id) ON DELETE CASCADE, \n\tFOREIGN KEY(task_id) REFERENCES tasks (id) ON DELETE CASCADE, \n\tFOREIGN KEY(owner_user_id) REFERENCES users (id), \n\tFOREIGN KEY(decided_by_user_id) REFERENCES users (id)\n)',
    "CREATE UNIQUE INDEX uq_approvals_one_pending ON approvals (plan_id) WHERE status = 'pending'",
    'CREATE INDEX ix_approvals_plan_id ON approvals (plan_id)',
    'CREATE INDEX ix_approvals_task_id ON approvals (task_id)',
    'CREATE TABLE tool_executions (\n\tid VARCHAR(36) NOT NULL, \n\ttask_id VARCHAR(36) NOT NULL, \n\tplan_id VARCHAR(36) NOT NULL, \n\tapproval_id VARCHAR(36), \n\towner_user_id VARCHAR(36) NOT NULL, \n\taction_id VARCHAR(64) NOT NULL, \n\ttool VARCHAR(48) NOT NULL, \n\tpermission_level VARCHAR(2) NOT NULL, \n\targuments_json TEXT NOT NULL, \n\tstatus VARCHAR(16) NOT NULL, \n\tresult_summary TEXT, \n\terror TEXT, \n\tstarted_at VARCHAR(40), \n\tfinished_at VARCHAR(40), \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(task_id) REFERENCES tasks (id) ON DELETE CASCADE, \n\tFOREIGN KEY(plan_id) REFERENCES plans (id), \n\tFOREIGN KEY(approval_id) REFERENCES approvals (id), \n\tFOREIGN KEY(owner_user_id) REFERENCES users (id)\n)',
    'CREATE UNIQUE INDEX uq_tool_executions_plan_action ON tool_executions (plan_id, action_id)',
    'CREATE INDEX ix_tool_executions_task_id ON tool_executions (task_id)',
    'CREATE TABLE file_changes (\n\tid VARCHAR(36) NOT NULL, \n\ttask_id VARCHAR(36) NOT NULL, \n\tplan_id VARCHAR(36) NOT NULL, \n\ttool_execution_id VARCHAR(36), \n\towner_user_id VARCHAR(36) NOT NULL, \n\tfile_path VARCHAR(512) NOT NULL, \n\tchange_type VARCHAR(12) NOT NULL, \n\tdiff TEXT NOT NULL, \n\tstatus VARCHAR(16) NOT NULL, \n\tcreated_at VARCHAR(40) NOT NULL, \n\tupdated_at VARCHAR(40) NOT NULL, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(task_id) REFERENCES tasks (id) ON DELETE CASCADE, \n\tFOREIGN KEY(plan_id) REFERENCES plans (id), \n\tFOREIGN KEY(tool_execution_id) REFERENCES tool_executions (id), \n\tFOREIGN KEY(owner_user_id) REFERENCES users (id)\n)',
    'CREATE INDEX ix_file_changes_task_id ON file_changes (task_id)',
    'CREATE TABLE test_runs (\n\tid VARCHAR(36) NOT NULL, \n\ttask_id VARCHAR(36) NOT NULL, \n\tplan_id VARCHAR(36) NOT NULL, \n\ttool_execution_id VARCHAR(36), \n\towner_user_id VARCHAR(36) NOT NULL, \n\tcommand TEXT NOT NULL, \n\texit_code INTEGER, \n\tstatus VARCHAR(16) NOT NULL, \n\tlog_tail TEXT, \n\tsandbox_provider VARCHAR(24), \n\tisolation_report TEXT, \n\tstarted_at VARCHAR(40), \n\tfinished_at VARCHAR(40), \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(task_id) REFERENCES tasks (id) ON DELETE CASCADE, \n\tFOREIGN KEY(plan_id) REFERENCES plans (id), \n\tFOREIGN KEY(tool_execution_id) REFERENCES tool_executions (id), \n\tFOREIGN KEY(owner_user_id) REFERENCES users (id)\n)',
    'CREATE INDEX ix_test_runs_task_id ON test_runs (task_id)',
    'CREATE TABLE models (\n\tid VARCHAR(36) NOT NULL, \n\tprovider VARCHAR(48) NOT NULL, \n\tmodel_id VARCHAR(128) NOT NULL, \n\tdisplay_name VARCHAR(160) NOT NULL, \n\tcapabilities_json TEXT NOT NULL, \n\tis_default INTEGER NOT NULL, \n\tenabled INTEGER NOT NULL, \n\tcreated_at VARCHAR(40) NOT NULL, \n\tupdated_at VARCHAR(40) NOT NULL, \n\tPRIMARY KEY (id)\n)',
    'CREATE UNIQUE INDEX uq_models_provider_model ON models (provider, model_id)',
    'CREATE TABLE memory_records (\n\tid VARCHAR(36) NOT NULL, \n\tproject_id VARCHAR(36) NOT NULL, \n\towner_user_id VARCHAR(36) NOT NULL, \n\tcategory VARCHAR(32) NOT NULL, \n\tcontent TEXT NOT NULL, \n\tsource_task_id VARCHAR(36), \n\tcreated_at VARCHAR(40) NOT NULL, \n\tupdated_at VARCHAR(40) NOT NULL, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(project_id) REFERENCES projects (id) ON DELETE CASCADE, \n\tFOREIGN KEY(owner_user_id) REFERENCES users (id), \n\tFOREIGN KEY(source_task_id) REFERENCES tasks (id)\n)',
    'CREATE INDEX ix_memory_records_project_id ON memory_records (project_id)',
    'CREATE TABLE idempotency_keys (\n\towner_user_id VARCHAR(36) NOT NULL, \n\tendpoint VARCHAR(80) NOT NULL, \n\t"key" VARCHAR(120) NOT NULL, \n\trequest_hash VARCHAR(64) NOT NULL, \n\tresponse_json TEXT NOT NULL, \n\tstatus_code INTEGER NOT NULL, \n\tcreated_at VARCHAR(40) NOT NULL\n)',
    'CREATE UNIQUE INDEX uq_idempotency_owner_endpoint_key ON idempotency_keys (owner_user_id, endpoint, "key")',
]

_DOWN_TABLES = [
    "idempotency_keys",
    "memory_records",
    "models",
    "test_runs",
    "file_changes",
    "tool_executions",
    "approvals",
    "plans",
    "tasks",
    "sessions",
    "project_repositories",
    "projects",
]


def upgrade() -> None:
    for statement in _UP:
        op.execute(statement)


def downgrade() -> None:
    for table in _DOWN_TABLES:
        op.execute(f"DROP TABLE IF EXISTS {table}")
