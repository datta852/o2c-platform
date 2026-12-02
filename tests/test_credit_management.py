import atexit
import os
import tempfile
import unittest
from datetime import date, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

# Import database models while DATABASE_URL points at a disposable location.
# This protects the default o2c.db when this test module is discovered alone.
_original_cwd = os.getcwd()
_original_database_url = os.environ.get("DATABASE_URL")
_import_directory = tempfile.TemporaryDirectory(dir=os.path.dirname(__file__))
os.environ["DATABASE_URL"] = "sqlite:///" + os.path.join(
    _import_directory.name, "application.sqlite"
).replace("\\", "/")
try:
    os.chdir(_import_directory.name)
    from sqlalchemy import create_engine, event
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    import database as _database_module
    from database import (
        Base,
        CustomerDB,
        CreditApprovalAuditDB,
        CreditApprovalRequestDB,
        InvoiceDB,
        PaymentAllocationDB,
        PaymentDB,
        SalesOrderDB,
    )
    from routers.sales_orders import create_sales_orders
    from routers.credit_approvals import (
        approve_credit_request,
        get_credit_approval_request,
        list_credit_approval_requests,
        reject_credit_request,
    )
    from services.credit_management import (
        CustomerNotFoundError,
        calculate_credit_exposure,
    )
    from schemas import (
        CreditApprovalAuditResponse,
        CreditApprovalDecisionRequest,
        CreditApprovalRequestResponse,
        CreditApprovalStatus,
        SalesOrderCreate,
    )
    from main import app
finally:
    os.chdir(_original_cwd)
    if _original_database_url is None:
        os.environ.pop("DATABASE_URL", None)
    else:
        os.environ["DATABASE_URL"] = _original_database_url


def _cleanup_import_database():
    _database_module.engine.dispose()
    _import_directory.cleanup()


atexit.register(_cleanup_import_database)


class CreditExposureCalculationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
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

    def add_customer(self, credit_limit=Decimal("1000.00")):
        suffix = uuid4().hex
        customer = CustomerDB(
            name=f"Credit Test {suffix}",
            country="IN",
            email=f"credit-{suffix}@example.test",
            credit_limit=credit_limit,
            payment_terms="Net_30",
        )
        self.db.add(customer)
        self.db.flush()
        return customer

    def add_order(self, customer_id, amount, status):
        order = SalesOrderDB(
            customer_id=customer_id,
            order_date=date.today(),
            order_amount=amount,
            order_status=status,
        )
        self.db.add(order)
        self.db.flush()
        return order

    def add_credit_approval(
        self,
        customer_id,
        amount=Decimal("1500.00"),
        status="PENDING",
        requested_at=None,
    ):
        order = self.add_order(customer_id, amount, "BLOCKED")
        approval = CreditApprovalRequestDB(
            order_id=order.order_id,
            customer_id=customer_id,
            requested_amount=amount,
            existing_exposure=Decimal("900.00"),
            projected_exposure=Decimal("2400.00"),
            approval_status=status,
            requested_at=requested_at or datetime.now(),
        )
        self.db.add(approval)
        self.db.flush()
        return order, approval

    def add_approval_audit(
        self, approval_id, action, occurred_at, previous_status=None, new_status="PENDING"
    ):
        audit = CreditApprovalAuditDB(
            approval_id=approval_id,
            action=action,
            previous_status=previous_status,
            new_status=new_status,
            performed_by="test-reviewer" if previous_status else None,
            reason=action,
            occurred_at=occurred_at,
        )
        self.db.add(audit)
        self.db.flush()
        return audit

    @staticmethod
    def decision_request(reviewer="finance-reviewer", reason="Reviewed supporting documents"):
        return CreditApprovalDecisionRequest(
            reviewed_by=reviewer,
            decision_reason=reason,
        )

    def add_invoice(self, customer_id, order_id, amount, status, allocated=Decimal("0")):
        invoice = InvoiceDB(
            customer_id=customer_id,
            sales_order_id=order_id,
            invoice_number=f"CREDIT-{uuid4().hex}",
            invoice_date=date.today(),
            due_date=date.today() + timedelta(days=30),
            invoice_amount=amount,
            invoice_status=status,
        )
        self.db.add(invoice)
        self.db.flush()

        if allocated:
            payment = PaymentDB(
                payment_reference=f"CREDIT-PAY-{uuid4().hex}",
                customer_id=customer_id,
                payment_date=date.today(),
                payment_amount=allocated,
                payment_method="BANK_TRANSFER",
                payment_status="COMPLETED",
            )
            self.db.add(payment)
            self.db.flush()
            self.db.add(PaymentAllocationDB(
                payment_id=payment.payment_id,
                invoice_id=invoice.invoice_id,
                allocated_amount=allocated,
            ))

        return invoice

    def test_calculates_receivables_and_uninvoiced_exposure_by_status(self):
        customer = self.add_customer(Decimal("1000.00"))

        # Eligible orders: unbilled OPEN, partly invoiced AWAITING_APPROVAL,
        # and PROCESSED with multiple invoices.
        open_order = self.add_order(customer.id, Decimal("300.00"), "OPEN")
        awaiting_order = self.add_order(customer.id, Decimal("300.00"), "AWAITING_APPROVAL")
        processed_order = self.add_order(customer.id, Decimal("300.00"), "PROCESSED")

        self.add_invoice(
            customer.id, awaiting_order.order_id, Decimal("200.00"),
            "PARTIALLY_PAID", Decimal("50.00"),
        )
        self.add_invoice(
            customer.id, processed_order.order_id, Decimal("80.00"),
            "OVERDUE", Decimal("30.00"),
        )
        self.add_invoice(
            customer.id, processed_order.order_id, Decimal("20.00"), "OPEN"
        )
        # Fully paid and cancelled invoices do not contribute to receivables.
        self.add_invoice(
            customer.id, processed_order.order_id, Decimal("100.00"),
            "PAID", Decimal("100.00"),
        )
        self.add_invoice(
            customer.id, processed_order.order_id, Decimal("90.00"),
            "CANCELLED",
        )

        # These order states do not contribute any uninvoiced exposure.
        for status in ("BLOCKED", "CLOSED", "CANCELLED"):
            self.add_order(customer.id, Decimal("500.00"), status)

        result = calculate_credit_exposure(customer.id, self.db)

        self.assertEqual(result.customer_id, customer.id)
        self.assertEqual(result.credit_limit, Decimal("1000.00"))
        self.assertEqual(result.outstanding_receivables, Decimal("220.00"))
        self.assertEqual(result.uninvoiced_order_exposure, Decimal("500.00"))
        self.assertEqual(result.total_credit_exposure, Decimal("720.00"))
        self.assertEqual(result.available_credit, Decimal("280.00"))
        for amount in (
            result.credit_limit,
            result.outstanding_receivables,
            result.uninvoiced_order_exposure,
            result.total_credit_exposure,
            result.available_credit,
        ):
            self.assertIsInstance(amount, Decimal)

    def test_customer_without_financial_records_has_full_available_credit(self):
        customer = self.add_customer(Decimal("750.25"))

        result = calculate_credit_exposure(customer.id, self.db)

        self.assertEqual(result.outstanding_receivables, Decimal("0"))
        self.assertEqual(result.uninvoiced_order_exposure, Decimal("0"))
        self.assertEqual(result.total_credit_exposure, Decimal("0"))
        self.assertEqual(result.available_credit, Decimal("750.25"))

    def test_cancelled_invoice_does_not_reduce_uninvoiced_order_exposure(self):
        customer = self.add_customer()
        order = self.add_order(customer.id, Decimal("1000.00"), "PROCESSED")
        self.add_invoice(customer.id, order.order_id, Decimal("300.00"), "OPEN")
        self.add_invoice(customer.id, order.order_id, Decimal("200.00"), "CANCELLED")

        result = calculate_credit_exposure(customer.id, self.db)

        self.assertEqual(result.uninvoiced_order_exposure, Decimal("700.00"))

    def test_missing_customer_raises_a_clear_domain_error(self):
        with self.assertRaisesRegex(CustomerNotFoundError, "Customer 987654 was not found"):
            calculate_credit_exposure(987654, self.db)

    def test_open_order_does_not_create_approval_or_audit(self):
        customer = self.add_customer(Decimal("1000.00"))

        order = create_sales_orders(SalesOrderCreate(
            customer_id=customer.id,
            order_date=date.today(),
            order_amount=Decimal("500.00"),
        ), self.db)

        self.assertEqual(order.order_status, "OPEN")
        self.assertEqual(self.db.query(CreditApprovalRequestDB).filter_by(
            order_id=order.order_id
        ).count(), 0)
        self.assertEqual(self.db.query(CreditApprovalAuditDB).count(), 0)

    def test_blocked_order_creates_request_and_initial_audit(self):
        customer = self.add_customer(Decimal("100.00"))
        self.add_order(customer.id, Decimal("90.00"), "OPEN")

        order = create_sales_orders(SalesOrderCreate(
            customer_id=customer.id,
            order_date=date.today(),
            order_amount=Decimal("20.00"),
        ), self.db)

        self.assertEqual(order.order_status, "BLOCKED")
        requests = self.db.query(CreditApprovalRequestDB).filter_by(
            order_id=order.order_id
        ).all()
        self.assertEqual(len(requests), 1)
        approval = requests[0]
        self.assertEqual(approval.customer_id, customer.id)
        self.assertEqual(approval.requested_amount, Decimal("20.00"))
        self.assertEqual(approval.existing_exposure, Decimal("90.00"))
        self.assertEqual(approval.projected_exposure, Decimal("110.00"))
        self.assertEqual(approval.approval_status, CreditApprovalStatus.pending.value)
        self.assertIsNotNone(approval.requested_at)

        audits = self.db.query(CreditApprovalAuditDB).filter_by(
            approval_id=approval.approval_id
        ).all()
        self.assertEqual(len(audits), 1)
        audit = audits[0]
        self.assertEqual(audit.action, "REQUEST_CREATED")
        self.assertIsNone(audit.previous_status)
        self.assertEqual(audit.new_status, CreditApprovalStatus.pending.value)
        self.assertIsNone(audit.performed_by)
        self.assertIn("exceeds customer credit limit", audit.reason)
        self.assertIsNotNone(audit.occurred_at)

    def test_approval_creation_failures_roll_back_order_and_related_rows(self):
        for failing_model in (CreditApprovalRequestDB, CreditApprovalAuditDB):
            with self.subTest(failing_model=failing_model.__name__):
                customer = self.add_customer(Decimal("0.00"))

                def fail_before_flush(session, flush_context, instances):
                    candidates = session.new | session.dirty
                    if any(isinstance(item, failing_model) for item in candidates):
                        raise RuntimeError(f"forced {failing_model.__name__} failure")

                event.listen(self.db, "before_flush", fail_before_flush)
                try:
                    with self.assertRaisesRegex(RuntimeError, "failure"):
                        create_sales_orders(SalesOrderCreate(
                            customer_id=customer.id,
                            order_date=date.today(),
                            order_amount=Decimal("50.00"),
                        ), self.db)
                finally:
                    event.remove(self.db, "before_flush", fail_before_flush)

                self.assertEqual(self.db.query(SalesOrderDB).filter_by(
                    customer_id=customer.id
                ).count(), 0)
                self.assertEqual(self.db.query(CreditApprovalRequestDB).filter_by(
                    customer_id=customer.id
                ).count(), 0)
                self.assertEqual(self.db.query(CreditApprovalAuditDB).count(), 0)

    def test_credit_approval_models_serialize_to_response_schemas(self):
        customer = self.add_customer()
        order = self.add_order(customer.id, Decimal("500.00"), "BLOCKED")
        requested_at = datetime(2026, 11, 21, 12, 0, 0)
        approval = CreditApprovalRequestDB(
            order_id=order.order_id,
            customer_id=customer.id,
            requested_amount=Decimal("500.00"),
            existing_exposure=Decimal("800.25"),
            projected_exposure=Decimal("1300.25"),
            requested_at=requested_at,
        )
        self.db.add(approval)
        self.db.flush()

        approval_response = CreditApprovalRequestResponse.model_validate(approval)
        self.assertEqual(approval_response.approval_status, CreditApprovalStatus.pending)
        self.assertEqual(approval_response.requested_amount, Decimal("500.00"))
        self.assertEqual(approval_response.projected_exposure, Decimal("1300.25"))
        self.assertIsInstance(approval_response.requested_amount, Decimal)

        audit = CreditApprovalAuditDB(
            approval_id=approval.approval_id,
            action="REQUESTED",
            previous_status=None,
            new_status=CreditApprovalStatus.pending.value,
            performed_by=None,
            reason=None,
            occurred_at=requested_at,
        )
        self.db.add(audit)
        self.db.flush()

        audit_response = CreditApprovalAuditResponse.model_validate(audit)
        self.assertEqual(audit_response.approval_id, approval.approval_id)
        self.assertIsNone(audit_response.previous_status)
        self.assertEqual(audit_response.new_status, CreditApprovalStatus.pending)

    def test_only_one_credit_approval_request_is_allowed_per_order(self):
        from sqlalchemy.exc import IntegrityError

        customer = self.add_customer()
        order = self.add_order(customer.id, Decimal("500.00"), "BLOCKED")
        for _ in range(2):
            self.db.add(CreditApprovalRequestDB(
                order_id=order.order_id,
                customer_id=customer.id,
                requested_amount=Decimal("500.00"),
                existing_exposure=Decimal("800.00"),
                projected_exposure=Decimal("1300.00"),
                requested_at=datetime(2026, 11, 21, 12, 0, 0),
            ))
            if _ == 0:
                self.db.flush()

        with self.assertRaises(IntegrityError):
            self.db.flush()
        self.db.rollback()

    def test_approval_processes_order_and_records_audit(self):
        customer = self.add_customer(Decimal("100.00"))
        order, approval = self.add_credit_approval(customer.id)

        result = approve_credit_request(
            approval.approval_id, self.decision_request(), self.db
        )

        self.assertEqual(result.approval_status, "APPROVED")
        self.assertEqual(result.reviewed_by, "finance-reviewer")
        self.assertEqual(result.decision_reason, "Reviewed supporting documents")
        self.assertIsNotNone(result.reviewed_at)
        self.assertEqual(self.db.get(SalesOrderDB, order.order_id).order_status, "PROCESSED")
        audit = self.db.query(CreditApprovalAuditDB).filter_by(
            approval_id=approval.approval_id
        ).one()
        self.assertEqual(audit.action, "APPROVED")
        self.assertEqual(audit.previous_status, "PENDING")
        self.assertEqual(audit.new_status, "APPROVED")
        self.assertEqual(audit.performed_by, "finance-reviewer")
        self.assertEqual(audit.reason, "Reviewed supporting documents")

    def test_rejection_cancels_order_and_records_audit(self):
        customer = self.add_customer(Decimal("100.00"))
        order, approval = self.add_credit_approval(customer.id)

        result = reject_credit_request(
            approval.approval_id,
            self.decision_request(reason="Insufficient documentation"),
            self.db,
        )

        self.assertEqual(result.approval_status, "REJECTED")
        self.assertEqual(self.db.get(SalesOrderDB, order.order_id).order_status, "CANCELLED")
        audit = self.db.query(CreditApprovalAuditDB).filter_by(
            approval_id=approval.approval_id
        ).one()
        self.assertEqual(audit.action, "REJECTED")
        self.assertEqual(audit.previous_status, "PENDING")
        self.assertEqual(audit.new_status, "REJECTED")

    def test_missing_already_reviewed_and_non_blocked_requests_are_rejected(self):
        from fastapi import HTTPException

        customer = self.add_customer()
        order, approval = self.add_credit_approval(customer.id)
        request = self.decision_request()

        with self.assertRaises(HTTPException) as missing:
            approve_credit_request(987654, request, self.db)
        self.assertEqual(missing.exception.status_code, 404)

        order.order_status = "OPEN"
        self.db.flush()
        with self.assertRaises(HTTPException) as mismatch:
            approve_credit_request(approval.approval_id, request, self.db)
        self.assertEqual(mismatch.exception.status_code, 409)

        order.order_status = "BLOCKED"
        approval.approval_status = "APPROVED"
        self.db.flush()
        with self.assertRaises(HTTPException) as duplicate:
            reject_credit_request(approval.approval_id, request, self.db)
        self.assertEqual(duplicate.exception.status_code, 409)

    def test_stale_order_customer_or_amount_cannot_be_reviewed(self):
        from fastapi import HTTPException

        customer = self.add_customer()
        other_customer = self.add_customer()
        order, approval = self.add_credit_approval(customer.id)
        request = self.decision_request()

        order.order_amount += Decimal("1.00")
        self.db.flush()
        with self.assertRaises(HTTPException) as amount_error:
            approve_credit_request(approval.approval_id, request, self.db)
        self.assertEqual(amount_error.exception.status_code, 409)

        order.order_amount = approval.requested_amount
        order.customer_id = other_customer.id
        self.db.flush()
        with self.assertRaises(HTTPException) as customer_error:
            approve_credit_request(approval.approval_id, request, self.db)
        self.assertEqual(customer_error.exception.status_code, 409)

    def test_decision_request_rejects_empty_or_whitespace_fields(self):
        from pydantic import ValidationError

        for payload in (
            {"reviewed_by": "", "decision_reason": "reason"},
            {"reviewed_by": "   ", "decision_reason": "reason"},
            {"reviewed_by": "reviewer", "decision_reason": "  "},
        ):
            with self.subTest(payload=payload):
                with self.assertRaises(ValidationError):
                    CreditApprovalDecisionRequest(**payload)

    def test_audit_failure_rolls_back_approval_and_order_changes(self):
        customer = self.add_customer(Decimal("0.00"))
        order, approval = self.add_credit_approval(customer.id)
        self.db.commit()

        def fail_audit_flush(session, flush_context, instances):
            if any(isinstance(item, CreditApprovalAuditDB) for item in session.new):
                raise RuntimeError("forced audit insertion failure")

        event.listen(self.db, "before_flush", fail_audit_flush)
        try:
            with self.assertRaisesRegex(RuntimeError, "audit insertion failure"):
                approve_credit_request(approval.approval_id, self.decision_request(), self.db)
        finally:
            event.remove(self.db, "before_flush", fail_audit_flush)

        self.db.expire_all()
        self.assertEqual(self.db.get(CreditApprovalRequestDB, approval.approval_id).approval_status, "PENDING")
        self.assertEqual(self.db.get(SalesOrderDB, order.order_id).order_status, "BLOCKED")
        self.assertEqual(self.db.query(CreditApprovalAuditDB).filter_by(
            approval_id=approval.approval_id
        ).count(), 0)

    def test_approval_list_returns_all_requests_newest_first(self):
        customer = self.add_customer()
        requested_at_values = [
            datetime(2026, 3, 2, 10),
            datetime(2026, 3, 4, 10),
            datetime(2026, 3, 3, 10),
        ]
        approvals = [
            self.add_credit_approval(customer.id, requested_at=requested_at)[1]
            for requested_at in requested_at_values
        ]

        results = list_credit_approval_requests(None, 0, 20, self.db)
        self.assertEqual(
            [item.approval_id for item in results],
            [approvals[1].approval_id, approvals[2].approval_id, approvals[0].approval_id],
        )
        self.assertTrue(all(item.approval_status == "PENDING" for item in results))
        self.assertIsInstance(
            CreditApprovalRequestResponse.model_validate(results[0]),
            CreditApprovalRequestResponse,
        )

    def test_approval_list_filters_each_valid_status(self):
        customer = self.add_customer()
        statuses = ("PENDING", "APPROVED", "REJECTED")
        approvals = {
            status: self.add_credit_approval(customer.id, status=status)[1]
            for status in statuses
        }

        for status, approval in approvals.items():
            with self.subTest(status=status):
                response = list_credit_approval_requests(
                    CreditApprovalStatus(status), 0, 20, self.db
                )
                self.assertEqual([item.approval_id for item in response], [approval.approval_id])

    def test_approval_list_status_schema_documents_422_for_invalid_values(self):
        with self.assertRaises(ValueError):
            CreditApprovalStatus("IN_REVIEW")
        operation = app.openapi()["paths"]["/credit-approvals/"]["get"]
        status_parameter = next(
            parameter for parameter in operation["parameters"]
            if parameter["name"] == "approval_status"
        )
        self.assertEqual(
            status_parameter["schema"]["anyOf"][0]["$ref"],
            "#/components/schemas/CreditApprovalStatus",
        )
        self.assertEqual(
            app.openapi()["components"]["schemas"]["CreditApprovalStatus"]["enum"],
            ["PENDING", "APPROVED", "REJECTED"],
        )
        self.assertIn("422", operation["responses"])

    def test_approval_list_pagination_and_bounds(self):
        customer = self.add_customer()
        approvals = [
            self.add_credit_approval(
                customer.id,
                requested_at=datetime(2026, 5, 1, hour),
            )[1]
            for hour in range(5)
        ]

        page = list_credit_approval_requests(None, 1, 2, self.db)
        ordered_ids = [approval.approval_id for approval in reversed(approvals)]
        self.assertEqual(
            [item.approval_id for item in page], ordered_ids[1:3]
        )
        query_parameters = {
            parameter["name"]: parameter["schema"]
            for parameter in app.openapi()["paths"]["/credit-approvals/"]["get"]["parameters"]
        }
        self.assertEqual(query_parameters["skip"]["minimum"], 0)
        self.assertEqual(query_parameters["limit"]["minimum"], 1)
        self.assertEqual(query_parameters["limit"]["maximum"], 100)

    def test_approval_detail_includes_related_summaries_and_chronological_audit(self):
        customer = self.add_customer()
        order, approval = self.add_credit_approval(customer.id)
        first = self.add_approval_audit(
            approval.approval_id, "REQUEST_CREATED", datetime(2026, 6, 1, 9)
        )
        final = self.add_approval_audit(
            approval.approval_id,
            "APPROVED",
            datetime(2026, 6, 1, 11),
            previous_status="PENDING",
            new_status="APPROVED",
        )
        middle = self.add_approval_audit(
            approval.approval_id,
            "REVIEW_STARTED",
            datetime(2026, 6, 1, 10),
            previous_status="PENDING",
            new_status="PENDING",
        )

        detail = get_credit_approval_request(approval.approval_id, self.db)
        self.assertEqual(detail.approval_id, approval.approval_id)
        self.assertEqual(detail.sales_order.order_id, order.order_id)
        self.assertEqual(detail.sales_order.order_amount, Decimal("1500.00"))
        self.assertEqual(detail.customer.id, customer.id)
        self.assertEqual(detail.customer.name, customer.name)
        self.assertEqual(detail.customer.email, customer.email)
        self.assertEqual(
            [audit.audit_id for audit in detail.audit_history],
            [first.audit_id, middle.audit_id, final.audit_id],
        )

    def test_approval_detail_missing_is_404_and_reads_do_not_modify_records(self):
        customer = self.add_customer()
        order, approval = self.add_credit_approval(customer.id)
        audit = self.add_approval_audit(
            approval.approval_id, "REQUEST_CREATED", datetime(2026, 7, 1, 9)
        )
        original_status = approval.approval_status
        original_order_status = order.order_status
        original_audit_count = self.db.query(CreditApprovalAuditDB).filter_by(
            approval_id=approval.approval_id
        ).count()

        detail = get_credit_approval_request(approval.approval_id, self.db)
        listing = list_credit_approval_requests(None, 0, 20, self.db)
        self.assertTrue(any(item.approval_id == approval.approval_id for item in listing))
        from fastapi import HTTPException

        with self.assertRaises(HTTPException) as missing:
            get_credit_approval_request(987654, self.db)
        self.assertEqual(missing.exception.status_code, 404)
        self.assertEqual(approval.approval_status, original_status)
        self.assertEqual(order.order_status, original_order_status)
        self.assertEqual(audit.audit_id, detail.audit_history[0].audit_id)
        self.assertEqual(
            self.db.query(CreditApprovalAuditDB).filter_by(
                approval_id=approval.approval_id
            ).count(),
            original_audit_count,
        )

    def test_credit_approval_migration_downgrade_removes_only_new_tables(self):
        import os
        import tempfile

        from alembic import command
        from alembic.config import Config
        from sqlalchemy import create_engine, inspect

        repo_root = os.path.dirname(os.path.dirname(__file__))
        migration_dir = tempfile.TemporaryDirectory(dir=os.path.dirname(__file__))
        database_url = "sqlite:///" + os.path.join(
            migration_dir.name, "approval-migration.sqlite"
        ).replace("\\", "/")
        previous_url = os.environ.get("DATABASE_URL")
        migration_engine = None
        try:
            os.environ["DATABASE_URL"] = database_url
            config = Config(os.path.join(repo_root, "alembic.ini"))
            command.upgrade(config, "0003_credit_approvals")
            migration_engine = create_engine(database_url)
            tables_before = set(inspect(migration_engine).get_table_names())
            self.assertIn("CreditApprovalRequests", tables_before)
            self.assertIn("CreditApprovalAudits", tables_before)

            command.downgrade(config, "0002_o2c_workflows")
            tables_after = set(inspect(migration_engine).get_table_names())
            self.assertEqual(
                tables_before - tables_after,
                {"CreditApprovalRequests", "CreditApprovalAudits"},
            )
            self.assertIn("Salesorders", tables_after)
        finally:
            if migration_engine is not None:
                migration_engine.dispose()
            if previous_url is None:
                os.environ.pop("DATABASE_URL", None)
            else:
                os.environ["DATABASE_URL"] = previous_url
            migration_dir.cleanup()


if __name__ == "__main__":
    unittest.main()
