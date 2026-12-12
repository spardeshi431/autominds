# Orders API

FastAPI + SQLAlchemy 2 + SQLite service: a product catalogue and orders made of line items.
The database comes from the `DATABASE_URL` env var (default `sqlite:///./app.db`); tables are
created when `app.main` is imported.

## Install
    python3 -m venv .venv && .venv/bin/pip install -r requirements.txt

## Test
    .venv/bin/python -m pytest -q

## Run
    .venv/bin/python -m uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000}

## Layout
- `app/main.py` app + router wiring, `app/db.py` engine/session, `app/models.py` ORM,
  `app/schemas.py` Pydantic models, `app/routers/` endpoints.

## API
- `POST /products {name, price_cents}` -> 201; `GET /products`, `GET /products/{id}`,
  `PUT /products/{id}`, `DELETE /products/{id}` (204); 404 if missing
- `POST /orders {items:[{product_id, quantity}]}` -> 201 order (unknown product -> 404,
  bad quantity or empty items -> 422); `GET /orders`, `GET /orders/{id}`
