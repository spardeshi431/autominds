# Problem: URL shortener service

The repository is empty (README only). Build a URL-shortener REST service in any stack.

## Contract
- `POST /shorten` with JSON `{"url": "<url>"}` returns 201 or 200 with JSON `{"code": "<code>"}`.
  `code` is a non-empty URL-safe string. Missing/invalid JSON or missing `url` -> 400.
- `GET /{code}` responds `302` with a `Location` header equal to the original URL.
  Unknown code -> 404. Each successful redirect counts as one hit.
- `GET /stats/{code}` returns 200 with `{"hits": <int>}` (0 before any redirect).
  Unknown code -> 404.
- Different URLs get different codes.

## Acceptance criteria
- The service listens on the port given by the `PORT` environment variable.
- Hidden black-box HTTP tests run against it; do not assume a particular stack.

## Constraints
- Include your own automated tests and a README with install, test and run commands.
- In-memory storage is fine.
