# Change request (from the organizers)

Marketing wants discount codes.

- `POST /orders` accepts an optional `discount_code` string (absent or `null` = no discount).
- The only valid code is `SAVE10` (exact, case-sensitive): 10% off the order subtotal, where the
  subtotal is the sum of `quantity * unit_price_cents`. The discount is `subtotal * 10 // 100`
  (rounded down, integer cents).
- Any other code is 422 `{"detail": ...}`, and nothing changes (no order, no stock movement).
- Every order response gains `discount_cents` (0 when no code). `total_cents` now means the
  subtotal minus `discount_cents`. Example: one item at 333 cents, `SAVE10` -> `discount_cents` 33,
  `total_cents` 300.
- Cancelling still restores stock; `GET /orders` and `GET /orders/{id}` show the same
  `discount_cents` and `total_cents`.
