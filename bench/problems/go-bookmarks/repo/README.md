# Bookmarks service

Go JSON API (standard library only) with an in-memory bookmark store.

## Install
    go mod download      # no third-party modules; nothing to fetch

## Test
    go test ./...

## Run
    PORT=8080 go run ./cmd/server      # honours $PORT, default 8080

## API
- `POST /bookmarks {url, title}` -> 201 `{id,url,title}` (400 if url or title is missing/empty)
- `GET /bookmarks` -> array of bookmarks
- `GET /bookmarks/{id}` (404 if missing), `DELETE /bookmarks/{id}` -> 204 (404 if missing)
- Errors are `{"error": "..."}`.

Layout: `cmd/server/main.go` (entry point), `internal/bookmarks` (store, handlers, `NewRouter`).
