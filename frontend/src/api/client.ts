// How the UI calls the backend: request() and the error it throws.
import { apiFetch } from "../lib/connection";

export class ApiError extends Error {
  constructor(
    readonly status: number,
    message: string,
    // The response's `detail` when it is an object, such as {message, changes} from removing a worktree.
    readonly detail: Record<string, any> | null = null,
  ) {
    super(message);
  }
}

export async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await apiFetch(`/api${path}`, {
    ...init,
    headers: init?.body ? { "Content-Type": "application/json" } : undefined,
  });
  if (!response.ok) {
    const body = await response.json().catch(() => null);
    const detail = body?.detail && typeof body.detail === "object" && !Array.isArray(body.detail) ? body.detail : null;
    throw new ApiError(response.status, errorMessage(response, body), detail);
  }
  return response.status === 204 ? (undefined as T) : response.json();
}

export function errorMessage(response: Response, body: any): string {
  const detail = body?.detail;
  if (typeof detail === "string") return detail;
  if (typeof detail?.message === "string") return detail.message;
  // FastAPI validation errors: [{loc: [..., "field"], msg: "..."}]
  if (Array.isArray(detail)) {
    return detail.map((d: any) => `${d.loc?.at(-1) ?? "input"}: ${d.msg}`).join("; ");
  }
  return `Request failed (${response.status})`;
}
