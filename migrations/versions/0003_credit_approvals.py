"""Add credit approval requests and audit history."""

from alembic import op
import sqlalchemy as sa


revision = "0003_credit_approvals"
down_revision = "0002_o2c_workflows"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "CreditApprovalRequests",
        sa.Column("approval_id", sa.Integer(), primary_key=True, nullable=False),
        sa.Column("order_id", sa.Integer(), nullable=False),
        sa.Column("customer_id", sa.Integer(), nullable=False),
        sa.Column("requested_amount", sa.Numeric(15, 2), nullable=False),
        sa.Column("existing_exposure", sa.Numeric(15, 2), nullable=False),
        sa.Column("projected_exposure", sa.Numeric(15, 2), nullable=False),
        sa.Column(
            "approval_status",
            sa.String(),
            server_default=sa.text("'PENDING'"),
            nullable=False,
        ),
        sa.Column("requested_at", sa.DateTime(), nullable=False),
        sa.Column("reviewed_at", sa.DateTime(), nullable=True),
        sa.Column("reviewed_by", sa.String(), nullable=True),
        sa.Column("decision_reason", sa.Text(), nullable=True),
        sa.ForeignKeyConstraint(["customer_id"], ["Customers.id"]),
        sa.ForeignKeyConstraint(["order_id"], ["Salesorders.order_id"]),
        sa.UniqueConstraint("order_id", name="uq_credit_approval_requests_order"),
    )
    op.create_index(
        "ix_CreditApprovalRequests_approval_id",
        "CreditApprovalRequests",
        ["approval_id"],
    )

    op.create_table(
        "CreditApprovalAudits",
        sa.Column("audit_id", sa.Integer(), primary_key=True, nullable=False),
        sa.Column("approval_id", sa.Integer(), nullable=False),
        sa.Column("action", sa.String(), nullable=False),
        sa.Column("previous_status", sa.String(), nullable=True),
        sa.Column("new_status", sa.String(), nullable=False),
        sa.Column("performed_by", sa.String(), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("occurred_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["approval_id"], ["CreditApprovalRequests.approval_id"]
        ),
    )
    op.create_index(
        "ix_CreditApprovalAudits_audit_id",
        "CreditApprovalAudits",
        ["audit_id"],
    )


def downgrade() -> None:
    op.drop_table("CreditApprovalAudits")
    op.drop_table("CreditApprovalRequests")
