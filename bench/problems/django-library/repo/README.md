# Library API

Django 5 + Django REST framework service for a small library (SQLite).

## Install
    python3 -m venv .venv && .venv/bin/pip install -r requirements.txt

## Test
    .venv/bin/python -m pytest -q

## Run
    .venv/bin/python manage.py migrate && .venv/bin/python manage.py runserver 0.0.0.0:${PORT:-8000}

## API (all under `/api/`)
- `books/`: `GET` list, `POST` create `{title, author, isbn, copies}`; `books/{id}/` GET/PUT/PATCH/DELETE
- `members/`: `GET` list, `POST` create `{name, email}`; `members/{id}/` GET/PUT/PATCH/DELETE

Schema changes need a committed migration: `.venv/bin/python manage.py makemigrations`.
