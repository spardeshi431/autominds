import { clock, dash, dateTime, money, safeHref } from "./format";

test("money uses adaptive precision", () => {
  expect(money(0)).toBe("$0.00");
  expect(money(0.0034)).toBe("$0.0034");
  expect(money(0.00999)).toBe("$0.0100");
  expect(money(0.01)).toBe("$0.01");
  expect(money(1.234)).toBe("$1.23");
  expect(money(null)).toBe(dash);
});

test("clock and dateTime render local time, not the UTC digits", () => {
  const iso = "2026-12-12T08:00:05+00:00";
  const d = new Date(iso);
  const p = (n: number) => String(n).padStart(2, "0");
  expect(clock(iso)).toBe(`${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`);
  expect(dateTime(iso)).toBe(`${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`);
  // an offset-bearing string is converted, a zoneless one is read as UTC
  expect(clock("2026-12-12T13:30:00+05:30")).toBe(clock("2026-12-12T08:00:00Z"));
  expect(clock("2026-12-12T08:00:00")).toBe(clock("2026-12-12T08:00:00Z"));
  expect(clock(null)).toBe(dash);
  expect(clock("garbage")).toBe("garbage");
});

test("safeHref allows only https URLs", () => {
  expect(safeHref("https://github.com/o/r/pull/1")).toBe("https://github.com/o/r/pull/1");
  expect(safeHref("javascript:alert(1)")).toBeNull();
  expect(safeHref("data:text/html,x")).toBeNull();
  expect(safeHref("http://github.com/x")).toBeNull();
  expect(safeHref("not a url")).toBeNull();
  expect(safeHref(null)).toBeNull();
  expect(safeHref(undefined)).toBeNull();
});
