"""API endpoints for customer credit limit change requests."""

import re
import sqlite3
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from database import (
    CreditLimitChangeAuditDB,
    CreditLimitChangeRequestDB,
    CustomerDB,
    get_db,
)
from schemas import (
    CreditLimitChangeAuditResponse,
    CreditLimitChangeDecision,
    CreditLimitChangeDetailResponse,
    CreditLimitChangeRequestCreate,
    CreditLimitChangeRequestResponse,
    CreditLimitChangeStatus,
)
from security import require_api_key
from services.credit_limit_changes import (
    credit_limit_change_cooldown_expires_at,
    is_credit_limit_change_cooldown_active,
)
from services.credit_management import CustomerNotFoundError, calculate_credit_exposure


router = APIRouter(
    tags=["Credit Limit Changes"],
    dependencies=[Depends(require_api_key)],
)

_PENDING_REQUEST_INDEX = "uq_credit_limit_change_pending_customer"


def _is_pending_request_unique_violation(error: IntegrityError) -> bool:
    """Recognize only the customer-level pending-request unique index error."""
    original = error.orig
    diagnostic = getattr(original, "diag", None)
    constraint_name = (
        getattr(diagnostic, "constraint_name", None)
        or getattr(original, "constraint_name", None)
    )
    if constraint_name == _PENDING_REQUEST_INDEX:
        return True

    # SQLite does not include partial-index names in this error. Its extended
    # code and exact table/column message identify this index without mistaking
    # unrelated CHECK, FK, or primary-key failures for pending duplicates.
    sqlite_code = getattr(original, "sqlite_errorcode", None)
    sqlite_message = str(original).strip()
    return (
        isinstance(original, sqlite3.IntegrityError)
        and sqlite_code == sqlite3.SQLITE_CONSTRAINT_UNIQUE
        and sqlite_message
        == "UNIQUE constraint failed: CreditLimitChangeRequests.customer_id"
    )


