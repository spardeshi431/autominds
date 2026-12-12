# pnpm-notes

A small notes library on PostgreSQL (TypeScript, pnpm, vitest).

    pnpm install
    export DATABASE_URL=postgresql://user:pass@localhost:5432/notes
    pnpm run db:migrate   # applies migrations/*.sql
    pnpm run typecheck
    pnpm test

Schema changes go in a new numbered file under `migrations/`.
