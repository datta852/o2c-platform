"""Add credit limit change requests and audit history."""

from alembic import op
import sqlalchemy as sa


revision = "0004_credit_limit_changes"
down_revision = "0003_credit_approvals"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "CreditLimitChangeRequests",
        sa.Column("request_id", sa.Integer(), primary_key=True, nullable=False),
        sa.Column("customer_id", sa.Integer(), nullable=False),
        sa.Column("current_credit_limit", sa.Numeric(15, 2), nullable=False),
        sa.Column("requested_credit_limit", sa.Numeric(15, 2), nullable=False),
        sa.Column("exposure_at_request", sa.Numeric(15, 2), nullable=False),
        sa.Column("request_status", sa.String(), server_default=sa.text("'PENDING'"), nullable=False),
        sa.Column("requested_by", sa.String(), nullable=False),
        sa.Column("requested_at", sa.DateTime(), nullable=False),
        sa.Column("reviewed_by", sa.String(), nullable=True),
        sa.Column("reviewed_at", sa.DateTime(), nullable=True),
        sa.Column("decision_reason", sa.Text(), nullable=True),
        sa.ForeignKeyConstraint(["customer_id"], ["Customers.id"]),
        sa.CheckConstraint("current_credit_limit >= 0", name="ck_credit_limit_change_current_nonnegative"),
        sa.CheckConstraint("requested_credit_limit >= 0", name="ck_credit_limit_change_requested_nonnegative"),
        sa.CheckConstraint("exposure_at_request >= 0", name="ck_credit_limit_change_exposure_nonnegative"),
        sa.CheckConstraint("request_status IN ('PENDING', 'APPROVED', 'REJECTED')", name="ck_credit_limit_change_status"),
    )
    op.create_index("ix_CreditLimitChangeRequests_request_id", "CreditLimitChangeRequests", ["request_id"])
    op.create_index("ix_credit_limit_change_customer", "CreditLimitChangeRequests", ["customer_id"])
    op.create_index("ix_credit_limit_change_status", "CreditLimitChangeRequests", ["request_status"])
    op.create_index(
        "uq_credit_limit_change_pending_customer",
        "CreditLimitChangeRequests",
        ["customer_id"],
        unique=True,
        sqlite_where=sa.text("request_status = 'PENDING'"),
        postgresql_where=sa.text("request_status = 'PENDING'"),
    )

    op.create_table(
        "CreditLimitChangeAudits",
        sa.Column("audit_id", sa.Integer(), primary_key=True, nullable=False),
        sa.Column("request_id", sa.Integer(), nullable=False),
        sa.Column("action", sa.String(), nullable=False),
        sa.Column("previous_limit", sa.Numeric(15, 2), nullable=True),
        sa.Column("new_limit", sa.Numeric(15, 2), nullable=True),
        sa.Column("performed_by", sa.String(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("occurred_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["request_id"], ["CreditLimitChangeRequests.request_id"]),
        sa.CheckConstraint("action IN ('REQUEST_CREATED', 'APPROVED', 'REJECTED')", name="ck_credit_limit_change_audit_action"),
    )
    op.create_index("ix_CreditLimitChangeAudits_audit_id", "CreditLimitChangeAudits", ["audit_id"])
    op.create_index("ix_credit_limit_change_audit_request_time", "CreditLimitChangeAudits", ["request_id", "occurred_at"])


def downgrade() -> None:
    op.drop_index("ix_credit_limit_change_audit_request_time", table_name="CreditLimitChangeAudits")
    op.drop_index("ix_CreditLimitChangeAudits_audit_id", table_name="CreditLimitChangeAudits")
    op.drop_table("CreditLimitChangeAudits")
    op.drop_index("uq_credit_limit_change_pending_customer", table_name="CreditLimitChangeRequests")
    op.drop_index("ix_credit_limit_change_status", table_name="CreditLimitChangeRequests")
    op.drop_index("ix_credit_limit_change_customer", table_name="CreditLimitChangeRequests")
    op.drop_index("ix_CreditLimitChangeRequests_request_id", table_name="CreditLimitChangeRequests")
    op.drop_table("CreditLimitChangeRequests")
