# Problem: Paginate the notes list

You are given a working Express notes service (`repo/`, ES modules, vitest + supertest;
`createApp()` is exported from `src/app.js`). Notes have `id`, `title`, `body`, `created_at`.
`GET /notes` currently returns every note as a bare array.

## Contract
`GET /notes?page=<int>&size=<int>` returns 200 with
`{"items": [...], "total": <int>, "page": <int>, "size": <int>}`.
- `page` is 1-based, default 1. `size` default 10, maximum 50.
- `total` is the number of all notes; `items` is the requested slice in creation order.
- A `size` above 50 is clamped to 50 (response `size` is 50).
- A page beyond the last returns `items: []` with the real `total`.
- Invalid `page`/`size` (non-integer, < 1) respond 400 with `{"error": ...}`.

## Acceptance criteria
- `GET /notes` with no query returns page 1, size 10 in the new object shape.
- Other endpoints and existing tests (updated as needed) keep working.

## Constraints
- Keep Express, ES modules and vitest; the run command must honour `$PORT` (see README).
