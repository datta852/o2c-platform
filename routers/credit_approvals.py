from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from database import (
    CreditApprovalAuditDB,
    CreditApprovalRequestDB,
    CustomerDB,
    SalesOrderDB,
    get_db,
)
from schemas import (
    CreditApprovalDecisionRequest,
    CreditApprovalRequestResponse,
    CreditApprovalAuditResponse,
    CreditApprovalCustomerSummary,
    CreditApprovalDetailResponse,
    CreditApprovalOrderSummary,
    CreditApprovalStatus,
    order_Status,
)
from security import require_api_key


router = APIRouter(
    prefix="/credit-approvals",
    tags=["Credit Approvals"],
    dependencies=[Depends(require_api_key)],
)


@router.get("/", response_model=list[CreditApprovalRequestResponse])
def list_credit_approval_requests(
    approval_status: CreditApprovalStatus | None = Query(default=None),
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=20, ge=1, le=100),
    db: Session = Depends(get_db),
):
    query = db.query(CreditApprovalRequestDB)
    if approval_status is not None:
        query = query.filter(
            CreditApprovalRequestDB.approval_status == approval_status.value
        )
    return (
        query.order_by(
            CreditApprovalRequestDB.requested_at.desc(),
            CreditApprovalRequestDB.approval_id.desc(),
        )
        .offset(skip)
        .limit(limit)
        .all()
    )


@router.get("/{approval_id}", response_model=CreditApprovalDetailResponse)
def get_credit_approval_request(
    approval_id: int,
    db: Session = Depends(get_db),
):
    # Join the related records in one query, then fetch the audit history once.
    row = (
        db.query(CreditApprovalRequestDB, SalesOrderDB, CustomerDB)
        .join(SalesOrderDB, SalesOrderDB.order_id == CreditApprovalRequestDB.order_id)
        .join(CustomerDB, CustomerDB.id == CreditApprovalRequestDB.customer_id)
        .filter(CreditApprovalRequestDB.approval_id == approval_id)
        .first()
    )
    if row is None:
        raise HTTPException(status_code=404, detail="Credit approval request not found")

    approval, order, customer = row
    audits = (
        db.query(CreditApprovalAuditDB)
        .filter(CreditApprovalAuditDB.approval_id == approval_id)
        .order_by(
            CreditApprovalAuditDB.occurred_at.asc(),
            CreditApprovalAuditDB.audit_id.asc(),
        )
        .all()
    )
    request_data = CreditApprovalRequestResponse.model_validate(approval).model_dump()
    return CreditApprovalDetailResponse(
        **request_data,
        sales_order=CreditApprovalOrderSummary.model_validate(order),
        customer=CreditApprovalCustomerSummary.model_validate(customer),
        audit_history=[CreditApprovalAuditResponse.model_validate(audit) for audit in audits],
    )


def _decide(
    approval_id: int,
    decision: CreditApprovalStatus,
    request: CreditApprovalDecisionRequest,
    db: Session,
) -> CreditApprovalRequestDB:
    # The approval row serializes concurrent reviews on databases supporting
    # SELECT FOR UPDATE. SQLite ignores the lock and still enforces state checks.
    approval = (
        db.query(CreditApprovalRequestDB)
        .filter(CreditApprovalRequestDB.approval_id == approval_id)
        .with_for_update()
        .first()
    )
    if approval is None:
        raise HTTPException(status_code=404, detail="Credit approval request not found")
    if approval.approval_status != CreditApprovalStatus.pending.value:
        raise HTTPException(
            status_code=409,
            detail="Credit approval request has already been reviewed",
        )

    order = (
        db.query(SalesOrderDB)
        .filter(SalesOrderDB.order_id == approval.order_id)
        .with_for_update()
        .first()
    )
    if order is None:
        raise HTTPException(status_code=409, detail="Credit approval order no longer exists")
    if order.order_status != order_Status.blocked.value:
        raise HTTPException(
            status_code=409,
            detail="Credit approval order must still be BLOCKED",
        )
    if order.customer_id != approval.customer_id or order.order_amount != approval.requested_amount:
        raise HTTPException(
            status_code=409,
            detail="Credit approval request is stale because the order customer or amount changed",
        )

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    next_status = decision.value
    try:
        approval.approval_status = next_status
        approval.reviewed_at = now
        approval.reviewed_by = request.reviewed_by
        approval.decision_reason = request.decision_reason
        order.order_status = (
            order_Status.processed.value
            if next_status == CreditApprovalStatus.approved.value
            else order_Status.cancelled.value
        )
        db.add(CreditApprovalAuditDB(
            approval_id=approval.approval_id,
            action=next_status,
            previous_status=CreditApprovalStatus.pending.value,
            new_status=next_status,
            performed_by=request.reviewed_by,
            reason=request.decision_reason,
            occurred_at=now,
        ))
        db.commit()
    except Exception:
        db.rollback()
        raise

    db.refresh(approval)
    return approval


@router.post("/{approval_id}/approve", response_model=CreditApprovalRequestResponse)
def approve_credit_request(
    approval_id: int,
    request: CreditApprovalDecisionRequest,
    db: Session = Depends(get_db),
):
    return _decide(approval_id, CreditApprovalStatus.approved, request, db)


@router.post("/{approval_id}/reject", response_model=CreditApprovalRequestResponse)
def reject_credit_request(
    approval_id: int,
    request: CreditApprovalDecisionRequest,
    db: Session = Depends(get_db),
):
    return _decide(approval_id, CreditApprovalStatus.rejected, request, db)
