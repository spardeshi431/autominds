import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import App from '../src/App';

describe('cart basics', () => {
  it('lists products with formatted prices', () => {
    render(<App />);
    expect(screen.getByTestId('product-1')).toHaveTextContent('Mug');
    expect(screen.getByTestId('product-1')).toHaveTextContent('$12.50');
  });

  it('starts empty', () => {
    render(<App />);
    expect(screen.getByTestId('cart-count')).toHaveTextContent('0');
    expect(screen.getByText('Your cart is empty.')).toBeInTheDocument();
  });

  it('adds items and merges repeated adds into one line', async () => {
    const user = userEvent.setup();
    render(<App />);
    await user.click(screen.getByRole('button', { name: 'Add Mug to cart' }));
    await user.click(screen.getByRole('button', { name: 'Add Mug to cart' }));
    await user.click(screen.getByRole('button', { name: 'Add Notebook to cart' }));
    expect(screen.getByTestId('cart-count')).toHaveTextContent('3');
    expect(screen.getByTestId('quantity-1')).toHaveTextContent('2');
    expect(screen.getByTestId('quantity-2')).toHaveTextContent('1');
  });
});
