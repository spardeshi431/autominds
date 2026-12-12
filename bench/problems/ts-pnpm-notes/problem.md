# Problem: Tag notes

You are given a working notes library on PostgreSQL (`repo/`: TypeScript, pnpm, vitest, `pg`).
Notes live in the `notes` table; schema changes are numbered SQL files in `migrations/`, applied
by `pnpm run db:migrate`. The tests and the migrations read the database from `DATABASE_URL`.

## Contract
A new module `src/tags.ts` exports:
- `addTag(noteId: number, tag: string): Promise<string[]>` adds a tag to a note and returns all
  of that note's tags, sorted. Tags are stored trimmed and lower-case. Adding a tag the note
  already has changes nothing. An empty tag rejects with an error whose message contains
  `tag is required`; a note that does not exist rejects with `note not found`.
- `removeTag(noteId: number, tag: string): Promise<boolean>` removes the tag (matched the same
  trimmed, lower-case way); `true` when it was there, `false` otherwise.
- `notesByTag(tag: string): Promise<Note[]>` returns the notes with that tag, in id order.

`Note` gains `tags: string[]` (sorted). `createNote`, `getNote`, `listNotes` and `notesByTag`
all return it; a new note has `tags: []`. Deleting a note deletes its tags.

## Acceptance criteria
- The tags table is created by a new migration in `migrations/`.
- `pnpm run typecheck` passes, and the existing tests (updated as needed) keep passing.

## Constraints
- Keep TypeScript, pnpm, vitest and `pg`; no ORM.
