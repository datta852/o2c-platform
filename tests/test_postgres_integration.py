"""Integration tests against the dedicated, Alembic-managed PostgreSQL test DB."""

import os
import unittest
from datetime import date, timedelta
from decimal import Decimal
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, make_url, text
from sqlalchemy.orm import sessionmaker

from database import (
    CreditApprovalAuditDB,
    CreditApprovalRequestDB,
    SalesOrderDB,
    get_db,
)
from main import app


class PostgreSQLAPITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        database_url = os.getenv("O2C_TEST_DATABASE_URL")
        if not database_url:
            raise RuntimeError(
                "PostgreSQL integration tests require O2C_TEST_DATABASE_URL to be set"
            )

        try:
            parsed_url = make_url(database_url)
        except Exception as exc:
            raise RuntimeError("O2C_TEST_DATABASE_URL is not a valid SQLAlchemy URL") from exc

        if parsed_url.get_backend_name() != "postgresql":
            raise RuntimeError(
                "O2C_TEST_DATABASE_URL must use a PostgreSQL backend; refusing to connect"
            )
        if parsed_url.database != "o2c_platform_test":
            raise RuntimeError(
                "O2C_TEST_DATABASE_URL must target exactly 'o2c_platform_test'; refusing to connect"
            )

        # Explicitly select Psycopg 3 regardless of whether the supplied URL
        # uses SQLAlchemy's generic postgresql:// form or a driver-qualified URL.
        test_url = parsed_url.set(drivername="postgresql+psycopg")
        cls.engine = create_engine(test_url)

    @classmethod
    def tearDownClass(cls):
        engine = getattr(cls, "engine", None)
        if engine is not None:
            engine.dispose()

    def setUp(self):
        self.connection = self.engine.connect()
        self.outer_transaction = self.connection.begin()
        self.Session = sessionmaker(
            bind=self.connection,
            expire_on_commit=False,
            join_transaction_mode="create_savepoint",
        )

        def override_get_db():
            session = self.Session()
            try:
                yield session
            finally:
                session.close()

        app.dependency_overrides[get_db] = override_get_db
        configured_api_key = os.getenv("O2C_API_KEY")
        headers = {"X-API-Key": configured_api_key} if configured_api_key else {}
        self.client = TestClient(app, headers=headers)

    def tearDown(self):
        try:
            self.client.close()
        finally:
            try:
                app.dependency_overrides.pop(get_db, None)
            finally:
                try:
                    if self.outer_transaction.is_active:
                        self.outer_transaction.rollback()
                finally:
                    self.connection.close()

    @staticmethod
    def new_customer_payload(credit_limit="25000.00"):
        suffix = uuid4().hex
        return {
            "name": f"PostgreSQL Integration {suffix}",
            "country": "IN",
            "email": f"o2c-integration-{suffix}@example.test",
            "credit_limit": str(credit_limit),
            "payment_terms": "Net_30",
        }

    def create_customer(self, credit_limit="25000.00"):
        response = self.client.post(
            "/customers/", json=self.new_customer_payload(credit_limit)
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def create_order(self, customer_id, amount, requested_status=None):
        payload = {
            "customer_id": customer_id,
            "order_date": date.today().isoformat(),
            "order_amount": str(amount),
        }
        if requested_status is not None:
            payload["order_status"] = requested_status
        response = self.client.post("/orders/", json=payload)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def update_order_status(self, order, status):
        response = self.client.put(
            f"/orders/{order['order_id']}",
            json={
                "customer_id": order["customer_id"],
                "order_date": order["order_date"],
                "order_amount": str(order["order_amount"]),
                "order_status": status,
            },
        )
        return response

    def create_invoice(self, customer_id, amount):
        order = self.create_order(customer_id, amount)
        processed = self.update_order_status(order, "PROCESSED")
        self.assertEqual(processed.status_code, 200, processed.text)
        return self.create_invoice_for_order(customer_id, order["order_id"], amount)

    def create_invoice_for_order(self, customer_id, order_id, amount):
        today = date.today()
        invoice_number = f"PG-INT-{uuid4().hex}"
        invoice_response = self.client.post(
            "/invoices/",
            json={
                "customer_id": customer_id,
                "invoice_number": invoice_number,
                "sales_order_id": order_id,
                "invoice_date": today.isoformat(),
                "due_date": (today + timedelta(days=30)).isoformat(),
                "invoice_amount": str(amount),
                "invoice_status": "OPEN",
            },
        )
        self.assertEqual(invoice_response.status_code, 200, invoice_response.text)
        return invoice_response.json()

    def create_payment(self, customer_id, amount, status="COMPLETED"):
        payment_reference = f"PG-INT-{uuid4().hex}"
        response = self.client.post(
            "/payments/",
            json={
                "payment_reference": payment_reference,
                "customer_id": customer_id,
                "payment_date": date.today().isoformat(),
                "payment_amount": str(amount),
                "payment_method": "BANK_TRANSFER",
                "payment_status": status,
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def allocate(self, payment_id, invoice_id, amount):
        return self.client.post(
            "/payment_allocations/",
            json={
                "payment_id": payment_id,
                "invoice_id": invoice_id,
                "allocated_amount": str(amount),
            },
        )

    def test_customer_can_be_created_and_retrieved_via_api(self):
        payload = self.new_customer_payload()

        created = self.client.post("/customers/", json=payload)
        self.assertEqual(created.status_code, 200, created.text)
        customer_id = created.json()["id"]
        self.assertEqual(created.json()["email"], payload["email"])

        retrieved = self.client.get(f"/customers/{customer_id}")
        self.assertEqual(retrieved.status_code, 200, retrieved.text)
        self.assertEqual(retrieved.json()["id"], customer_id)
        self.assertEqual(retrieved.json()["name"], payload["name"])

    def test_customer_order_invoice_workflow_via_api(self):
        customer_payload = self.new_customer_payload()
        customer_response = self.client.post("/customers/", json=customer_payload)
        self.assertEqual(customer_response.status_code, 200, customer_response.text)
        customer_id = customer_response.json()["id"]

        order_amount = Decimal("1845.50")
        order_date = date.today()
        order_response = self.client.post(
            "/orders/",
            json={
                "customer_id": customer_id,
                "order_date": order_date.isoformat(),
                "order_amount": str(order_amount),
                "order_status": "PROCESSED",
            },
        )
        self.assertEqual(order_response.status_code, 200, order_response.text)
        order_id = order_response.json()["order_id"]
        self.assertEqual(order_response.json()["order_status"], "OPEN")

        processed_order = self.client.put(
            f"/orders/{order_id}",
            json={
                "customer_id": customer_id,
                "order_date": order_date.isoformat(),
                "order_amount": str(order_amount),
                "order_status": "PROCESSED",
            },
        )
        self.assertEqual(processed_order.status_code, 200, processed_order.text)

        retrieved_order = self.client.get(f"/orders/{order_id}")
        self.assertEqual(retrieved_order.status_code, 200, retrieved_order.text)
        self.assertEqual(retrieved_order.json()["order_id"], order_id)
        self.assertEqual(retrieved_order.json()["customer_id"], customer_id)
        self.assertEqual(Decimal(retrieved_order.json()["order_amount"]), order_amount)

        invoice_amount = Decimal("1250.50")
        invoice_date = date.today()
        invoice_number = f"PG-INT-{uuid4().hex}"
        invoice_response = self.client.post(
            "/invoices/",
            json={
                "customer_id": customer_id,
                "invoice_number": invoice_number,
                "sales_order_id": order_id,
                "invoice_date": invoice_date.isoformat(),
                "due_date": (invoice_date + timedelta(days=30)).isoformat(),
                "invoice_amount": str(invoice_amount),
                "invoice_status": "OPEN",
            },
        )
        self.assertEqual(invoice_response.status_code, 200, invoice_response.text)
        invoice_id = invoice_response.json()["invoice_id"]

        retrieved_invoice = self.client.get(f"/invoices/{invoice_id}")
        self.assertEqual(retrieved_invoice.status_code, 200, retrieved_invoice.text)
        invoice_data = retrieved_invoice.json()
        self.assertEqual(invoice_data["customer_id"], customer_id)
        self.assertEqual(invoice_data["sales_order_id"], order_id)
        self.assertEqual(invoice_data["invoice_number"], invoice_number)
        self.assertEqual(Decimal(invoice_data["invoice_amount"]), invoice_amount)
        self.assertEqual(invoice_data["invoice_status"], "OPEN")

    def test_order_below_credit_limit_is_created_open(self):
        customer = self.create_customer(Decimal("1000.00"))

        order = self.create_order(customer["id"], Decimal("500.00"))

        self.assertEqual(order["order_status"], "OPEN")

    def test_order_at_credit_limit_is_created_open(self):
        customer = self.create_customer(Decimal("1000.00"))

        order = self.create_order(customer["id"], Decimal("1000.00"))

        self.assertEqual(order["order_status"], "OPEN")

    def test_order_over_credit_limit_is_created_blocked(self):
        customer = self.create_customer(Decimal("1000.00"))
        self.create_order(customer["id"], Decimal("1000.00"))

        order = self.create_order(customer["id"], Decimal("0.01"))

        self.assertEqual(order["order_status"], "BLOCKED")

    def test_blocked_order_automatically_creates_approval_request_and_audit(self):
        customer = self.create_customer(Decimal("100.00"))
        self.create_order(customer["id"], Decimal("90.00"))

        order = self.create_order(customer["id"], Decimal("20.00"))

        self.assertEqual(order["order_status"], "BLOCKED")
        with self.Session() as db:
            requests = db.query(CreditApprovalRequestDB).filter_by(
                order_id=order["order_id"]
            ).all()
            self.assertEqual(len(requests), 1)
            approval = requests[0]
            self.assertEqual(approval.customer_id, customer["id"])
            self.assertEqual(approval.requested_amount, Decimal("20.00"))
            self.assertEqual(approval.existing_exposure, Decimal("90.00"))
            self.assertEqual(approval.projected_exposure, Decimal("110.00"))
            self.assertEqual(approval.approval_status, "PENDING")
            self.assertIsNotNone(approval.requested_at)

            audits = db.query(CreditApprovalAuditDB).filter_by(
                approval_id=approval.approval_id
            ).all()
            self.assertEqual(len(audits), 1)
            audit = audits[0]
            self.assertEqual(audit.action, "REQUEST_CREATED")
            self.assertIsNone(audit.previous_status)
            self.assertEqual(audit.new_status, "PENDING")
            self.assertIsNone(audit.performed_by)
            self.assertIn("exceeds customer credit limit", audit.reason)
            self.assertIsNotNone(audit.occurred_at)

    def test_open_order_does_not_create_credit_approval_records(self):
        customer = self.create_customer(Decimal("1000.00"))

        order = self.create_order(customer["id"], Decimal("500.00"))

        self.assertEqual(order["order_status"], "OPEN")
        with self.Session() as db:
            self.assertEqual(db.query(CreditApprovalRequestDB).filter_by(
                order_id=order["order_id"]
            ).count(), 0)
            self.assertEqual(
                db.query(CreditApprovalAuditDB)
                .join(CreditApprovalRequestDB)
                .filter(CreditApprovalRequestDB.order_id == order["order_id"])
                .count(),
                0,
            )

    def test_client_order_status_cannot_override_credit_decision(self):
        customer = self.create_customer(Decimal("100.00"))

        below_limit_order = self.create_order(
            customer["id"], Decimal("10.00"), requested_status="PROCESSED"
        )
        over_limit_order = self.create_order(
            customer["id"], Decimal("1000.00"), requested_status="OPEN"
        )

        self.assertEqual(below_limit_order["order_status"], "OPEN")
        self.assertEqual(over_limit_order["order_status"], "BLOCKED")

    def test_blocked_order_cannot_be_promoted_through_generic_update(self):
        customer = self.create_customer(Decimal("0.00"))
        blocked_order = self.create_order(customer["id"], Decimal("100.00"))
        self.assertEqual(blocked_order["order_status"], "BLOCKED")

        for status in ("OPEN", "AWAITING_APPROVAL", "PROCESSED"):
            with self.subTest(target_status=status):
                response = self.update_order_status(blocked_order, status)
                self.assertEqual(response.status_code, 409, response.text)
                self.assertIn("cannot be promoted", response.json()["detail"])

        current = self.client.get(f"/orders/{blocked_order['order_id']}")
        self.assertEqual(current.status_code, 200, current.text)
        self.assertEqual(current.json()["order_status"], "BLOCKED")

    def test_open_order_can_be_changed_to_processed(self):
        customer = self.create_customer(Decimal("100.00"))
        order = self.create_order(customer["id"], Decimal("80.00"))
        self.assertEqual(order["order_status"], "OPEN")

        response = self.update_order_status(order, "PROCESSED")

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["order_status"], "PROCESSED")

    def test_order_amount_increase_cannot_exceed_available_credit(self):
        customer = self.create_customer(Decimal("100.00"))
        order = self.create_order(customer["id"], Decimal("90.00"))
        request_payload = {
            "customer_id": customer["id"],
            "order_date": order["order_date"],
            "order_amount": "101.00",
            "order_status": "OPEN",
        }

        response = self.client.put(f"/orders/{order['order_id']}", json=request_payload)

        self.assertEqual(response.status_code, 409, response.text)
        self.assertIn("exceed the customer's credit limit", response.json()["detail"])
        current = self.client.get(f"/orders/{order['order_id']}")
        self.assertEqual(current.status_code, 200, current.text)
        self.assertEqual(Decimal(current.json()["order_amount"]), Decimal("90.00"))

    def test_customer_change_is_checked_against_target_customer_credit(self):
        source_customer = self.create_customer(Decimal("1000.00"))
        target_customer = self.create_customer(Decimal("100.00"))
        moving_order = self.create_order(source_customer["id"], Decimal("20.00"))
        self.create_order(target_customer["id"], Decimal("90.00"))
        request_payload = {
            "customer_id": target_customer["id"],
            "order_date": moving_order["order_date"],
            "order_amount": moving_order["order_amount"],
            "order_status": "OPEN",
        }

        response = self.client.put(
            f"/orders/{moving_order['order_id']}", json=request_payload
        )

        self.assertEqual(response.status_code, 409, response.text)
        self.assertIn("exceed the customer's credit limit", response.json()["detail"])

    def test_order_cannot_be_closed_with_uninvoiced_balance(self):
        customer = self.create_customer(Decimal("5000.00"))
        order = self.create_order(customer["id"], Decimal("1000.00"))
        processed = self.update_order_status(order, "PROCESSED")
        self.assertEqual(processed.status_code, 200, processed.text)

        invoice = self.create_invoice_for_order(
            customer["id"], order["order_id"], Decimal("1000.00")
        )
        cancelled_invoice = self.client.put(
            f"/invoices/{invoice['invoice_id']}",
            json={
                "customer_id": customer["id"],
                "invoice_number": invoice["invoice_number"],
                "sales_order_id": order["order_id"],
                "invoice_date": invoice["invoice_date"],
                "due_date": invoice["due_date"],
                "invoice_amount": invoice["invoice_amount"],
                "invoice_status": "CANCELLED",
            },
        )
        self.assertEqual(cancelled_invoice.status_code, 200, cancelled_invoice.text)

        closed = self.update_order_status(order, "CLOSED")

        self.assertEqual(closed.status_code, 409, closed.text)
        self.assertIn("until its full amount is invoiced", closed.json()["detail"])

    def test_fully_invoiced_order_can_be_closed(self):
        customer = self.create_customer(Decimal("5000.00"))
        order = self.create_order(customer["id"], Decimal("1000.00"))
        processed = self.update_order_status(order, "PROCESSED")
        self.assertEqual(processed.status_code, 200, processed.text)
        invoice = self.create_invoice_for_order(
            customer["id"], order["order_id"], Decimal("1000.00")
        )
        self.assertEqual(invoice["invoice_amount"], "1000.00")

        closed = self.update_order_status(order, "CLOSED")

        self.assertEqual(closed.status_code, 200, closed.text)
        self.assertEqual(closed.json()["order_status"], "CLOSED")

    def test_payment_can_be_created_and_retrieved_via_api(self):
        customer = self.create_customer()
        payment_amount = Decimal("725.40")
        payment = self.create_payment(customer["id"], payment_amount)

        retrieved = self.client.get(f"/payments/{payment['payment_id']}")
        self.assertEqual(retrieved.status_code, 200, retrieved.text)
        payment_data = retrieved.json()
        self.assertEqual(payment_data["payment_id"], payment["payment_id"])
        self.assertEqual(payment_data["payment_reference"], payment["payment_reference"])
        self.assertEqual(payment_data["customer_id"], customer["id"])
        self.assertEqual(Decimal(payment_data["payment_amount"]), payment_amount)
        self.assertEqual(payment_data["payment_status"], "COMPLETED")

    def test_manual_allocations_update_invoice_from_partial_to_paid(self):
        customer = self.create_customer()
        invoice_amount = Decimal("100.00")
        invoice = self.create_invoice(customer["id"], invoice_amount)

        first_payment = self.create_payment(customer["id"], Decimal("40.00"))
        first_allocation = self.allocate(
            first_payment["payment_id"], invoice["invoice_id"], Decimal("40.00")
        )
        self.assertEqual(first_allocation.status_code, 200, first_allocation.text)
        allocation_id = first_allocation.json()["allocation_id"]

        retrieved_allocation = self.client.get(f"/payment_allocations/{allocation_id}")
        self.assertEqual(retrieved_allocation.status_code, 200, retrieved_allocation.text)
        allocation_data = retrieved_allocation.json()
        self.assertEqual(allocation_data["payment_id"], first_payment["payment_id"])
        self.assertEqual(allocation_data["invoice_id"], invoice["invoice_id"])
        self.assertEqual(Decimal(allocation_data["allocated_amount"]), Decimal("40.00"))

        partial_invoice = self.client.get(f"/invoices/{invoice['invoice_id']}")
        self.assertEqual(partial_invoice.status_code, 200, partial_invoice.text)
        self.assertEqual(partial_invoice.json()["invoice_status"], "PARTIALLY_PAID")

        second_payment = self.create_payment(customer["id"], Decimal("60.00"))
        second_allocation = self.allocate(
            second_payment["payment_id"], invoice["invoice_id"], Decimal("60.00")
        )
        self.assertEqual(second_allocation.status_code, 200, second_allocation.text)

        paid_invoice = self.client.get(f"/invoices/{invoice['invoice_id']}")
        self.assertEqual(paid_invoice.status_code, 200, paid_invoice.text)
        self.assertEqual(paid_invoice.json()["invoice_status"], "PAID")

    def test_pending_and_failed_payments_cannot_be_allocated(self):
        customer = self.create_customer()
        invoice = self.create_invoice(customer["id"], Decimal("100.00"))

        for status in ("PENDING", "FAILED"):
            with self.subTest(payment_status=status):
                payment = self.create_payment(customer["id"], Decimal("25.00"), status)
                response = self.allocate(
                    payment["payment_id"], invoice["invoice_id"], Decimal("10.00")
                )
                self.assertEqual(response.status_code, 400, response.text)
                self.assertIn("Only completed payments can be allocated", response.json()["detail"])

    def test_allocation_cannot_exceed_payment_remaining_amount(self):
        customer = self.create_customer()
        first_invoice = self.create_invoice(customer["id"], Decimal("80.00"))
        target_invoice = self.create_invoice(customer["id"], Decimal("100.00"))
        payment = self.create_payment(customer["id"], Decimal("100.00"))

        existing_allocation = self.allocate(
            payment["payment_id"], first_invoice["invoice_id"], Decimal("80.00")
        )
        self.assertEqual(existing_allocation.status_code, 200, existing_allocation.text)

        response = self.allocate(
            payment["payment_id"], target_invoice["invoice_id"], Decimal("30.00")
        )
        self.assertEqual(response.status_code, 400, response.text)
        self.assertIn("exceeds the remaining payment amount", response.json()["detail"])

    def test_allocation_cannot_exceed_invoice_outstanding_balance(self):
        customer = self.create_customer()
        invoice = self.create_invoice(customer["id"], Decimal("100.00"))
        first_payment = self.create_payment(customer["id"], Decimal("75.00"))
        existing_allocation = self.allocate(
            first_payment["payment_id"], invoice["invoice_id"], Decimal("75.00")
        )
        self.assertEqual(existing_allocation.status_code, 200, existing_allocation.text)
        second_payment = self.create_payment(customer["id"], Decimal("100.00"))

        response = self.allocate(
            second_payment["payment_id"], invoice["invoice_id"], Decimal("30.00")
        )
        self.assertEqual(response.status_code, 400, response.text)
        self.assertIn("outstanding balance of the invoice", response.json()["detail"])

    def test_payment_cannot_be_allocated_to_another_customers_invoice(self):
        payment_customer = self.create_customer()
        invoice_customer = self.create_customer()
        invoice = self.create_invoice(invoice_customer["id"], Decimal("100.00"))
        payment = self.create_payment(payment_customer["id"], Decimal("50.00"))

        response = self.allocate(payment["payment_id"], invoice["invoice_id"], Decimal("10.00"))
        self.assertEqual(response.status_code, 400, response.text)
        self.assertEqual(
            response.json()["detail"],
            "Payment and invoice belong to different customers",
        )

    def test_api_write_is_rolled_back_after_test(self):
        payload = self.new_customer_payload()
        response = self.client.post("/customers/", json=payload)
        self.assertEqual(response.status_code, 200, response.text)

        # This test explicitly demonstrates that even an endpoint db.commit()
        # only releases its savepoint; the outer transaction is still reversible.
        self.outer_transaction.rollback()
        self.assertFalse(self.outer_transaction.is_active)

        with self.engine.connect() as verification_connection:
            persisted_count = verification_connection.execute(
                text('SELECT COUNT(*) FROM "Customers" WHERE email = :email'),
                {"email": payload["email"]},
            ).scalar_one()
        self.assertEqual(persisted_count, 0)

    def create_blocked_order_and_approval(self):
        customer = self.create_customer("0.00")
        order = self.create_order(customer["id"], Decimal("125.00"))
        self.assertEqual(order["order_status"], "BLOCKED")
        with self.Session() as db:
            approval = db.query(CreditApprovalRequestDB).filter_by(
                order_id=order["order_id"]
            ).one()
            return customer, order, approval.approval_id

    def decision_payload(self, reviewed_by="pg-finance-reviewer", reason="Reviewed request"):
        return {"reviewed_by": reviewed_by, "decision_reason": reason}

    def test_credit_approval_api_approves_order_and_duplicate_review_conflicts(self):
        _, order, approval_id = self.create_blocked_order_and_approval()

        response = self.client.post(
            f"/credit-approvals/{approval_id}/approve",
            json={
                **self.decision_payload(),
                "approval_status": "REJECTED",
                "order_status": "CANCELLED",
                "customer_id": 999999,
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["approval_status"], "APPROVED")
        self.assertEqual(response.json()["reviewed_by"], "pg-finance-reviewer")
        self.assertIsNotNone(response.json()["reviewed_at"])

        order_response = self.client.get(f"/orders/{order['order_id']}")
        self.assertEqual(order_response.status_code, 200, order_response.text)
        self.assertEqual(order_response.json()["order_status"], "PROCESSED")
        duplicate = self.client.post(
            f"/credit-approvals/{approval_id}/reject",
            json=self.decision_payload(),
        )
        self.assertEqual(duplicate.status_code, 409, duplicate.text)

        with self.Session() as db:
            audits = db.query(CreditApprovalAuditDB).filter_by(
                approval_id=approval_id
            ).all()
            self.assertEqual(len(audits), 2)  # initial request plus decision
            decision_audit = next(audit for audit in audits if audit.action == "APPROVED")
            self.assertEqual(decision_audit.previous_status, "PENDING")
            self.assertEqual(decision_audit.new_status, "APPROVED")
            self.assertEqual(decision_audit.performed_by, "pg-finance-reviewer")

    def test_credit_approval_api_rejects_order_and_records_audit(self):
        _, order, approval_id = self.create_blocked_order_and_approval()

        response = self.client.post(
            f"/credit-approvals/{approval_id}/reject",
            json=self.decision_payload(reason="Credit terms declined"),
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["approval_status"], "REJECTED")
        rejected_order = self.client.get(f"/orders/{order['order_id']}")
        self.assertEqual(rejected_order.status_code, 200, rejected_order.text)
        self.assertEqual(rejected_order.json()["order_status"], "CANCELLED")

        with self.Session() as db:
            audit = db.query(CreditApprovalAuditDB).filter_by(
                approval_id=approval_id,
                action="REJECTED",
            ).one()
            self.assertEqual(audit.previous_status, "PENDING")
            self.assertEqual(audit.new_status, "REJECTED")
            self.assertEqual(audit.reason, "Credit terms declined")

    def test_credit_approval_audit_failure_rolls_back_decision(self):
        _, order, approval_id = self.create_blocked_order_and_approval()

        def reject_audit_insert(session, flush_context, instances):
            if any(isinstance(item, CreditApprovalAuditDB) for item in session.new):
                raise RuntimeError("forced PostgreSQL audit insertion failure")

        original_override = app.dependency_overrides[get_db]

        def failing_get_db():
            session = self.Session()
            event.listen(session, "before_flush", reject_audit_insert)
            try:
                yield session
            finally:
                event.remove(session, "before_flush", reject_audit_insert)
                session.close()

        app.dependency_overrides[get_db] = failing_get_db
        client = TestClient(app, raise_server_exceptions=False)
        try:
            response = client.post(
                f"/credit-approvals/{approval_id}/approve",
                json=self.decision_payload(),
            )
        finally:
            client.close()
            app.dependency_overrides[get_db] = original_override

        self.assertEqual(response.status_code, 500)
        with self.Session() as db:
            approval = db.query(CreditApprovalRequestDB).filter_by(
                approval_id=approval_id
            ).one()
            db_order = db.get(SalesOrderDB, order["order_id"])
            self.assertEqual(approval.approval_status, "PENDING")
            self.assertEqual(db_order.order_status, "BLOCKED")
            self.assertEqual(db.query(CreditApprovalAuditDB).filter_by(
                approval_id=approval_id,
                action="APPROVED",
            ).count(), 0)

    def test_credit_approval_reads_list_filter_detail_and_missing(self):
        customer, order, approval_id = self.create_blocked_order_and_approval()
        _, second_order, pending_approval_id = (
            self.create_blocked_order_and_approval()
        )

        decision = self.client.post(
            f"/credit-approvals/{approval_id}/approve",
            json=self.decision_payload(reason="Approved for read API coverage"),
        )
        self.assertEqual(decision.status_code, 200, decision.text)

        all_requests = self.client.get("/credit-approvals/")
        self.assertEqual(all_requests.status_code, 200, all_requests.text)
        listed_ids = [item["approval_id"] for item in all_requests.json()]
        self.assertIn(approval_id, listed_ids)
        self.assertIn(pending_approval_id, listed_ids)

        approved = self.client.get(
            "/credit-approvals/", params={"approval_status": "APPROVED"}
        )
        pending = self.client.get(
            "/credit-approvals/", params={"approval_status": "PENDING"}
        )
        invalid_status = self.client.get(
            "/credit-approvals/", params={"approval_status": "IN_REVIEW"}
        )
        invalid_limit = self.client.get(
            "/credit-approvals/", params={"limit": 101}
        )
        self.assertEqual(approved.status_code, 200, approved.text)
        self.assertEqual(pending.status_code, 200, pending.text)
        self.assertEqual(invalid_status.status_code, 422, invalid_status.text)
        self.assertEqual(invalid_limit.status_code, 422, invalid_limit.text)
        self.assertIn(approval_id, [item["approval_id"] for item in approved.json()])
        self.assertNotIn(approval_id, [item["approval_id"] for item in pending.json()])
        self.assertIn(
            pending_approval_id,
            [item["approval_id"] for item in pending.json()],
        )

        detail_response = self.client.get(f"/credit-approvals/{approval_id}")
        self.assertEqual(detail_response.status_code, 200, detail_response.text)
        detail = detail_response.json()
        self.assertEqual(detail["approval_status"], "APPROVED")
        self.assertEqual(detail["sales_order"]["order_id"], order["order_id"])
        self.assertEqual(detail["customer"]["id"], customer["id"])
        self.assertNotIn("credit_limit", detail["customer"])
        self.assertEqual(
            [audit["action"] for audit in detail["audit_history"]],
            ["REQUEST_CREATED", "APPROVED"],
        )
        self.assertEqual(detail["audit_history"][0]["new_status"], "PENDING")
        self.assertEqual(detail["audit_history"][1]["new_status"], "APPROVED")

        missing = self.client.get("/credit-approvals/987654321")
        self.assertEqual(missing.status_code, 404)

        with self.Session() as db:
            self.assertEqual(
                db.query(CreditApprovalRequestDB).filter_by(
                    approval_id=pending_approval_id
                ).one().approval_status,
                "PENDING",
            )
            self.assertEqual(
                db.get(SalesOrderDB, second_order["order_id"]).order_status,
                "BLOCKED",
            )
