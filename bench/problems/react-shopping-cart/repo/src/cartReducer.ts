import type { Product } from './products';

export interface CartLine {
  product: Product;
  quantity: number;
}

export type CartState = CartLine[];

export type CartAction = { type: 'add'; product: Product };

export function cartReducer(state: CartState, action: CartAction): CartState {
  switch (action.type) {
    case 'add': {
      const existing = state.find((l) => l.product.id === action.product.id);
      if (existing) {
        return state.map((l) =>
          l.product.id === action.product.id ? { ...l, quantity: l.quantity + 1 } : l,
        );
      }
      return [...state, { product: action.product, quantity: 1 }];
    }
    default:
      return state;
  }
}

export function itemCount(state: CartState): number {
  return state.reduce((n, l) => n + l.quantity, 0);
}
