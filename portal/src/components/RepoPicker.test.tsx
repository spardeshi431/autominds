import { parseRepoRef } from "./RepoPicker";

test("parseRepoRef accepts owner/repo and GitHub URLs only", () => {
  expect(parseRepoRef("octo/app")).toBe("octo/app");
  expect(parseRepoRef(" https://github.com/octo/app.git ")).toBe("octo/app");
  expect(parseRepoRef("https://github.com/octo/app/")).toBe("octo/app");
  expect(parseRepoRef("git@github.com:octo/app.git")).toBe("octo/app");
  expect(parseRepoRef("octo")).toBeNull();
  expect(parseRepoRef("a/b/c")).toBeNull();
  expect(parseRepoRef("https://example.com/octo/app")).toBeNull();
});
