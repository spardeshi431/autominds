# Problem: Stock, order lifecycle, listing and totals for the Orders API

You are given a working FastAPI + SQLAlchemy 2 + SQLite service (`repo/`, see its README):
products CRUD and basic order creation (line items, no stock logic). Products have
`id`, `name`, `price_cents`; an order has `id`, `status` (always `"pending"` today) and `items`
(`{product_id, quantity, unit_price_cents}`, the price is copied from the product at order time).
Add the four features below. All money is integer cents. Error bodies are FastAPI's default
`{"detail": ...}`; only the status code and the presence of `detail` are specified, not its text.

## Contract

### 1. Stock
- Products gain `stock` (integer >= 0). `POST /products` and `PUT /products/{id}` accept an
  optional `stock` (default 0; a negative value is 422); every product response includes `stock`.
- `POST /orders` decrements each product's stock by the ordered quantity. If any line cannot be
  satisfied (stock < quantity; several lines for the same product are summed for this check), the
  response is 409 `{"detail": ...}` and NOTHING changes: no order is created and no stock moves.
- Existing errors stay: unknown product 404, empty `items` or `quantity < 1` 422.

### 2. Lifecycle
Order `status` is one of `pending`, `paid`, `shipped`, `cancelled`. New orders are `pending`.
- `POST /orders/{id}/pay`: pending -> paid.
- `POST /orders/{id}/ship`: paid -> shipped.
- `POST /orders/{id}/cancel`: pending or paid -> cancelled, and the order's quantities are
  returned to product stock.
- Each returns 200 with the full updated order. Any other transition (e.g. ship a pending order,
  pay twice, cancel a shipped or already cancelled order) is 409 `{"detail": ...}` and changes
  nothing. Unknown order id is 404.

### 3. Listing
`GET /orders?status=&limit=&offset=` now returns `{"items": [order, ...], "total": n}`
(replacing the bare list).
- Items are ordered by `id` ascending.
- `status` (optional) filters by one of the four statuses; any other value is 422.
- `limit` defaults to 20, allowed 1..100 (outside that is 422). `offset` defaults to 0, must be >= 0
  (else 422).
- `total` is the number of orders matching the `status` filter, ignoring `limit`/`offset`.

### 4. Totals
Every order response includes `total_cents` = sum over items of `quantity * unit_price_cents`.

## Acceptance criteria
- Existing endpoints and tests keep working, except that `GET /orders` changes shape as above
  (update the existing tests accordingly).
- Rejected requests (409/422/404) leave products, stock and orders unchanged.

## Constraints
- Keep FastAPI, SQLAlchemy 2, SQLite, the layered layout, and `requirements.txt` pinned.
- The ASGI app stays at `app.main:app`; the database stays configured by the `DATABASE_URL` env
  var (default `sqlite:///./app.db`), with tables created when `app.main` is imported (or at
  startup), so a fresh DB file works with no migration step. Tests may set `DATABASE_URL` before
  importing `app.main`.
- Run command must honour `$PORT` (see README). Add your own tests.
