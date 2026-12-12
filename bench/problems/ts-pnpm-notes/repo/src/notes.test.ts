import { afterAll, beforeEach, describe, expect, it } from "vitest";
import { closePool, getPool } from "./db.js";
import { createNote, deleteNote, getNote, listNotes } from "./notes.js";

beforeEach(async () => {
  await getPool().query("TRUNCATE notes RESTART IDENTITY CASCADE");
});

afterAll(async () => {
  await closePool();
});

describe("notes", () => {
  it("creates and reads a note", async () => {
    const note = await createNote("  Shopping ", "milk");
    expect(note.title).toBe("Shopping");
    expect(await getNote(note.id)).toMatchObject({ title: "Shopping", body: "milk" });
  });

  it("rejects an empty title", async () => {
    await expect(createNote("   ")).rejects.toThrow("title is required");
  });

  it("lists notes in creation order", async () => {
    await createNote("a");
    await createNote("b");
    expect((await listNotes()).map((n) => n.title)).toEqual(["a", "b"]);
  });

  it("deletes a note", async () => {
    const note = await createNote("gone");
    expect(await deleteNote(note.id)).toBe(true);
    expect(await getNote(note.id)).toBeNull();
    expect(await deleteNote(note.id)).toBe(false);
  });
});
