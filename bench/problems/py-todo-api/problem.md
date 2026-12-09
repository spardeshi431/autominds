# Problem: Tags for the Todo API

You are given a working FastAPI todo service (`repo/`, in-memory store). Todos have
`id`, `title`, `done`. Add tagging support.

## Contract
1. `POST /todos` additionally accepts an optional `tags` field: a list of strings
   (default `[]`). The returned todo (and every GET of it) includes `tags`.
2. `GET /todos?tag=x` returns only todos that carry tag `x`. Without `tag`, all todos.
3. `GET /tags` returns 200 with a JSON list of objects `{"tag": <str>, "count": <int>}`,
   sorted by `tag` ascending, one entry per unique tag, `count` = number of todos with it.
4. Duplicate tags within one todo count once for that todo.

## Acceptance criteria
- Existing endpoints and tests keep working (a todo created without tags has `tags: []`).
- `GET /todos?tag=unknown` returns `[]` with status 200.
- `GET /tags` on an empty store returns `[]`.

## Constraints
- Keep the in-memory store, FastAPI, and the existing test layout; add your own tests.
- The ASGI app object stays at `app.main:app` (the documented run command).
- Run command must honour `$PORT` (see README).
