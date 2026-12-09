# Notes service

Express notes service with an in-memory store.

## Install
    npm ci

## Test
    npm test

## Run
    PORT=3000 npm start      # honours $PORT, default 3000

## API
- `POST /notes {title, body?}` -> 201 note `{id,title,body,created_at}` (400 without title)
- `GET /notes` -> array of notes
- `GET /notes/:id` (404 if missing), `DELETE /notes/:id` -> 204
