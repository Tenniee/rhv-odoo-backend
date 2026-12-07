import unittest
from uuid import uuid4

from fastapi import HTTPException

from app.core.services import validate_idempotency_key
from app.modules.inventory.schemas import MovementCreate, MovementLineInput


class IdempotencyKeyTests(unittest.TestCase):
    def test_accepts_key_in_supported_format(self):
        self.assertEqual(validate_idempotency_key("receipt-2026-000001"), "receipt-2026-000001")

    def test_rejects_missing_or_short_key(self):
        for value in (None, "short"):
            with self.subTest(value=value), self.assertRaises(HTTPException) as error:
                validate_idempotency_key(value)
            self.assertEqual(error.exception.status_code, 400)


class MovementPayloadTests(unittest.TestCase):
    def test_rejects_duplicate_product_location_batch_lines(self):
        product_id, location_id = uuid4(), uuid4()
        lines = [
            MovementLineInput(product_id=product_id, location_id=location_id, quantity=1),
            MovementLineInput(product_id=product_id, location_id=location_id, quantity=2),
        ]
        with self.assertRaises(ValueError):
            MovementCreate(lines=lines)

    def test_accepts_a_valid_movement_line(self):
        payload = MovementCreate(lines=[MovementLineInput(
            product_id=uuid4(), location_id=uuid4(), quantity="2.5", unit_cost="10.00"
        )])
        self.assertEqual(payload.lines[0].quantity, 2.5)


if __name__ == "__main__":
    unittest.main()
