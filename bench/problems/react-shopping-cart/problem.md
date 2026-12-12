# Problem: Cart quantities, totals and a coupon code

You are given a working React 18 + TypeScript + Vite storefront (`repo/`): `src/App.tsx`
(default export `App`) renders a `ProductList` and a `Cart`; products come from the static
module `src/products.ts`; cart state is in `src/cartReducer.ts`. Today you can only add items
and see the item count. Extend the cart as below. Tests render `<App />` from `src/App.tsx`
and query it only by the accessible names, labels, roles and `data-testid` values listed here.

## Existing UI (keep as is)
- Products: id 1 "Mug" $12.50, id 2 "Notebook" $4.00, id 3 "Backpack" $40.00. Each product has a
  button named `Add <name> to cart` (e.g. "Add Mug to cart"). Adding a product already in the
  cart increases that line's quantity by 1 (one line per product).
- `data-testid="cart-count"`: total number of units in the cart (e.g. "3"), "0" when empty.
- Each cart line is an element `data-testid="cart-line-<id>"` containing the product name and
  `data-testid="quantity-<id>"` whose text is the quantity (e.g. "2").
- When the cart has no lines the text "Your cart is empty." is shown.

## Contract (new)
All money is shown as `$` + dollars with exactly two decimals (e.g. "$12.50", "$0.00").

Per cart line (inside `cart-line-<id>`, `<name>` is the product name):
- Button named `Increase quantity of <name>`: quantity + 1.
- Button named `Decrease quantity of <name>`: quantity - 1; it is **disabled** when the
  quantity is 1 (a line never drops below 1 this way).
- Button named `Remove <name>`: removes the line.
- `data-testid="line-total-<id>"`: unit price x quantity, e.g. "$25.00" for 2 Mugs.

Cart summary (always rendered, also when the cart is empty):
- `data-testid="cart-subtotal"`: sum of all line totals.
- `data-testid="cart-discount"`: rendered **only while a coupon is applied**; text is the
  discount as a negative amount, e.g. "-$3.75".
- `data-testid="cart-total"`: subtotal minus discount, e.g. "$33.75". "$0.00" for an empty cart.
- `cart-count` keeps reflecting the total number of units.

Coupon:
- A text input labelled `Coupon code` and a button named `Apply`.
- Clicking Apply with the exact code `SAVE10` (case-sensitive) applies a 10% discount to the
  subtotal (discount = 10% of the subtotal, rounded to the nearest cent). A status message
  (`role="status"`) with the exact text `Coupon SAVE10 applied` is shown, and the discount
  follows later cart changes (quantity changes, removals, additions).
- Any other code (including empty) shows an error message (`role="alert"`) with the exact
  text `Invalid coupon code`; no discount is applied by that click.
- Only one of the status / error messages is shown at a time.

## Acceptance criteria
- Everything above works through `render(<App />)`; the existing tests keep passing.
- Cart logic stays in the reducer / pure helpers, not inline in components.

## Constraints
- Keep React 18, TypeScript, Vite, Vitest + Testing Library. `src/App.tsx` must keep its default
  export `App` and must not require props. No backend; `npm ci`, `npm test` and `npm start`
  (honours `$PORT`) must keep working.
