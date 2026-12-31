# Gmail accuracy phase 1

Gmail sync now uses the deterministic evidence parser in `order_accuracy.py`.
The separate screenshot/OCR and manual text endpoints are unchanged. Gmail
messages are not sent to Gemini by this phase.

## Contract

- Existing `/api/gmail/sync` response keys `count` and `items` remain.
- Missing product price, quantity, dates and status are null, not defaults.
- `order_total`, `shipping_charge`, `discount`, and `refund_amount` describe
  the order, not an item. Do not sum order-level amounts across item rows.
- `event_type` distinguishes refund/return requests from completed fulfillment.
- `unassigned_events` records messages that match an order but do not
  identify a specific item. Do not promote every item to that event's status.
- `next_page_token`, `truncated`, `scanned_messages`, `skipped_messages`,
  and `failed_message_ids` expose partial sync and failure diagnostics.
  Pass the same date-range/query constraints and `page_token` to continue.
  Reconciliation is per request; the client cannot yet safely combine pages
  as a persistent event history without a later reconciliation layer.

## Verification

Run `python -m unittest discover -s backend/tests -v` from the repository
root. The parser fixtures are synthetic, and sync integration tests mock Gmail
HTTP and the database client. The tests do not prove real-world merchant coverage.

## Known limitations / next phase

- Strict domain and transaction checks favor precision over recall. Merchant
  domains (especially Savana) and template patterns need anonymized real
  confirmation, shipment, return and refund emails. Domain matching alone
  does not authenticate senders.
- Unrecognized HTML layouts, dates without years, attachment-only invoices,
  courier notifications and unknown aliases may be skipped. A future
  evidence-validated AI fallback must not invent fields.
- Stable item IDs and exact unique product names are reconciled; ambiguous
  variants and split shipments are intentionally not matched by fuzzy names.
  Persistent order/item/shipment/event storage and authenticated incremental
  sync remain future work.
- Frontend must display null as unknown, distinguish order totals from prices,
  and surface unassigned events and pagination before broad release.
