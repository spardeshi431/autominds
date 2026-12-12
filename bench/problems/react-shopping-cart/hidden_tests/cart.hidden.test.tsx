import { afterEach, describe, expect, it } from 'vitest';
import * as matchers from '@testing-library/jest-dom/matchers';
import { cleanup, render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import App from '../src/App';

expect.extend(matchers);
afterEach(() => cleanup());

const add = async (user: ReturnType<typeof userEvent.setup>, name: string, times = 1) => {
  for (let i = 0; i < times; i++) {
    await user.click(screen.getByRole('button', { name: `Add ${name} to cart` }));
  }
};
const click = (user: ReturnType<typeof userEvent.setup>, name: string) =>
  user.click(screen.getByRole('button', { name }));

describe('quantity controls and totals', () => {
  it('shows an empty summary', () => {
    render(<App />);
    expect(screen.getByTestId('cart-subtotal')).toHaveTextContent('$0.00');
    expect(screen.getByTestId('cart-total')).toHaveTextContent('$0.00');
    expect(screen.queryByTestId('cart-discount')).not.toBeInTheDocument();
  });

  it('shows line total and cart total after adding', async () => {
    const user = userEvent.setup();
    render(<App />);
    await add(user, 'Mug', 2);
    await add(user, 'Notebook');
    expect(screen.getByTestId('line-total-1')).toHaveTextContent('$25.00');
    expect(screen.getByTestId('line-total-2')).toHaveTextContent('$4.00');
    expect(screen.getByTestId('cart-subtotal')).toHaveTextContent('$29.00');
    expect(screen.getByTestId('cart-total')).toHaveTextContent('$29.00');
  });

  it('increases quantity', async () => {
    const user = userEvent.setup();
    render(<App />);
    await add(user, 'Mug');
    await click(user, 'Increase quantity of Mug');
    await click(user, 'Increase quantity of Mug');
    expect(screen.getByTestId('quantity-1')).toHaveTextContent('3');
    expect(screen.getByTestId('line-total-1')).toHaveTextContent('$37.50');
    expect(screen.getByTestId('cart-count')).toHaveTextContent('3');
    expect(screen.getByTestId('cart-total')).toHaveTextContent('$37.50');
  });

  it('decreases quantity and disables decrease at 1', async () => {
    const user = userEvent.setup();
    render(<App />);
    await add(user, 'Backpack', 2);
    await click(user, 'Decrease quantity of Backpack');
    expect(screen.getByTestId('quantity-3')).toHaveTextContent('1');
    expect(screen.getByTestId('line-total-3')).toHaveTextContent('$40.00');
    expect(screen.getByRole('button', { name: 'Decrease quantity of Backpack' })).toBeDisabled();
    expect(screen.getByTestId('cart-count')).toHaveTextContent('1');
  });

  it('removes a line and updates totals', async () => {
    const user = userEvent.setup();
    render(<App />);
    await add(user, 'Mug');
    await add(user, 'Notebook', 2);
    await click(user, 'Remove Notebook');
    expect(screen.queryByTestId('cart-line-2')).not.toBeInTheDocument();
    expect(screen.getByTestId('cart-count')).toHaveTextContent('1');
    expect(screen.getByTestId('cart-total')).toHaveTextContent('$12.50');
  });

  it('shows the empty message after removing the last line', async () => {
    const user = userEvent.setup();
    render(<App />);
    await add(user, 'Mug');
    await click(user, 'Remove Mug');
    expect(screen.getByText('Your cart is empty.')).toBeInTheDocument();
    expect(screen.getByTestId('cart-total')).toHaveTextContent('$0.00');
  });

  it('keeps buttons inside their own line', async () => {
    const user = userEvent.setup();
    render(<App />);
    await add(user, 'Mug');
    await add(user, 'Notebook');
    const line = screen.getByTestId('cart-line-2');
    await user.click(within(line).getByRole('button', { name: 'Increase quantity of Notebook' }));
    expect(screen.getByTestId('quantity-2')).toHaveTextContent('2');
    expect(screen.getByTestId('quantity-1')).toHaveTextContent('1');
  });
});

describe('coupon code', () => {
  it('applies SAVE10', async () => {
    const user = userEvent.setup();
    render(<App />);
    await add(user, 'Mug', 3);
    await user.type(screen.getByLabelText('Coupon code'), 'SAVE10');
    await click(user, 'Apply');
    expect(screen.getByRole('status')).toHaveTextContent('Coupon SAVE10 applied');
    expect(screen.getByTestId('cart-subtotal')).toHaveTextContent('$37.50');
    expect(screen.getByTestId('cart-discount')).toHaveTextContent('-$3.75');
    expect(screen.getByTestId('cart-total')).toHaveTextContent('$33.75');
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });

  it('rejects an invalid code', async () => {
    const user = userEvent.setup();
    render(<App />);
    await add(user, 'Mug');
    await user.type(screen.getByLabelText('Coupon code'), 'BOGUS');
    await click(user, 'Apply');
    expect(screen.getByRole('alert')).toHaveTextContent('Invalid coupon code');
    expect(screen.getByTestId('cart-total')).toHaveTextContent('$12.50');
    expect(screen.queryByTestId('cart-discount')).not.toBeInTheDocument();
  });

  it('rejects an empty code', async () => {
    const user = userEvent.setup();
    render(<App />);
    await click(user, 'Apply');
    expect(screen.getByRole('alert')).toHaveTextContent('Invalid coupon code');
  });

  it('discount follows later cart changes', async () => {
    const user = userEvent.setup();
    render(<App />);
    await add(user, 'Backpack');
    await user.type(screen.getByLabelText('Coupon code'), 'SAVE10');
    await click(user, 'Apply');
    expect(screen.getByTestId('cart-total')).toHaveTextContent('$36.00');
    await click(user, 'Increase quantity of Backpack');
    expect(screen.getByTestId('cart-discount')).toHaveTextContent('-$8.00');
    expect(screen.getByTestId('cart-total')).toHaveTextContent('$72.00');
    await click(user, 'Remove Backpack');
    expect(screen.getByTestId('cart-total')).toHaveTextContent('$0.00');
  });
});

describe('change request: max quantity 5', () => {
  it('disables increase at 5', async () => {
    const user = userEvent.setup();
    render(<App />);
    await add(user, 'Mug');
    for (let i = 0; i < 4; i++) await click(user, 'Increase quantity of Mug');
    expect(screen.getByTestId('quantity-1')).toHaveTextContent('5');
    expect(screen.getByRole('button', { name: 'Increase quantity of Mug' })).toBeDisabled();
    expect(screen.getByTestId('line-total-1')).toHaveTextContent('$62.50');
    expect(screen.getByTestId('cart-count')).toHaveTextContent('5');
  });

  it('disables Add at 5 and never exceeds 5', async () => {
    const user = userEvent.setup();
    render(<App />);
    await add(user, 'Notebook', 5);
    expect(screen.getByRole('button', { name: 'Add Notebook to cart' })).toBeDisabled();
    await user.click(screen.getByRole('button', { name: 'Add Notebook to cart' }));
    expect(screen.getByTestId('quantity-2')).toHaveTextContent('5');
    expect(screen.getByTestId('cart-count')).toHaveTextContent('5');
    expect(screen.getByRole('button', { name: 'Add Mug to cart' })).toBeEnabled();
  });

  it('re-enables buttons after decreasing', async () => {
    const user = userEvent.setup();
    render(<App />);
    await add(user, 'Mug', 5);
    await click(user, 'Decrease quantity of Mug');
    expect(screen.getByRole('button', { name: 'Increase quantity of Mug' })).toBeEnabled();
    expect(screen.getByRole('button', { name: 'Add Mug to cart' })).toBeEnabled();
  });

  it('keeps coupon maths at the cap', async () => {
    const user = userEvent.setup();
    render(<App />);
    await add(user, 'Mug', 5);
    await user.type(screen.getByLabelText('Coupon code'), 'SAVE10');
    await click(user, 'Apply');
    expect(screen.getByTestId('cart-discount')).toHaveTextContent('-$6.25');
    expect(screen.getByTestId('cart-total')).toHaveTextContent('$56.25');
  });
});
