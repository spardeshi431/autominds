# Change request (from the organizers)

Tasks now follow a workflow: a status may only move forward one step,
`todo` -> `in_progress` -> `done`.

- `PATCH /tasks/:id` with a `status` that differs from the current one and is not the next step
  responds **409** with a JSON body whose `statusCode` is `409` (e.g. `todo` -> `done`,
  `in_progress` -> `todo`, anything out of `done`). The task is left completely unchanged: other
  fields in the same request are not applied either.
- A `status` equal to the current one is a no-op for status (200); other fields in the request
  are still applied.
- Validation order is unchanged: invalid body 400, unknown id 404, then the transition check 409.
- `POST /tasks` may only create `todo` tasks: a `status` other than `todo` is 400
  (omitting `status` or sending `todo` is fine).
