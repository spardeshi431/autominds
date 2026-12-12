import { getPool } from "./db.js";

export interface Note {
  id: number;
  title: string;
  body: string;
  createdAt: Date;
}

interface NoteRow {
  id: number;
  title: string;
  body: string;
  created_at: Date;
}

function toNote(row: NoteRow): Note {
  return { id: row.id, title: row.title, body: row.body, createdAt: row.created_at };
}

export async function createNote(title: string, body = ""): Promise<Note> {
  if (!title.trim()) throw new Error("title is required");
  const { rows } = await getPool().query<NoteRow>(
    "INSERT INTO notes(title, body) VALUES ($1, $2) RETURNING *",
    [title.trim(), body],
  );
  return toNote(rows[0]);
}

export async function getNote(id: number): Promise<Note | null> {
  const { rows } = await getPool().query<NoteRow>("SELECT * FROM notes WHERE id = $1", [id]);
  return rows[0] ? toNote(rows[0]) : null;
}

export async function listNotes(): Promise<Note[]> {
  const { rows } = await getPool().query<NoteRow>("SELECT * FROM notes ORDER BY id");
  return rows.map(toNote);
}

export async function deleteNote(id: number): Promise<boolean> {
  const { rowCount } = await getPool().query("DELETE FROM notes WHERE id = $1", [id]);
  return (rowCount ?? 0) > 0;
}
