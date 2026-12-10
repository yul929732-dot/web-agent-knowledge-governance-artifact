import type { components } from "./generated";
export type DTO<K extends keyof components["schemas"]> =
  components["schemas"][K];
/** Fallback key used when the error body is unreadable; the UI translates it. */
export const REQUEST_FAILED_KEY = "client.requestFailed";
export class ApiError extends Error {
  constructor(
    public code: string,
    message: string,
    public requestId: string | null,
  ) {
    super(message);
  }
}
export async function request<T>(
  path: string,
  signal?: AbortSignal,
  body?: unknown,
  requestId: string = crypto.randomUUID(),
): Promise<T> {
  const response = await fetch(`/api/v1${path}`, {
    signal,
    method: body === undefined ? "GET" : "POST",
    headers: {
      "X-Request-ID": requestId,
      ...(body === undefined ? {} : { "Content-Type": "application/json" }),
    },
    ...(body === undefined ? {} : { body: JSON.stringify(body) }),
  });
  if (!response.ok) {
    const error = (await response
      .json()
      .catch(() => null)) as DTO<"ErrorView"> | null;
    throw new ApiError(
      error?.code ?? String(response.status),
      error?.message ?? REQUEST_FAILED_KEY,
      error?.request_id ?? response.headers.get("X-Request-ID"),
    );
  }
  return (await response.json()) as T;
}
export function artifactUrl(run: string, id: string) {
  return `/api/v1/runs/${encodeURIComponent(run)}/artifacts/${encodeURIComponent(id)}`;
}
export const terminal = (job: DTO<"JobView">) =>
  !["queued", "running"].includes(job.status);
