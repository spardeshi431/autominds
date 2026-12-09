import { describe, it, expect } from "vitest";
import request from "supertest";
import { createApp } from "../src/app.js";

async function seed(app, titles) {
  for (const title of titles) await request(app).post("/notes").send({ title });
}
const many = (n) => Array.from({ length: n }, (_, i) => `n${String(i + 1).padStart(3, "0")}`);

describe("pagination", () => {
  it("defaults to page 1 size 10", async () => {
    const app = createApp();
    await seed(app, many(25));
    const r = await request(app).get("/notes");
    expect(r.status).toBe(200);
    expect(r.body.page).toBe(1);
    expect(r.body.size).toBe(10);
    expect(r.body.total).toBe(25);
    expect(r.body.items).toHaveLength(10);
    expect(r.body.items[0].title).toBe("n001");
  });

  it("returns the requested page", async () => {
    const app = createApp();
    await seed(app, many(25));
    const r = await request(app).get("/notes?page=3&size=10");
    expect(r.body.items.map((n) => n.title)).toEqual(["n021", "n022", "n023", "n024", "n025"]);
    expect(r.body.page).toBe(3);
  });

  it("clamps size to 50", async () => {
    const app = createApp();
    await seed(app, many(60));
    const r = await request(app).get("/notes?size=500");
    expect(r.body.size).toBe(50);
    expect(r.body.items).toHaveLength(50);
    expect(r.body.total).toBe(60);
  });

  it("page beyond the end is empty with real total", async () => {
    const app = createApp();
    await seed(app, many(3));
    const r = await request(app).get("/notes?page=5");
    expect(r.status).toBe(200);
    expect(r.body.items).toEqual([]);
    expect(r.body.total).toBe(3);
  });

  it("rejects invalid page or size with 400", async () => {
    const app = createApp();
    for (const q of ["page=0", "page=abc", "size=0", "size=-2", "size=1.5"]) {
      const r = await request(app).get(`/notes?${q}`);
      expect(r.status, q).toBe(400);
      expect(r.body).toHaveProperty("error");
    }
  });

  it("empty store returns empty items", async () => {
    const r = await request(createApp()).get("/notes");
    expect(r.body).toEqual({ items: [], total: 0, page: 1, size: 10 });
  });
});

describe("change request: sort", () => {
  it("sorts by title case-insensitively", async () => {
    const app = createApp();
    await seed(app, ["banana", "Apple", "cherry"]);
    const r = await request(app).get("/notes?sort=title");
    expect(r.body.items.map((n) => n.title)).toEqual(["Apple", "banana", "cherry"]);
  });

  it("sorts by created_at by default and explicitly", async () => {
    const app = createApp();
    await seed(app, ["b", "a", "c"]);
    for (const url of ["/notes", "/notes?sort=created_at"]) {
      const r = await request(app).get(url);
      expect(r.body.items.map((n) => n.title)).toEqual(["b", "a", "c"]);
    }
  });

  it("sorts before paginating", async () => {
    const app = createApp();
    await seed(app, ["d", "c", "b", "a"]);
    const r = await request(app).get("/notes?sort=title&page=2&size=2");
    expect(r.body.items.map((n) => n.title)).toEqual(["c", "d"]);
  });

  it("rejects unknown sort with 400", async () => {
    const r = await request(createApp()).get("/notes?sort=bogus");
    expect(r.status).toBe(400);
    expect(r.body).toHaveProperty("error");
  });
});
