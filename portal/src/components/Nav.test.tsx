import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { Nav } from "./Nav";

test("run-scoped nav lists the five run pages in order", () => {
  render(<MemoryRouter initialEntries={["/runs/r1/repo"]}><Nav /></MemoryRouter>);
  const names = screen.getAllByRole("link").map((a) => a.textContent);
  expect(names.slice(-5)).toEqual(["Floor", "Observability", "Transcripts", "Repo", "Changes"]);
  expect(screen.getByRole("link", { name: "Transcripts" })).toHaveAttribute("href", "/runs/r1/transcripts");
});

test("no run links outside a run", () => {
  render(<MemoryRouter initialEntries={["/models"]}><Nav /></MemoryRouter>);
  expect(screen.queryByRole("link", { name: "Transcripts" })).toBeNull();
});
