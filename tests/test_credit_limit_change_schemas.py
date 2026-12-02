"""Unit tests for credit limit change schemas and cooldown calculations."""

import unittest
from datetime import datetime
from decimal import Decimal

from pydantic import ValidationError

from database import CreditLimitChangeAuditDB, CreditLimitChangeRequestDB
from schemas import (
    CreditLimitChangeAuditResponse,
    CreditLimitChangeDecision,
    CreditLimitChangeDetailResponse,
    CreditLimitChangeRequestCreate,
    CreditLimitChangeRequestResponse,
    CreditLimitChangeStatus,
)
from services.credit_limit_changes import (
    credit_limit_change_cooldown_expires_at,
    is_credit_limit_change_cooldown_active,
)


class CreditLimitChangeSchemaTests(unittest.TestCase):
    def test_valid_request_preserves_decimal_and_strips_requester(self):
        request = CreditLimitChangeRequestCreate(
            requested_credit_limit="1234.56", requested_by="  account-owner  "
        )
        self.assertEqual(request.requested_credit_limit, Decimal("1234.56"))
        self.assertIsInstance(request.requested_credit_limit, Decimal)
        self.assertEqual(request.requested_by, "account-owner")

    def test_request_rejects_negative_limit_and_blank_requester(self):
        for payload in (
            {"requested_credit_limit": "-0.01", "requested_by": "requester"},
            {"requested_credit_limit": "100.00", "requested_by": "   "},
        ):
            with self.subTest(payload=payload), self.assertRaises(ValidationError):
                CreditLimitChangeRequestCreate(**payload)

    def test_request_rejects_server_determined_fields(self):
        with self.assertRaises(ValidationError):
            CreditLimitChangeRequestCreate(
                requested_credit_limit="100.00",
                requested_by="requester",
                customer_id=5,
                request_status="APPROVED",
            )

    def test_valid_decision_schema_for_approval_and_rejection(self):
        approval = CreditLimitChangeDecision(
            reviewed_by="finance-reviewer", decision_reason="Documents verified"
        )
        rejection = CreditLimitChangeDecision(
            reviewed_by="finance-reviewer", decision_reason="Insufficient evidence"
        )
        self.assertEqual(approval.reviewed_by, "finance-reviewer")
        self.assertEqual(rejection.decision_reason, "Insufficient evidence")

    def test_decision_rejects_blank_reviewer_and_reason(self):
        for payload in (
            {"reviewed_by": "  ", "decision_reason": "Valid reason"},
            {"reviewed_by": "reviewer", "decision_reason": "  "},
        ):
            with self.subTest(payload=payload), self.assertRaises(ValidationError):
                CreditLimitChangeDecision(**payload)

    def test_response_schemas_serialize_orm_models(self):
        requested_at = datetime(2026, 12, 2, 14, 30)
        request = CreditLimitChangeRequestDB(
            request_id=8,
            customer_id=4,
            current_credit_limit=Decimal("1000.00"),
            requested_credit_limit=Decimal("1500.25"),
            exposure_at_request=Decimal("875.25"),
            request_status=CreditLimitChangeStatus.approved.value,
            requested_by="account-owner",
            requested_at=requested_at,
            reviewed_by="finance-reviewer",
            reviewed_at=datetime(2026, 12, 2, 15),
            decision_reason="Approved after review",
        )
        audit = CreditLimitChangeAuditDB(
            audit_id=12,
            request_id=8,
            action="APPROVED",
            previous_limit=Decimal("1000.00"),
            new_limit=Decimal("1500.25"),
            performed_by="finance-reviewer",
            reason="Approved after review",
            occurred_at=datetime(2026, 12, 2, 15),
        )

        response = CreditLimitChangeRequestResponse.model_validate(request)
        audit_response = CreditLimitChangeAuditResponse.model_validate(audit)
        detail = CreditLimitChangeDetailResponse.model_validate({
            **response.model_dump(), "audit_history": [audit_response]
        })

        self.assertEqual(response.request_status, CreditLimitChangeStatus.approved)
        self.assertEqual(response.requested_credit_limit, Decimal("1500.25"))
        self.assertEqual(audit_response.previous_limit, Decimal("1000.00"))
        self.assertEqual(detail.audit_history[0].audit_id, 12)


class CreditLimitChangeCooldownTests(unittest.TestCase):
    def test_twelve_calendar_month_expiry_examples(self):
        cases = (
            (
                datetime(2027, 1, 31, 9, 15),
                datetime(2028, 1, 31, 9, 15),
            ),
            (
                datetime(2027, 8, 31, 9, 15),
                datetime(2028, 8, 31, 9, 15),
            ),
            (
                datetime(2028, 2, 29, 9, 15),
                datetime(2029, 2, 28, 9, 15),
            ),
            (
                datetime(2026, 12, 15, 14, 30),
                datetime(2027, 12, 15, 14, 30),
            ),
        )
        for approved_at, expected_expiry in cases:
            with self.subTest(approved_at=approved_at):
                self.assertEqual(
                    credit_limit_change_cooldown_expires_at(approved_at),
                    expected_expiry,
                )

    def test_leap_day_clamps_to_final_day_of_non_leap_february(self):
        expiry = credit_limit_change_cooldown_expires_at(
            datetime(2028, 2, 29, 23, 59, 58, 123456)
        )
        self.assertEqual(expiry, datetime(2029, 2, 28, 23, 59, 58, 123456))

    def test_cooldown_is_active_just_before_expiry(self):
        approved_at = datetime(2026, 12, 15, 14, 30)
        checked_at = datetime(2027, 12, 15, 14, 29, 59, 999999)
        self.assertTrue(
            is_credit_limit_change_cooldown_active(approved_at, checked_at)
        )

    def test_new_request_is_allowed_exactly_at_expiry(self):
        approved_at = datetime(2026, 12, 15, 14, 30)
        expiry = datetime(2027, 12, 15, 14, 30)
        self.assertFalse(
            is_credit_limit_change_cooldown_active(approved_at, expiry)
        )

    def test_no_approved_request_means_no_cooldown(self):
        # Callers supply only the latest APPROVED timestamp; rejected requests
        # therefore do not consume the allowance.
        self.assertFalse(
            is_credit_limit_change_cooldown_active(
                None, datetime(2027, 1, 1, 12)
            )
        )


if __name__ == "__main__":
    unittest.main()
