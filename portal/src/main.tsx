import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { BrowserRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { SunsetProvider } from "@coditas-ai/sunset-ui";
import App from "./App";
import "@coditas-ai/sunset-ui/styles.css";
import "@coditas-ai/sunset-ui/base.css";
import "./theme.css"; // last, so our classes win over base.css

const client = new QueryClient({ defaultOptions: { queries: { staleTime: 2000, retry: 1 } } });

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <QueryClientProvider client={client}>
      <BrowserRouter>
        <SunsetProvider theme="light">
          <App />
        </SunsetProvider>
      </BrowserRouter>
    </QueryClientProvider>
  </StrictMode>,
);
