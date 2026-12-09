# Todo API

FastAPI todo service with an in-memory store.

## Install
    python3 -m venv .venv && .venv/bin/pip install -r requirements.txt

## Test
    .venv/bin/python -m pytest -q

## Run
    .venv/bin/python -m uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000}

## API
- `POST /todos {title, done?}` -> 201 todo
- `GET /todos`, `GET /todos/{id}`, `PATCH /todos/{id}`, `DELETE /todos/{id}` (404 if missing)
