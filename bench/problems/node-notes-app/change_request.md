# Change request (from the organizers)

Add sorting to the notes list: `GET /notes?sort=created_at` (default, ascending) or
`GET /notes?sort=title` (ascending, case-insensitive). It combines with `page` and `size`
(sort first, then paginate). Any other `sort` value responds 400 with `{"error": ...}`.
