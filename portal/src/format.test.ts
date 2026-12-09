import { dash, money } from "./format";

test("money uses adaptive precision", () => {
  expect(money(0)).toBe("$0.00");
  expect(money(0.0034)).toBe("$0.0034");
  expect(money(0.00999)).toBe("$0.0100");
  expect(money(0.01)).toBe("$0.01");
  expect(money(1.234)).toBe("$1.23");
  expect(money(null)).toBe(dash);
});
