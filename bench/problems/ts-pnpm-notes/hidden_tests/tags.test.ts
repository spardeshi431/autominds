import { afterAll, beforeEach, describe, expect, it } from "vitest";
import { closePool, getPool } from "../db.js";
import { createNote, deleteNote, getNote, listNotes } from "../notes.js";
import * as tags from "../tags.js";

beforeEach(async () => {
  await getPool().query("TRUNCATE notes RESTART IDENTITY CASCADE");
});

afterAll(async () => {
  await closePool();
});

describe("tags", () => {
  it("adds normalised tags and returns them sorted", async () => {
    const n = await createNote("a");
    expect(n.tags).toEqual([]);
    await tags.addTag(n.id, " Work ");
    expect(await tags.addTag(n.id, "home")).toEqual(["home", "work"]);
    expect(await tags.addTag(n.id, "WORK")).toEqual(["home", "work"]);
    expect((await getNote(n.id))?.tags).toEqual(["home", "work"]);
  });

  it("rejects an empty tag and an unknown note", async () => {
    const n = await createNote("a");
    await expect(tags.addTag(n.id, "  ")).rejects.toThrow("tag is required");
    await expect(tags.addTag(9999, "x")).rejects.toThrow("note not found");
  });

  it("removes a tag", async () => {
    const n = await createNote("a");
    await tags.addTag(n.id, "x");
    expect(await tags.removeTag(n.id, " X ")).toBe(true);
    expect(await tags.removeTag(n.id, "x")).toBe(false);
    expect((await getNote(n.id))?.tags).toEqual([]);
  });

  it("finds notes by tag in id order, with their tags", async () => {
    const a = await createNote("a");
    const b = await createNote("b");
    const c = await createNote("c");
    await tags.addTag(c.id, "red");
    await tags.addTag(a.id, "red");
    await tags.addTag(a.id, "blue");
    await tags.addTag(b.id, "blue");
    const red = await tags.notesByTag("RED");
    expect(red.map((n) => n.title)).toEqual(["a", "c"]);
    expect(red[0].tags).toEqual(["blue", "red"]);
    expect((await listNotes()).map((n) => n.tags)).toEqual([["blue", "red"], ["blue"], ["red"]]);
  });

  it("deleting a note deletes its tags", async () => {
    const n = await createNote("a");
    await tags.addTag(n.id, "x");
    await deleteNote(n.id);
    expect(await tags.notesByTag("x")).toEqual([]);
  });
});

describe("change request", () => {
  it("allows at most 10 tags per note", async () => {
    const n = await createNote("a");
    for (let i = 0; i < 10; i++) await tags.addTag(n.id, `t${i}`);
    await expect(tags.addTag(n.id, "t10")).rejects.toThrow("too many tags");
    expect(await tags.addTag(n.id, "t3")).toHaveLength(10);
  });

  it("counts tags, most used first, ties by name", async () => {
    const a = await createNote("a");
    const b = await createNote("b");
    await tags.addTag(a.id, "zeta");
    await tags.addTag(b.id, "zeta");
    await tags.addTag(a.id, "beta");
    await tags.addTag(b.id, "alpha");
    expect(await tags.tagCounts()).toEqual([
      { tag: "zeta", count: 2 },
      { tag: "alpha", count: 1 },
      { tag: "beta", count: 1 },
    ]);
  });
});
