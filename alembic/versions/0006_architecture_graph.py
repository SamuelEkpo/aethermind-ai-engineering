"""Architecture Intelligence schema (Rev 2.0 Capability 1, T2):
versioned architecture snapshots, extracted code symbols, dependency
edges (confirmed vs inferred), and the DB-backed scan job table.

Frozen static DDL in the style of 0002/0005. Downgrade reverses
exactly these additions.

Revision ID: 0006
Revises: 0005
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_UP = [
    'CREATE TABLE architecture_snapshots (\n\tid VARCHAR(36) NOT NULL, \n\tproject_id VARCHAR(36) NOT NULL, \n\tlink_id VARCHAR(36) NOT NULL, \n\towner_user_id VARCHAR(36) NOT NULL, \n\trepo_id VARCHAR(64) NOT NULL, \n\tversion INTEGER NOT NULL, \n\trepo_state_hash VARCHAR(64) NOT NULL, \n\tstatus VARCHAR(16) NOT NULL, \n\tsummary_json TEXT NOT NULL, \n\tfile_facts_json TEXT NOT NULL, \n\tfile_count INTEGER NOT NULL, \n\tsymbol_count INTEGER NOT NULL, \n\tedge_count INTEGER NOT NULL, \n\tcreated_at VARCHAR(40) NOT NULL, \n\tupdated_at VARCHAR(40) NOT NULL, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(project_id) REFERENCES projects (id) ON DELETE CASCADE, \n\tFOREIGN KEY(link_id) REFERENCES project_repositories (id) ON DELETE CASCADE, \n\tFOREIGN KEY(owner_user_id) REFERENCES users (id)\n)',
    'CREATE UNIQUE INDEX uq_architecture_snapshots_version ON architecture_snapshots (project_id, link_id, version)',
    'CREATE INDEX ix_architecture_snapshots_project_id ON architecture_snapshots (project_id)',
    'CREATE INDEX ix_architecture_snapshots_link_id ON architecture_snapshots (link_id)',
    'CREATE TABLE code_symbols (\n\tid VARCHAR(36) NOT NULL, \n\tsnapshot_id VARCHAR(36) NOT NULL, \n\tproject_id VARCHAR(36) NOT NULL, \n\towner_user_id VARCHAR(36) NOT NULL, \n\tfile_path VARCHAR(1024) NOT NULL, \n\tname VARCHAR(255) NOT NULL, \n\tqualified_name VARCHAR(1024) NOT NULL, \n\tkind VARCHAR(24) NOT NULL, \n\tsignature TEXT, \n\tstart_line INTEGER NOT NULL, \n\tend_line INTEGER NOT NULL, \n\tparent_name VARCHAR(255), \n\tcreated_at VARCHAR(40) NOT NULL, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(snapshot_id) REFERENCES architecture_snapshots (id) ON DELETE CASCADE, \n\tFOREIGN KEY(project_id) REFERENCES projects (id) ON DELETE CASCADE, \n\tFOREIGN KEY(owner_user_id) REFERENCES users (id)\n)',
    'CREATE INDEX ix_code_symbols_snapshot_id ON code_symbols (snapshot_id)',
    'CREATE INDEX ix_code_symbols_project_id ON code_symbols (project_id)',
    'CREATE TABLE dependency_edges (\n\tid VARCHAR(36) NOT NULL, \n\tsnapshot_id VARCHAR(36) NOT NULL, \n\tproject_id VARCHAR(36) NOT NULL, \n\towner_user_id VARCHAR(36) NOT NULL, \n\tsource_path VARCHAR(1024) NOT NULL, \n\ttarget_path VARCHAR(1024) NOT NULL, \n\tkind VARCHAR(24) NOT NULL, \n\tconfidence VARCHAR(16) NOT NULL, \n\tis_external INTEGER NOT NULL, \n\tcreated_at VARCHAR(40) NOT NULL, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(snapshot_id) REFERENCES architecture_snapshots (id) ON DELETE CASCADE, \n\tFOREIGN KEY(project_id) REFERENCES projects (id) ON DELETE CASCADE, \n\tFOREIGN KEY(owner_user_id) REFERENCES users (id)\n)',
    'CREATE INDEX ix_dependency_edges_snapshot_id ON dependency_edges (snapshot_id)',
    'CREATE INDEX ix_dependency_edges_project_id ON dependency_edges (project_id)',
    'CREATE INDEX ix_dependency_edges_snapshot_source ON dependency_edges (snapshot_id, source_path)',
    'CREATE TABLE architecture_jobs (\n\tid VARCHAR(36) NOT NULL, \n\tproject_id VARCHAR(36) NOT NULL, \n\tlink_id VARCHAR(36) NOT NULL, \n\towner_user_id VARCHAR(36) NOT NULL, \n\tkind VARCHAR(32) NOT NULL, \n\tstatus VARCHAR(16) NOT NULL, \n\tsnapshot_id VARCHAR(36), \n\terror TEXT, \n\tcreated_at VARCHAR(40) NOT NULL, \n\tupdated_at VARCHAR(40) NOT NULL, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(project_id) REFERENCES projects (id) ON DELETE CASCADE, \n\tFOREIGN KEY(link_id) REFERENCES project_repositories (id) ON DELETE CASCADE, \n\tFOREIGN KEY(owner_user_id) REFERENCES users (id)\n)',
    'CREATE INDEX ix_architecture_jobs_project_id ON architecture_jobs (project_id)',
]

_DOWN = [
    'DROP TABLE architecture_jobs',
    'DROP TABLE dependency_edges',
    'DROP TABLE code_symbols',
    'DROP TABLE architecture_snapshots',
]


def upgrade() -> None:
    for statement in _UP:
        op.execute(statement)


def downgrade() -> None:
    for statement in _DOWN:
        op.execute(statement)
