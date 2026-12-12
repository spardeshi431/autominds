import { PRODUCTS, formatPrice, type Product } from '../products';

interface Props {
  onAdd: (product: Product) => void;
}

export default function ProductList({ onAdd }: Props) {
  return (
    <section aria-label="Products">
      <h2>Products</h2>
      <ul>
        {PRODUCTS.map((p) => (
          <li key={p.id} data-testid={`product-${p.id}`}>
            <span>{p.name}</span> <span>{formatPrice(p.priceCents)}</span>{' '}
            <button type="button" onClick={() => onAdd(p)}>
              {`Add ${p.name} to cart`}
            </button>
          </li>
        ))}
      </ul>
    </section>
  );
}
