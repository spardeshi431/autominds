# Problem: Task assignee, due date and filtering

You are given a working NestJS 10 + TypeScript tasks service (`repo/`, in-memory store,
class-validator DTOs, Jest unit specs in `src/` and a supertest e2e spec in `test/`).
A task is `{id, title, status, createdAt}`; `status` is `todo`, `in_progress` or `done`.

## Contract
Tasks gain two optional fields, returned on every task object:
- `assignee`: string, 1 to 50 characters; `null` when not set.
- `dueDate`: a valid ISO calendar date `YYYY-MM-DD` (e.g. `2026-02-30` and `2026-13-45` are
  invalid); `null` when not set.

`POST /tasks` and `PATCH /tasks/:id` accept `assignee` and `dueDate` (both optional) in
addition to the existing fields. Invalid values (wrong type, empty or too-long `assignee`,
malformed or non-existent date) respond 400. Existing validation and status codes stay as is.

`GET /tasks` accepts optional query parameters, combined with AND:
- `status`: `todo` | `in_progress` | `done`; only tasks with that status.
- `assignee`: non-empty string; only tasks whose assignee equals it exactly (case-sensitive).
- `overdue`: `true` | `false`. A task is *overdue* when it has a `dueDate` strictly before
  today (server date, UTC) and its status is not `done`. `true` returns only overdue tasks,
  `false` returns only tasks that are not overdue.
- Any invalid value (unknown `status`, `overdue` not `true`/`false`, empty `assignee`)
  responds 400. Unknown query parameters are ignored.
- The response is 200 with a JSON array of tasks in creation order (ascending `id`).
  With no parameters it returns all tasks, as before.

## Acceptance criteria
- Existing endpoints keep working; existing tests (updated as needed) pass.
- Add tests for the new behaviour.

## Constraints
- Keep NestJS, TypeScript, Jest and supertest; `npm ci` and `npm test` must keep working;
  the server must honour `$PORT` (see README).
- Tests boot the app with `Test.createTestingModule({ imports: [AppModule] })` and then call
  `configureApp(app)` from `src/app.setup.ts` (installs the global `ValidationPipe`).
  `AppModule` (`src/app.module.ts`) and `configureApp` must stay exported from those paths and
  must set the app up fully (any new global pipes/filters belong in `configureApp`, not only in
  `main.ts`). Do not require extra providers or environment to build `AppModule`.
