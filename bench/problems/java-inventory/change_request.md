# Change request (from the organizers)

Items can now be **discontinued**.

- Every item JSON (create, list, get, quantity update, low-stock) gains a boolean field
  `discontinued`, `false` for new items.
- `PATCH /items/{id}/discontinued` with body `{"discontinued": true}` (or `false`) responds 200
  with the updated item. Unknown id → 404. A body without a boolean `discontinued` → 400.
- Discontinued items never appear in `GET /items/low-stock`, whatever the threshold. Setting
  `discontinued` back to `false` makes the item eligible again.