def _utc_now_naive() -> datetime:
    """Return the current UTC time in the project's naive timestamp format."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _is_meaningful_high_risk_justification(reason: str) -> bool:
    """Reject generic explanations when an approval leaves exposure uncovered."""
    normalized = " ".join(reason.split()).strip()
    words = re.findall(r"[A-Za-z0-9]+", normalized)
    generic_reasons = {
        "approved",
        "ok",
        "fine",
        "looks good",
        "acceptable",
        "justified",
        "exception approved",
        "reviewed",
    }
    return (
        len(normalized) >= 30
        and len(words) >= 4
        and normalized.casefold() not in generic_reasons
    )


def _get_customer_for_update(customer_id: int, db: Session) -> CustomerDB | None:
    # PostgreSQL serializes changes to a customer row; SQLite ignores this lock
    # and relies on the pending-request partial unique index as the final guard.
    return (
        db.query(CustomerDB)
        .filter(CustomerDB.id == customer_id)
        .with_for_update()
        .first()
    )


@router.post(
    "/customers/{customer_id}/credit-limit-requests",
    response_model=CreditLimitChangeRequestResponse,
)
def submit_credit_limit_change_request(
    customer_id: int,
    request: CreditLimitChangeRequestCreate,
    db: Session = Depends(get_db),
):
    customer = _get_customer_for_update(customer_id, db)
    if customer is None:
        raise HTTPException(status_code=404, detail="Customer not found")

    has_pending = db.query(CreditLimitChangeRequestDB.request_id).filter(
        CreditLimitChangeRequestDB.customer_id == customer_id,
        CreditLimitChangeRequestDB.request_status == CreditLimitChangeStatus.pending.value,
    ).first()
    if has_pending is not None:
        raise HTTPException(
            status_code=409,
            detail="Customer already has a pending credit limit change request",
        )

    latest_approved = (
        db.query(CreditLimitChangeRequestDB)
        .filter(
            CreditLimitChangeRequestDB.customer_id == customer_id,
            CreditLimitChangeRequestDB.request_status == CreditLimitChangeStatus.approved.value,
            CreditLimitChangeRequestDB.reviewed_at.isnot(None),
        )
        .order_by(
            CreditLimitChangeRequestDB.reviewed_at.desc(),
            CreditLimitChangeRequestDB.request_id.desc(),
        )
        .first()
    )

    now = _utc_now_naive()
    latest_approved_at = latest_approved.reviewed_at if latest_approved else None
    if is_credit_limit_change_cooldown_active(latest_approved_at, now):
        expiry = credit_limit_change_cooldown_expires_at(latest_approved_at)
        raise HTTPException(
            status_code=409,
            detail={
                "message": "A credit limit change was approved within the last 12 calendar months",
                "cooldown_expires_at": expiry.isoformat(),
            },
        )

    try:
        exposure = calculate_credit_exposure(customer_id, db)
    except CustomerNotFoundError as error:
        raise HTTPException(status_code=404, detail="Customer not found") from error

    change_request = CreditLimitChangeRequestDB(
        customer_id=customer.id,
        current_credit_limit=customer.credit_limit,
        requested_credit_limit=request.requested_credit_limit,
        exposure_at_request=exposure.total_credit_exposure,
        request_status=CreditLimitChangeStatus.pending.value,
        requested_by=request.requested_by,
        requested_at=now,
        reviewed_by=None,
        reviewed_at=None,
        decision_reason=None,
    )

    try:
        db.add(change_request)
        db.flush()
        db.add(CreditLimitChangeAuditDB(
            request_id=change_request.request_id,
            action="REQUEST_CREATED",
            previous_limit=customer.credit_limit,
            new_limit=request.requested_credit_limit,
            performed_by=request.requested_by,
            reason=None,
            occurred_at=now,
        ))
        db.commit()
    except IntegrityError as error:
        db.rollback()
        if _is_pending_request_unique_violation(error):
            raise HTTPException(
                status_code=409,
                detail="A pending credit limit change request already exists for this customer",
            ) from error
        raise
    except Exception:
        db.rollback()
        raise

    db.refresh(change_request)
    return change_request


@router.get(
    "/credit-limit-requests",
    response_model=list[CreditLimitChangeRequestResponse],
)
def list_credit_limit_change_requests(
    request_status: CreditLimitChangeStatus | None = Query(default=None),
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=20, ge=1, le=100),
    db: Session = Depends(get_db),
):
    query = db.query(CreditLimitChangeRequestDB)
    if request_status is not None:
        query = query.filter(
            CreditLimitChangeRequestDB.request_status == request_status.value
        )
    return (
        query.order_by(
            CreditLimitChangeRequestDB.requested_at.desc(),
            CreditLimitChangeRequestDB.request_id.desc(),
        )
        .offset(skip)
        .limit(limit)
        .all()
    )


@router.get(
    "/credit-limit-requests/{request_id}",
    response_model=CreditLimitChangeDetailResponse,
)
def get_credit_limit_change_request(
    request_id: int,
    db: Session = Depends(get_db),
):
    change_request = (
        db.query(CreditLimitChangeRequestDB)
        .filter(CreditLimitChangeRequestDB.request_id == request_id)
        .first()
    )
    if change_request is None:
        raise HTTPException(status_code=404, detail="Credit limit change request not found")

    audits = (
        db.query(CreditLimitChangeAuditDB)
        .filter(CreditLimitChangeAuditDB.request_id == request_id)
        .order_by(
            CreditLimitChangeAuditDB.occurred_at.asc(),
            CreditLimitChangeAuditDB.audit_id.asc(),
        )
        .all()
    )
    request_data = CreditLimitChangeRequestResponse.model_validate(
        change_request
    ).model_dump()
    return CreditLimitChangeDetailResponse(
        **request_data,
        audit_history=[
            CreditLimitChangeAuditResponse.model_validate(audit) for audit in audits
        ],
    )


def _get_pending_request_for_update(request_id: int, db: Session) -> CreditLimitChangeRequestDB:
    change_request = (
        db.query(CreditLimitChangeRequestDB)
        .filter(CreditLimitChangeRequestDB.request_id == request_id)
        .with_for_update()
        .first()
    )
    if change_request is None:
        raise HTTPException(status_code=404, detail="Credit limit change request not found")
    if change_request.request_status != CreditLimitChangeStatus.pending.value:
        raise HTTPException(
            status_code=409,
            detail="Credit limit change request has already been reviewed",
        )
    return change_request


def _decide_credit_limit_change_request(
    request_id: int,
    decision: CreditLimitChangeDecision,
    db: Session,
    *,
    approve: bool,
) -> CreditLimitChangeRequestDB:
    change_request = _get_pending_request_for_update(request_id, db)
    customer = _get_customer_for_update(change_request.customer_id, db)
    if customer is None:
        raise HTTPException(status_code=409, detail="Request customer no longer exists")

    high_risk = False
    if approve:
        if customer.credit_limit != change_request.current_credit_limit:
            raise HTTPException(
                status_code=409,
                detail="Credit limit change request is stale because the customer's current credit limit changed",
            )
        try:
            exposure = calculate_credit_exposure(customer.id, db)
        except CustomerNotFoundError as error:
            raise HTTPException(status_code=404, detail="Customer not found") from error
        high_risk = exposure.total_credit_exposure > change_request.requested_credit_limit
        if high_risk and not _is_meaningful_high_risk_justification(
            decision.decision_reason
        ):
            raise HTTPException(
                status_code=422,
                detail=(
                    "A meaningful reviewer justification of at least 30 characters "
                    "and four words is required when proposed credit is below current exposure"
                ),
            )

    now = _utc_now_naive()
    status = (
        CreditLimitChangeStatus.approved.value
        if approve
        else CreditLimitChangeStatus.rejected.value
    )
    audit_reason = decision.decision_reason
    if high_risk:
        audit_reason = (
            f"HIGH RISK: current exposure {exposure.total_credit_exposure} exceeds "
            f"proposed credit limit {change_request.requested_credit_limit}. "
            f"Reviewer justification: {decision.decision_reason}"
        )

    try:
        if approve:
            customer.credit_limit = change_request.requested_credit_limit
        change_request.request_status = status
        change_request.reviewed_by = decision.reviewed_by
        change_request.reviewed_at = now
        change_request.decision_reason = decision.decision_reason
        db.add(CreditLimitChangeAuditDB(
            request_id=change_request.request_id,
            action=status,
            previous_limit=change_request.current_credit_limit,
            new_limit=(
                change_request.requested_credit_limit
                if approve
                else customer.credit_limit
            ),
            performed_by=decision.reviewed_by,
            reason=audit_reason,
            occurred_at=now,
        ))
        db.commit()
    except Exception:
        db.rollback()
        raise

    db.refresh(change_request)
    return change_request


@router.post(
    "/credit-limit-requests/{request_id}/approve",
    response_model=CreditLimitChangeRequestResponse,
    description=(
        "When current exposure exceeds the proposed credit limit, the reviewer "
        "must provide at least 30 characters and four words. These deterministic "
        "length and word-count checks are preliminary validation only; they do "
        "not establish that the explanation is a meaningful business justification. "
        "The reviewer remains responsible for supplying and assessing adequate rationale."
    ),
)
def approve_credit_limit_change_request(
    request_id: int,
    decision: CreditLimitChangeDecision,
    db: Session = Depends(get_db),
):
    """Approve a request, subject to current exposure and reviewer justification."""
    return _decide_credit_limit_change_request(
        request_id, decision, db, approve=True
    )


@router.post(
    "/credit-limit-requests/{request_id}/reject",
    response_model=CreditLimitChangeRequestResponse,
)
def reject_credit_limit_change_request(
    request_id: int,
    decision: CreditLimitChangeDecision,
    db: Session = Depends(get_db),
):
    return _decide_credit_limit_change_request(
        request_id, decision, db, approve=False
    )
