"""Focused SQLite coverage for credit limit change persistence."""

import os
import tempfile
import unittest
from datetime import datetime
from decimal import Decimal

from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from database import (
    Base,
    CreditLimitChangeAuditDB,
    CreditLimitChangeRequestDB,
    CustomerDB,
)


class CreditLimitChangeModelTests(unittest.TestCase):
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
        self.customer = CustomerDB(
            name="Credit limit test", country="IN", email="credit-limit@example.test",
            credit_limit=Decimal("1000.00"), payment_terms="Net_30",
        )
        self.db.add(self.customer)
        self.db.flush()

    def tearDown(self):
        self.db.close()
        Base.metadata.drop_all(self.engine)

    def add_request(self, status="PENDING"):
        request = CreditLimitChangeRequestDB(
            customer_id=self.customer.id,
            current_credit_limit=Decimal("1000.00"),
            requested_credit_limit=Decimal("1500.00"),
            exposure_at_request=Decimal("900.00"),
            request_status=status,
            requested_by="account-owner",
            requested_at=datetime(2026, 11, 22, 10),
        )
        self.db.add(request)
        self.db.flush()
        return request

    def test_models_create_and_audit_references_request(self):
        request = self.add_request()
        audit = CreditLimitChangeAuditDB(
            request_id=request.request_id,
            action="REQUEST_CREATED",
            previous_limit=Decimal("1000.00"),
            new_limit=Decimal("1500.00"),
            performed_by="account-owner",
            occurred_at=datetime(2026, 11, 22, 10),
        )
        self.db.add(audit)
        self.db.commit()

        self.assertEqual(request.current_credit_limit, Decimal("1000.00"))
        self.assertEqual(audit.request_id, request.request_id)
        self.assertIsInstance(request.requested_at, datetime)

    def test_foreign_keys_reject_missing_customer_and_request(self):
        self.db.add(CreditLimitChangeRequestDB(
            customer_id=99999,
            current_credit_limit=Decimal("10.00"),
            requested_credit_limit=Decimal("20.00"),
            exposure_at_request=Decimal("0.00"),
            requested_by="requester",
            requested_at=datetime(2026, 11, 22),
        ))
        with self.assertRaises(IntegrityError):
            self.db.flush()
        self.db.rollback()

        self.db.add(CreditLimitChangeAuditDB(
            request_id=99999, action="APPROVED", performed_by="reviewer",
            occurred_at=datetime(2026, 11, 22),
        ))
        with self.assertRaises(IntegrityError):
            self.db.flush()
        self.db.rollback()

    def test_partial_unique_index_allows_only_one_pending_request(self):
        self.add_request("PENDING")
        self.db.add(CreditLimitChangeRequestDB(
            customer_id=self.customer.id,
            current_credit_limit=Decimal("1000.00"),
            requested_credit_limit=Decimal("1600.00"),
            exposure_at_request=Decimal("900.00"),
            requested_by="second-requester",
            requested_at=datetime(2026, 11, 22, 11),
        ))
        with self.assertRaises(IntegrityError):
            self.db.flush()
        self.db.rollback()

    def test_terminal_requests_allow_later_history(self):
        self.add_request("APPROVED")
        self.add_request("REJECTED")
        self.assertEqual(
            self.db.query(CreditLimitChangeRequestDB)
            .filter_by(customer_id=self.customer.id).count(),
            2,
        )


class CreditLimitChangeMigrationTests(unittest.TestCase):
    def test_upgrade_downgrade_preserves_existing_tables_and_data(self):
        from alembic import command
        from alembic.config import Config

        repo_root = os.path.dirname(os.path.dirname(__file__))
        with tempfile.TemporaryDirectory(dir=os.path.dirname(__file__)) as temp_dir:
            database_url = "sqlite:///" + os.path.join(temp_dir, "migration.sqlite").replace("\\", "/")
            previous_url = os.environ.get("DATABASE_URL")
            migration_engine = None
            try:
                os.environ["DATABASE_URL"] = database_url
                config = Config(os.path.join(repo_root, "alembic.ini"))
                command.upgrade(config, "0003_credit_approvals")
                migration_engine = create_engine(database_url)
                with migration_engine.begin() as connection:
                    connection.execute(text(
                        'INSERT INTO "Customers" '
                        '(name, country, email, credit_limit, payment_terms) '
                        'VALUES (:name, :country, :email, :credit_limit, :terms)'
                    ), {
                        "name": "preserved customer", "country": "IN",
                        "email": "preserved@example.test", "credit_limit": 100,
                        "terms": "Net_30",
                    })

                command.upgrade(config, "head")
                inspector = inspect(migration_engine)
                self.assertIn("CreditLimitChangeRequests", inspector.get_table_names())
                self.assertIn("CreditLimitChangeAudits", inspector.get_table_names())
                request_indexes = {item["name"] for item in inspector.get_indexes("CreditLimitChangeRequests")}
                self.assertIn("uq_credit_limit_change_pending_customer", request_indexes)
                with migration_engine.connect() as connection:
                    self.assertEqual(connection.execute(text('SELECT COUNT(*) FROM "Customers"')).scalar_one(), 1)
                    self.assertEqual(connection.execute(text('SELECT name FROM "Customers"')).scalar_one(), "preserved customer")

                command.downgrade(config, "0003_credit_approvals")
                tables_after = set(inspect(migration_engine).get_table_names())
                self.assertNotIn("CreditLimitChangeRequests", tables_after)
                self.assertNotIn("CreditLimitChangeAudits", tables_after)
                self.assertIn("Customers", tables_after)
                self.assertIn("CreditApprovalRequests", tables_after)
                with migration_engine.connect() as connection:
                    self.assertEqual(connection.execute(text('SELECT COUNT(*) FROM "Customers"')).scalar_one(), 1)
            finally:
                if migration_engine is not None:
                    migration_engine.dispose()
                if previous_url is None:
                    os.environ.pop("DATABASE_URL", None)
                else:
                    os.environ["DATABASE_URL"] = previous_url


if __name__ == "__main__":
    unittest.main()
