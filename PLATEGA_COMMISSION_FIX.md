# Platega commission fix

## What changed
- The Platega GET transaction-status response is normalized before it reaches the common payment handler.
- For the observed `comissionType = 0` response shape, the bot subtracts the separately reported `comission` from `paymentDetails.amount`.
- The common payment handler continues to compare the normalized amount with the exact amount stored for the order/top-up. It does not blindly accept mismatches.
- The Platega webhook schema is not changed: its top-level `amount` is already the original payment amount according to Platega's callback documentation.
- Added a log line showing the normalized amount used for validation.

## Observed examples
- 10.80 RUB - 0.80 RUB commission = 10.00 RUB expected top-up.
- 24.95 RUB - 1.85 RUB commission = 23.10 RUB expected order.

## Important
- Only `comissionType = 0` is normalized using this rule. Other non-zero commission types fail closed rather than being guessed.
- Keep your existing local `.env` file. It is intentionally not included in this archive.
- `.venv`, `.git`, and Python cache files are also excluded. Reuse your existing virtual environment.
- No database rows are edited by this patch. Existing confirmed payments are processed through the existing idempotent payment handler when the poller sees them.
