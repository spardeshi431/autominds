# Problem: Loans for the Library API

You are given a working Django 5 + Django REST framework service (`repo/`, SQLite) with `Book`
(`title`, `author`, `isbn`, `copies`) and `Member` (`name`, `email`) under `/api/books/` and
`/api/members/`. Add lending: members borrow and return books.

## Contract
All endpoints are under `/api/`, JSON in and out, lists are plain JSON arrays (no pagination).

1. **Borrow**: `POST /api/loans/` with `{"member": <member id>, "book": <book id>}`.
   - 201 with the loan `{"id", "member", "book", "borrowed_at", "returned_at"}`:
     `member` and `book` are the ids, `borrowed_at` is an ISO-8601 timestamp, `returned_at` is `null`.
   - 400 if `member` or `book` is missing or does not exist.
   - 409 with `{"detail": "<message>"}` if the book has no copy available.
2. **Return**: `POST /api/loans/{id}/return/` (no body needed).
   - 200 with the loan, `returned_at` now a non-null timestamp.
   - 409 with `{"detail": "<message>"}` if that loan was already returned.
   - 404 if the loan does not exist.
3. **Availability**: every book representation (list and detail) gains an integer
   `available_copies` = `copies` minus the number of that book's active (not yet returned) loans.
   Returning a loan makes the copy available again.
4. **List loans**: `GET /api/loans/` returns 200 and all loans ordered by `id` ascending.
   - `?member=<id>` keeps only that member's loans.
   - `?active=true` keeps only loans that are not returned; `?active=false` only returned ones.
   - Filters combine.
5. `GET /api/loans/{id}/` returns one loan (404 if missing).

## Acceptance criteria
- Existing endpoints and tests keep working (book/member payloads keep their current fields).
- A member may borrow the same book again after returning it; a returned loan stays in the list.
- Borrowing the last copy succeeds; the next borrow of that book is 409.

## Constraints
- Keep Django 5, DRF, SQLite and the existing layout. The settings module stays `config.settings`
  and the project keeps `manage.py` at the repo root.
- The new model needs a **committed migration** (`library/migrations/`); the service and tests must
  work from a fresh database created only by `migrate` / pytest-django.
- Pin any new dependency in `requirements.txt`. Add your own pytest tests (pytest + pytest-django).
- Run command must honour `$PORT` (see README).
