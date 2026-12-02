"""Focused SQLite tests for credit limit change endpoint handlers."""

import unittest
from datetime import date, datetime
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import create_engine, event
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from database import (
    Base,
    CreditLimitChangeAuditDB,
    CreditLimitChangeRequestDB,
    CustomerDB,
    SalesOrderDB,
)
from routers.credit_limit_changes import (
    _is_pending_request_unique_violation,
    approve_credit_limit_change_request,
    get_credit_limit_change_request,
    list_credit_limit_change_requests,
    reject_credit_limit_change_request,
    submit_credit_limit_change_request,
)
from routers.customers import create_customer, update_customer
from main import app
from schemas import (
    CreditLimitChangeDecision,
    CreditLimitChangeRequestCreate,
    CreditLimitChangeStatus,
    CustomerCreate,
    CustomerUpdate,
    PaymentTerms,
)


class CreditLimitChangeAPITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )

        @event.listens_for(cls.engine, "connect")
        def enable_foreign_keys(connection, _record):
            connection.execute("PRAGMA foreign_keys=ON")

        cls.Session = sessionmaker(bind=cls.engine, expire_on_commit=False)

    @classmethod
    def tearDownClass(cls):
        cls.engine.dispose()

    def setUp(self):
        Base.metadata.create_all(self.engine)
        self.db = self.Session()

    def tearDown(self):
        self.db.close()
        Base.metadata.drop_all(self.engine)

    def create_customer(self, credit_limit="1000.00"):
        suffix = uuid4().hex
        return create_customer(CustomerCreate(
            name=f"Credit Limit API {suffix}",
            country="IN",
            email=f"credit-limit-{suffix}@example.test",
            credit_limit=Decimal(credit_limit),
            payment_terms=PaymentTerms.net_30,
        ), self.db)

    def submit_request(self, customer_id, requested_limit="1500.00"):
        return submit_credit_limit_change_request(
            customer_id,
            CreditLimitChangeRequestCreate(
                requested_credit_limit=Decimal(requested_limit),
                requested_by="account-owner",
            ),
            self.db,
        )

    @staticmethod
    def decision(reason="Documents verified and financial evidence supports the requested adjustment"):
        return CreditLimitChangeDecision(
            reviewed_by="finance-reviewer", decision_reason=reason
        )

    def add_order_exposure(self, customer_id, amount):
        order = SalesOrderDB(
            customer_id=customer_id,
            order_date=date(2026, 1, 1),
            order_amount=Decimal(amount),
            order_status="OPEN",
        )
        self.db.add(order)
        self.db.commit()

    def add_request_record(
        self, customer_id, *, status="PENDING", requested_at=None,
        reviewed_at=None, requested_limit="1500.00", current_limit="1000.00",
    ):
        change_request = CreditLimitChangeRequestDB(
            customer_id=customer_id,
            current_credit_limit=Decimal(current_limit),
            requested_credit_limit=Decimal(requested_limit),
            exposure_at_request=Decimal("0.00"),
            request_status=status,
            requested_by="account-owner",
            requested_at=requested_at or datetime(2026, 1, 1),
            reviewed_by="reviewer" if reviewed_at else None,
            reviewed_at=reviewed_at,
            decision_reason="Prior decision" if reviewed_at else None,
        )
        self.db.add(change_request)
        self.db.commit()
        return change_request

    def test_submit_captures_server_exposure_and_request_audit(self):
        customer = self.create_customer()
        self.add_order_exposure(customer.id, "375.25")

        response = self.submit_request(customer.id, "1800.50")

        self.assertEqual(response.customer_id, customer.id)
        self.assertEqual(response.current_credit_limit, Decimal("1000.00"))
        self.assertEqual(response.requested_credit_limit, Decimal("1800.50"))
        self.assertEqual(response.exposure_at_request, Decimal("375.25"))
        self.assertEqual(response.request_status, "PENDING")
        audit = self.db.query(CreditLimitChangeAuditDB).filter_by(
            request_id=response.request_id
        ).one()
        self.assertEqual(audit.action, "REQUEST_CREATED")
        self.assertEqual(audit.previous_limit, Decimal("1000.00"))
        self.assertEqual(audit.new_limit, Decimal("1800.50"))

    def test_router_registers_all_requested_paths(self):
        routes = {
            (method.upper(), path)
            for path, operations in app.openapi()["paths"].items()
            for method in operations
        }
        expected = {
            ("POST", "/customers/{customer_id}/credit-limit-requests"),
            ("GET", "/credit-limit-requests"),
            ("GET", "/credit-limit-requests/{request_id}"),
            ("POST", "/credit-limit-requests/{request_id}/approve"),
            ("POST", "/credit-limit-requests/{request_id}/reject"),
        }
        self.assertTrue(expected.issubset(routes))
        approval_docs = app.openapi()["paths"][
            "/credit-limit-requests/{request_id}/approve"
        ]["post"]["description"]
        self.assertIn("preliminary validation only", approval_docs)
        self.assertIn("not establish that the explanation is a meaningful business justification", approval_docs)

    def test_submit_rejects_missing_customer_negative_limit_and_second_pending(self):
        with self.assertRaises(HTTPException) as missing:
            self.submit_request(999999)
        self.assertEqual(missing.exception.status_code, 404)

        customer = self.create_customer()
        with self.assertRaises(ValidationError):
            CreditLimitChangeRequestCreate(
                requested_credit_limit=Decimal("-1.00"), requested_by="owner"
            )

        self.submit_request(customer.id)
        with self.assertRaises(HTTPException) as duplicate:
            self.submit_request(customer.id)
        self.assertEqual(duplicate.exception.status_code, 409)

    def test_submit_blocks_active_cooldown_with_expiry_and_allows_exact_expiry(self):
        from unittest.mock import patch

        customer = self.create_customer()
        approval_time = datetime(2025, 1, 31, 12, 30)
        self.add_request_record(
            customer.id, status="APPROVED", reviewed_at=approval_time
        )

        with patch(
            "routers.credit_limit_changes._utc_now_naive",
            return_value=datetime(2026, 1, 31, 12, 29, 59),
        ):
            with self.assertRaises(HTTPException) as blocked:
                self.submit_request(customer.id)
        self.assertEqual(blocked.exception.status_code, 409)
        self.assertEqual(
            blocked.exception.detail["cooldown_expires_at"],
            "2026-01-31T12:30:00",
        )

        with patch(
            "routers.credit_limit_changes._utc_now_naive",
            return_value=datetime(2026, 1, 31, 12, 30),
        ):
            allowed = self.submit_request(customer.id)
        self.assertEqual(allowed.request_status, "PENDING")

    def test_rejected_request_does_not_consume_cooldown(self):
        customer = self.create_customer()
        self.add_request_record(
            customer.id, status="REJECTED", reviewed_at=datetime(2026, 1, 1)
        )

        response = self.submit_request(customer.id)

        self.assertEqual(response.request_status, "PENDING")

    def test_list_filter_pagination_and_detail_include_complete_audit_history(self):
        customer = self.create_customer()
        change_request = self.submit_request(customer.id)
        rejected = reject_credit_limit_change_request(
            change_request.request_id,
            self.decision("The application does not meet the documented risk criteria"),
            self.db,
        )
        self.assertEqual(rejected.request_status, "REJECTED")

        listing = list_credit_limit_change_requests(
            CreditLimitChangeStatus.rejected, 0, 1, self.db
        )
        self.assertEqual([item.request_id for item in listing], [change_request.request_id])
        detail = get_credit_limit_change_request(change_request.request_id, self.db)
        self.assertEqual(detail.customer_id, customer.id)
        self.assertEqual(
            [item.action for item in detail.audit_history],
            ["REQUEST_CREATED", "REJECTED"],
        )
        with self.assertRaises(HTTPException) as missing:
            get_credit_limit_change_request(999999, self.db)
        self.assertEqual(missing.exception.status_code, 404)

    def test_approval_updates_limit_and_audit_without_changing_snapshot(self):
        customer = self.create_customer()
        self.add_order_exposure(customer.id, "300.00")
        change_request = self.submit_request(customer.id, "1600.00")

        approved = approve_credit_limit_change_request(
            change_request.request_id, self.decision(), self.db
        )

        self.assertEqual(approved.request_status, "APPROVED")
        self.assertEqual(approved.exposure_at_request, Decimal("300.00"))
        self.assertEqual(approved.decision_reason, self.decision().decision_reason)
        self.db.refresh(customer)
        self.assertEqual(customer.credit_limit, Decimal("1600.00"))
        audit = self.db.query(CreditLimitChangeAuditDB).filter_by(
            request_id=change_request.request_id, action="APPROVED"
        ).one()
        self.assertEqual(audit.previous_limit, Decimal("1000.00"))
        self.assertEqual(audit.new_limit, Decimal("1600.00"))

    def test_approval_requires_meaningful_reason_when_exposure_exceeds_proposed_limit(self):
        customer = self.create_customer()
        self.add_order_exposure(customer.id, "600.00")
        change_request = self.submit_request(customer.id, "500.00")

        with self.assertRaises(HTTPException) as insufficient:
            approve_credit_limit_change_request(
                change_request.request_id, self.decision("Approved"), self.db
            )
        self.assertEqual(insufficient.exception.status_code, 422)
        self.assertIn("meaningful reviewer justification", insufficient.exception.detail)
        self.assertEqual(change_request.request_status, "PENDING")

        approved = approve_credit_limit_change_request(
            change_request.request_id,
            self.decision(
                "Exposure remains temporarily high, but collateral and verified cash flows mitigate repayment risk"
            ),
            self.db,
        )
        self.assertEqual(approved.request_status, "APPROVED")
        audit = self.db.query(CreditLimitChangeAuditDB).filter_by(
            request_id=change_request.request_id, action="APPROVED"
        ).one()
        self.assertIn("HIGH RISK", audit.reason)
        self.assertIn("600.00", audit.reason)

    def test_stale_missing_and_non_pending_approval_are_rejected(self):
        customer = self.create_customer()
        change_request = self.submit_request(customer.id)
        customer.credit_limit = Decimal("1100.00")
        self.db.commit()

        with self.assertRaises(HTTPException) as stale:
            approve_credit_limit_change_request(
                change_request.request_id, self.decision(), self.db
            )
        self.assertEqual(stale.exception.status_code, 409)
        with self.assertRaises(HTTPException) as missing:
            approve_credit_limit_change_request(999999, self.decision(), self.db)
        self.assertEqual(missing.exception.status_code, 404)

        change_request.request_status = "REJECTED"
        change_request.reviewed_at = datetime(2026, 1, 1)
        self.db.commit()
        with self.assertRaises(HTTPException) as repeated:
            approve_credit_limit_change_request(
                change_request.request_id, self.decision(), self.db
            )
        self.assertEqual(repeated.exception.status_code, 409)

    def test_rejection_preserves_limit_and_repeated_rejection_conflicts(self):
        customer = self.create_customer()
        change_request = self.submit_request(customer.id)

        rejected = reject_credit_limit_change_request(
            change_request.request_id,
            self.decision("The provided supporting records do not establish repayment capacity"),
            self.db,
        )
        self.assertEqual(rejected.request_status, "REJECTED")
        with self.assertRaises(HTTPException) as repeated:
            reject_credit_limit_change_request(
                change_request.request_id, self.decision(), self.db
            )
        self.assertEqual(repeated.exception.status_code, 409)
        self.db.refresh(customer)
        self.assertEqual(customer.credit_limit, Decimal("1000.00"))
        audit = self.db.query(CreditLimitChangeAuditDB).filter_by(
            request_id=change_request.request_id, action="REJECTED"
        ).one()
        self.assertEqual(audit.previous_limit, Decimal("1000.00"))
        self.assertEqual(audit.new_limit, Decimal("1000.00"))

    def test_audit_failure_rolls_back_request_and_audit_together(self):
        customer = self.create_customer()

        def fail_audit_flush(session, _flush_context, _instances):
            if any(isinstance(item, CreditLimitChangeAuditDB) for item in session.new):
                raise RuntimeError("forced credit limit audit failure")

        event.listen(self.db, "before_flush", fail_audit_flush)
        try:
            with self.assertRaisesRegex(RuntimeError, "audit failure"):
                self.submit_request(customer.id)
        finally:
            event.remove(self.db, "before_flush", fail_audit_flush)

        self.assertEqual(
            self.db.query(CreditLimitChangeRequestDB)
            .filter_by(customer_id=customer.id).count(),
            0,
        )
        self.assertEqual(self.db.query(CreditLimitChangeAuditDB).count(), 0)

    def test_pending_unique_race_maps_only_target_index_to_409(self):
        customer = self.create_customer()

        def add_competing_pending(session, _flush_context, _instances):
            request = next(
                (item for item in session.new if isinstance(item, CreditLimitChangeRequestDB)),
                None,
            )
            if request is not None and not getattr(request, "_race_injected", False):
                request._race_injected = True
                session.add(CreditLimitChangeRequestDB(
                    customer_id=request.customer_id,
                    current_credit_limit=request.current_credit_limit,
                    requested_credit_limit=request.requested_credit_limit,
                    exposure_at_request=request.exposure_at_request,
                    request_status="PENDING",
                    requested_by="concurrent-requester",
                    requested_at=request.requested_at,
                ))

        event.listen(self.db, "before_flush", add_competing_pending)
        try:
            with self.assertRaises(HTTPException) as duplicate:
                self.submit_request(customer.id)
        finally:
            event.remove(self.db, "before_flush", add_competing_pending)

        self.assertEqual(duplicate.exception.status_code, 409)
        self.assertEqual(
            self.db.query(CreditLimitChangeRequestDB)
            .filter_by(customer_id=customer.id).count(),
            0,
        )
        self.assertEqual(self.db.query(CreditLimitChangeAuditDB).count(), 0)

    def test_integrity_classifier_uses_postgres_constraint_diagnostic(self):
        target_violation = IntegrityError(
            "INSERT INTO CreditLimitChangeRequests ...",
            {},
            SimpleNamespace(
                diag=SimpleNamespace(
                    constraint_name="uq_credit_limit_change_pending_customer"
                )
            ),
        )
        other_violation = IntegrityError(
            "INSERT INTO CreditLimitChangeRequests ...",
            {},
            SimpleNamespace(diag=SimpleNamespace(constraint_name="some_other_unique")),
        )

        self.assertTrue(_is_pending_request_unique_violation(target_violation))
        self.assertFalse(_is_pending_request_unique_violation(other_violation))

    def test_unrelated_integrity_failure_is_rolled_back_and_not_mislabeled(self):
        customer = self.create_customer()

        def violate_exposure_check(session, _flush_context, _instances):
            for item in session.new:
                if isinstance(item, CreditLimitChangeRequestDB):
                    item.exposure_at_request = Decimal("-1.00")

        event.listen(self.db, "before_flush", violate_exposure_check)
        try:
            with self.assertRaises(IntegrityError) as failure:
                self.submit_request(customer.id)
        finally:
            event.remove(self.db, "before_flush", violate_exposure_check)

        self.assertFalse(_is_pending_request_unique_violation(failure.exception))
        self.assertEqual(
            self.db.query(CreditLimitChangeRequestDB)
            .filter_by(customer_id=customer.id).count(),
            0,
        )
        self.assertEqual(self.db.query(CreditLimitChangeAuditDB).count(), 0)

    def test_decision_audit_failure_rolls_back_customer_and_request_changes(self):
        customer = self.create_customer()
        change_request = self.submit_request(customer.id, "1600.00")

        def fail_audit_flush(session, _flush_context, _instances):
            if any(isinstance(item, CreditLimitChangeAuditDB) for item in session.new):
                raise RuntimeError("forced credit limit audit failure")

        event.listen(self.db, "before_flush", fail_audit_flush)
        try:
            with self.assertRaisesRegex(RuntimeError, "audit failure"):
                approve_credit_limit_change_request(
                    change_request.request_id, self.decision(), self.db
                )
        finally:
            event.remove(self.db, "before_flush", fail_audit_flush)

        self.db.expire_all()
        self.assertEqual(self.db.get(CustomerDB, customer.id).credit_limit, Decimal("1000.00"))
        self.assertEqual(
            self.db.get(CreditLimitChangeRequestDB, change_request.request_id).request_status,
            "PENDING",
        )
        self.assertEqual(self.db.query(CreditLimitChangeAuditDB).count(), 1)

    def test_customer_update_rejects_credit_limit_and_allows_other_fields(self):
        customer = self.create_customer()
        with self.assertRaises(ValidationError):
            CustomerUpdate(
                name="Updated customer",
                country="IN",
                email=customer.email,
                credit_limit="9999.00",
                payment_terms=PaymentTerms.net_45,
            )

        updated = update_customer(
            customer.id,
            CustomerUpdate(
                name="Updated customer",
                country="IN",
                email=customer.email,
                payment_terms=PaymentTerms.net_45,
            ),
            self.db,
        )
        self.assertEqual(updated.name, "Updated customer")
        self.assertEqual(updated.payment_terms, "Net_45")
        self.assertEqual(updated.credit_limit, Decimal("1000.00"))

        created = self.create_customer("2500.00")
        self.assertEqual(created.credit_limit, Decimal("2500.00"))


if __name__ == "__main__":
    unittest.main()
