# Change request (from the organizers)

Product update: tags must be **case-insensitive** and stored **lower-case**.
`POST /todos` with `tags: ["Work", "WORK"]` stores `["work"]` (deduplicated), `GET /todos?tag=WORK`
matches todos tagged `work`, and `GET /tags` only ever reports lower-case tags,
with counts merged across spelling variants.
