import { describe, it, expect } from "vitest";
import request from "supertest";
import { createApp } from "../src/app.js";

describe("notes", () => {
  it("creates a note", async () => {
    const r = await request(createApp()).post("/notes").send({ title: "a", body: "b" });
    expect(r.status).toBe(201);
    expect(r.body).toMatchObject({ id: 1, title: "a", body: "b" });
  });

  it("requires a title", async () => {
    const r = await request(createApp()).post("/notes").send({ body: "x" });
    expect(r.status).toBe(400);
  });

  it("lists notes", async () => {
    const app = createApp();
    await request(app).post("/notes").send({ title: "a" });
    await request(app).post("/notes").send({ title: "b" });
    const r = await request(app).get("/notes");
    expect(r.body.map((n) => n.title)).toEqual(["a", "b"]);
  });

  it("gets a note", async () => {
    const app = createApp();
    await request(app).post("/notes").send({ title: "a" });
    expect((await request(app).get("/notes/1")).body.title).toBe("a");
  });

  it("404s on missing note", async () => {
    expect((await request(createApp()).get("/notes/9")).status).toBe(404);
  });

  it("deletes a note", async () => {
    const app = createApp();
    await request(app).post("/notes").send({ title: "a" });
    expect((await request(app).delete("/notes/1")).status).toBe(204);
    expect((await request(app).get("/notes/1")).status).toBe(404);
  });
});
