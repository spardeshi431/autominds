import { useReducer } from 'react';
import ProductList from './components/ProductList';
import Cart from './components/Cart';
import { cartReducer } from './cartReducer';

export default function App() {
  const [lines, dispatch] = useReducer(cartReducer, []);
  return (
    <main>
      <h1>Shop</h1>
      <ProductList onAdd={(product) => dispatch({ type: 'add', product })} />
      <Cart lines={lines} />
    </main>
  );
}
