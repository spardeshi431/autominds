# Problem: Low-stock alerts

You are given a working Spring Boot 3 inventory API (`repo/`, Java 21, Maven wrapper).
Items have `id`, `name`, `quantity`. Add low-stock alerts.

## Contract
`GET /items/low-stock?threshold=<int>` returns 200 with a JSON array of the items whose
`quantity` is **strictly less than** `threshold`, ordered by `quantity` ascending
(ties by `id` ascending). `threshold` defaults to 5 when omitted.
- A non-integer or negative `threshold` responds 400.
- No matching items returns `[]`.

## Acceptance criteria
- `/items/low-stock` must not be captured by `/items/{id}`.
- Existing endpoints and tests keep working; add your own tests.

## Constraints
- Keep Spring Boot 3, Java 21 and the committed Maven wrapper (`./mvnw -q -B test`).
- Run command must honour `$PORT` (see README).
