const BASE = "/api/v1";

export const DEFAULT_API_TIMEOUT_MS = 30_000;
export const DEFAULT_TRANSFER_TIMEOUT_MS = 300_000;

export type ApiOptions = {
  signal?: AbortSignal;
  timeoutMs?: number;
  fetchImpl?: typeof fetch;
};

export function isAbortError(error: unknown): boolean {
  return error instanceof Error && error.name === "AbortError";
}

function makeAbortError(): Error {
  const err = new Error("Aborted");
  err.name = "AbortError";
  return err;
}

export async function api<T>(
  path: string,
  method = "GET",
  body?: unknown,
  options: ApiOptions = {},
): Promise<T> {
  const form = body instanceof FormData;
  const normalizedMethod = method.toUpperCase();
  const {
    signal: externalSignal,
    timeoutMs = form ? DEFAULT_TRANSFER_TIMEOUT_MS : DEFAULT_API_TIMEOUT_MS,
    fetchImpl = fetch,
  } = options;
  const maxAttempts = normalizedMethod === "GET" ? 2 : 1;

  for (let attempt = 0; attempt < maxAttempts; attempt += 1) {
    if (externalSignal?.aborted) {
      throw makeAbortError();
    }
    const controller = new AbortController();
    let timedOut = false;
    const onExternalAbort = () => controller.abort();
    externalSignal?.addEventListener("abort", onExternalAbort, { once: true });
    const timer = globalThis.setTimeout(() => {
      timedOut = true;
      controller.abort();
    }, timeoutMs);
    try {
      const response = await fetchImpl(BASE + path, {
        method: normalizedMethod,
        headers:
          body && !form ? { "Content-Type": "application/json" } : undefined,
        body:
          body === undefined ? undefined : form ? body : JSON.stringify(body),
        signal: controller.signal,
        cache: "no-store",
      });
      if (!response.ok) {
        const data = await response
          .json()
          .catch(() => ({ message: `服务请求失败 (${response.status})` }));
        throw new Error(data.message || "请求失败");
      }
      return response.json();
    } catch (error) {
      if (externalSignal?.aborted) {
        throw makeAbortError();
      }
      if (timedOut) {
        throw new Error(
          normalizedMethod === "GET"
            ? "请求超时，本地服务可能处于空闲断连状态，请重试。"
            : "操作请求超时，请先刷新核对服务端状态后再决定是否重试。",
        );
      }
      // Retry once transparently when an idle HTTP/1.1 keep-alive socket resets on GET.
      if (
        attempt === 0 &&
        normalizedMethod === "GET" &&
        error instanceof TypeError
      ) {
        continue;
      }
      throw error;
    } finally {
      globalThis.clearTimeout(timer);
      externalSignal?.removeEventListener("abort", onExternalAbort);
    }
  }
  throw new Error("请求失败");
}

export async function download(
  path: string,
  name: string,
  method = "GET",
  options: ApiOptions = {},
) {
  if (method.toUpperCase() === "GET") {
    const a = document.createElement("a");
    a.href = BASE + path;
    a.download = name;
    a.click();
    return;
  }
  const {
    signal: externalSignal,
    timeoutMs = DEFAULT_TRANSFER_TIMEOUT_MS,
    fetchImpl = fetch,
  } = options;
  if (externalSignal?.aborted) {
    throw makeAbortError();
  }
  const controller = new AbortController();
  let timedOut = false;
  const onExternalAbort = () => controller.abort();
  externalSignal?.addEventListener("abort", onExternalAbort, { once: true });
  const timer = globalThis.setTimeout(() => {
    timedOut = true;
    controller.abort();
  }, timeoutMs);
  let r: Response;
  try {
    r = await fetchImpl(BASE + path, {
      method,
      signal: controller.signal,
      cache: "no-store",
    });
  } catch (error) {
    if (externalSignal?.aborted) throw makeAbortError();
    if (timedOut) throw new Error("下载超时，请确认后端在线后重试。");
    throw error;
  } finally {
    globalThis.clearTimeout(timer);
    externalSignal?.removeEventListener("abort", onExternalAbort);
  }
  if (!r.ok) throw new Error("下载失败，请确认后端在线。");
  const url = URL.createObjectURL(await r.blob());
  const a = document.createElement("a");
  a.href = url;
  a.download = name;
  a.click();
  setTimeout(() => URL.revokeObjectURL(url), 5000);
}
