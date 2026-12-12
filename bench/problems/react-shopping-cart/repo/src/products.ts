export interface Product {
  id: number;
  name: string;
  priceCents: number;
}

export const PRODUCTS: Product[] = [
  { id: 1, name: 'Mug', priceCents: 1250 },
  { id: 2, name: 'Notebook', priceCents: 400 },
  { id: 3, name: 'Backpack', priceCents: 4000 },
];

export function formatPrice(cents: number): string {
  return `$${(cents / 100).toFixed(2)}`;
}
