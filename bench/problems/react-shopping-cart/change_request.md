# Change request (from the organizers)

Limit each product to a maximum quantity of **5** per cart:
- `Increase quantity of <name>` is **disabled** when that line's quantity is 5.
- `Add <name> to cart` is **disabled** while that product's quantity in the cart is 5, so a
  quantity never exceeds 5 by any route. Other products are unaffected.
- Lowering the quantity below 5 (decrease or remove, then re-add) re-enables the buttons.
- Totals, discount and `cart-count` keep working as before (e.g. 5 Mugs: `line-total-1`
  "$62.50", `cart-count` "5").
