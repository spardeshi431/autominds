import { formatPrice } from '../products';
import { itemCount, type CartState } from '../cartReducer';

interface Props {
  lines: CartState;
}

export default function Cart({ lines }: Props) {
  return (
    <section aria-label="Cart">
      <h2>Cart</h2>
      <p>
        Items: <span data-testid="cart-count">{itemCount(lines)}</span>
      </p>
      {lines.length === 0 ? (
        <p>Your cart is empty.</p>
      ) : (
        <ul>
          {lines.map((l) => (
            <li key={l.product.id} data-testid={`cart-line-${l.product.id}`}>
              <span>{l.product.name}</span> {formatPrice(l.product.priceCents)} x{' '}
              <span data-testid={`quantity-${l.product.id}`}>{l.quantity}</span>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
