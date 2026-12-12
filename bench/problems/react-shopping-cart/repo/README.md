# Shopping cart

Small React 18 + TypeScript + Vite storefront. Products come from a static module
(`src/products.ts`), the cart state lives in a reducer (`src/cartReducer.ts`).

## Install
    npm ci

## Test
    npm test             # vitest + Testing Library, jsdom

## Run
    PORT=5173 npm start  # vite dev server, honours $PORT, default 5173
    npm run build        # type-check + production build into dist/
