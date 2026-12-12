# Problem: tags, search and pagination for bookmarks

You are given a working Go JSON API (`repo/`, standard library only, `go 1.22`, `net/http`
method+path routing). Bookmarks have `id`, `url`, `title`. `GET /bookmarks` currently returns
every bookmark as a bare array. Add tags, filtering, search and pagination.

## Contract
**Tags.** `POST /bookmarks` accepts an optional `tags` field: a JSON array of strings.
- Omitted means no tags. Every bookmark response (create, get, list items) includes
  `"tags": [...]`, which is `[]` (never `null`) when there are none. Tags keep the order given.
- `tags` present but not an array of strings (e.g. a number, or an array containing a
  non-string) responds 400 with `{"error": ...}`.
- Tags are stored exactly as given (case-sensitive, no trimming or de-duplication).

**Listing.** `GET /bookmarks` returns 200 with
`{"items": [...], "total": <int>, "page": <int>, "size": <int>}`.
- `tag=<t>` keeps only bookmarks having a tag exactly equal to `<t>` (case-sensitive).
- `q=<s>` keeps only bookmarks whose `title` or `url` contains `<s>` as a case-insensitive
  substring. When both `tag` and `q` are given, both must match.
- `page` is 1-based, default 1. `size` default 10, maximum 50; a larger `size` is clamped to 50
  (the response `size` is 50).
- `total` is the number of bookmarks matching the filters (before pagination); `items` is the
  requested slice ordered by `id` ascending. A page beyond the last returns `items: []` with the
  real `total`. `items` is `[]`, never `null`.
- Invalid `page` or `size` (not an integer, or less than 1) responds 400 with `{"error": ...}`.

## Acceptance criteria
- `GET /bookmarks` with no query returns page 1, size 10 in the new object shape.
- The other endpoints (`POST`, `GET /bookmarks/{id}`, `DELETE /bookmarks/{id}`) and the existing
  tests (updated as needed for the new list shape) keep working.

## Constraints
- Keep the standard library only (no third-party modules) and the existing layout.
- Keep `bookmarks.NewStore()` and `bookmarks.NewRouter(store) http.Handler` in package
  `example.com/bookmarks/internal/bookmarks`: the acceptance tests call only these plus HTTP.
- The server (`cmd/server`) must keep honouring `$PORT` (see README).
