import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { BrowserRouter } from "react-router-dom";
import { App } from "./App";
import { I18nProvider } from "./i18n";
import { ErrorBoundary } from "./components/ErrorBoundary";
import { installChunkLoadRecovery } from "./lib/chunkReload";
import "./styles.css";

// 路由级 lazy() chunk 发版后失效会白屏：React 挂载前注册一次自动恢复（单次限流）
installChunkLoadRecovery();

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      // 离线时立即失败，联网后不自动补发（避免管理操作被意外重放）
      networkMode: "always",
      refetchOnReconnect: false,
      retry: false,
    },
    mutations: { networkMode: "always" },
  },
});

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <QueryClientProvider client={queryClient}>
      <BrowserRouter>
        <ErrorBoundary>
          <I18nProvider>
            <App />
          </I18nProvider>
        </ErrorBoundary>
      </BrowserRouter>
    </QueryClientProvider>
  </StrictMode>,
);
