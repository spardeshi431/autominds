# Tasks API

NestJS (v10) + TypeScript tasks service with an in-memory store.

## Install
    npm ci

## Test
    npm test            # unit specs in src/, e2e specs in test/

## Run
    PORT=3000 npm start      # honours $PORT, default 3000

## Layout
- `src/main.ts` bootstraps the app and calls `configureApp(app)` (`src/app.setup.ts`), which installs the global `ValidationPipe` (`whitelist`, `transform`).
- `src/tasks/` module, controller, service, `dto/`.
- e2e tests boot `Test.createTestingModule({ imports: [AppModule] })` and call `configureApp(app)`.

## API
- `POST /tasks {title, status?}` -> 201 task `{id,title,status,createdAt}` (400 if invalid)
- `GET /tasks`, `GET /tasks/:id` (404 missing, 400 non-numeric id)
- `PATCH /tasks/:id {title?, status?}`, `DELETE /tasks/:id` -> 204
- status is one of `todo`, `in_progress`, `done`
