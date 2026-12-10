import { vi } from "vitest";
import { http } from "./api";

const assign = vi.fn();

function reply(status: number, body: unknown) {
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(JSON.stringify(body), {
    status, headers: { "content-type": "application/json" },
  })));
}

beforeEach(() => {
  assign.mockReset();
  vi.stubGlobal("location", { pathname: "/runs/r1", search: "?x=1", assign });
});
afterEach(() => vi.unstubAllGlobals());

test("401 with a login link redirects to sign-in and keeps the page", async () => {
  reply(401, { detail: "login required", login: "/auth/login" });
  await expect(http("/api/runs")).rejects.toMatchObject({ status: 401, detail: "login required" });
  expect(assign).toHaveBeenCalledWith("/auth/login?next=%2Fruns%2Fr1%3Fx%3D1");
});

test("401 without a login link does not redirect", async () => {
  reply(401, { detail: "nope" });
  await expect(http("/api/runs")).rejects.toMatchObject({ status: 401 });
  expect(assign).not.toHaveBeenCalled();
});
