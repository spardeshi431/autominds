import express from "express";

export function createApp() {
  const app = express();
  app.use(express.json());

  const notes = [];
  let nextId = 1;
  let tick = 0;

  app.post("/notes", (req, res) => {
    const { title, body = "" } = req.body ?? {};
    if (typeof title !== "string" || title.trim() === "") {
      return res.status(400).json({ error: "title is required" });
    }
    // created_at is a monotonically increasing counter-based timestamp so ordering is deterministic
    const created_at = new Date(Date.UTC(2024, 0, 1) + tick++ * 1000).toISOString();
    const note = { id: nextId++, title, body, created_at };
    notes.push(note);
    res.status(201).json(note);
  });

  app.get("/notes", (_req, res) => {
    res.json(notes);
  });

  app.get("/notes/:id", (req, res) => {
    const note = notes.find((n) => n.id === Number(req.params.id));
    if (!note) return res.status(404).json({ error: "not found" });
    res.json(note);
  });

  app.delete("/notes/:id", (req, res) => {
    const i = notes.findIndex((n) => n.id === Number(req.params.id));
    if (i < 0) return res.status(404).json({ error: "not found" });
    notes.splice(i, 1);
    res.status(204).end();
  });

  return app;
}
