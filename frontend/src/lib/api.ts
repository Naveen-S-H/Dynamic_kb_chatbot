import type {
  ChatStreamEnd,
  ChatStreamEvent,
  ChatStreamMetadata,
} from "./types";

const RAW_BASE = process.env.NEXT_PUBLIC_API_BASE_URL ?? "http://localhost:8001";
export const API_BASE_URL = RAW_BASE.replace(/\/+$/, "");

export class ApiError extends Error {
  status: number;
  detail: unknown;

  constructor(message: string, status: number, detail?: unknown) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.detail = detail;
  }
}

async function _buildApiError(response: Response): Promise<ApiError> {
  const rawText = await response.text().catch(() => "");
  let parsed: unknown = null;
  let message = `Request failed (${response.status})`;

  if (rawText) {
    try {
      parsed = JSON.parse(rawText);
      if (parsed && typeof parsed === "object") {
        const record = parsed as Record<string, unknown>;
        if (typeof record.detail === "string" && record.detail.trim()) {
          message = record.detail;
        } else if (typeof record.message === "string" && record.message.trim()) {
          message = record.message;
        }
      }
    } catch {
      message = rawText.slice(0, 300);
    }
  }

  return new ApiError(message, response.status, parsed ?? rawText);
}

export async function apiRequest<T>(
  path: string,
  options: RequestInit = {}
): Promise<T> {
  const headers = new Headers(options.headers);
  const isFormData =
    typeof FormData !== "undefined" && options.body instanceof FormData;

  // Never force Content-Type on FormData; the browser must attach the multipart boundary.
  if (!isFormData && options.body !== undefined && !headers.has("Content-Type")) {
    headers.set("Content-Type", "application/json");
  }

  const response = await fetch(`${API_BASE_URL}${path}`, {
    ...options,
    headers,
    credentials: "include",
  });

  if (!response.ok) {
    throw await _buildApiError(response);
  }

  if (response.status === 204) {
    return undefined as T;
  }

  const text = await response.text();
  if (!text) {
    return undefined as T;
  }
  return JSON.parse(text) as T;
}

export interface StreamChatHandlers {
  onMetadata?: (event: ChatStreamMetadata) => void;
  onDelta?: (delta: string) => void;
  onError?: (message: string) => void;
  onEnd?: (event: ChatStreamEnd) => void;
}

function _dispatchLine(line: string, handlers: StreamChatHandlers): void {
  const trimmed = line.trim();
  if (!trimmed) return;

  const event = JSON.parse(trimmed) as ChatStreamEvent;
  if (event.type === "metadata") {
    handlers.onMetadata?.(event);
  } else if (event.type === "content") {
    handlers.onDelta?.(event.delta);
  } else if (event.type === "error") {
    handlers.onError?.(event.error);
  } else if (event.type === "end") {
    handlers.onEnd?.(event);
  }
}

export async function streamChat(
  path: string,
  body: unknown,
  handlers: StreamChatHandlers,
  signal?: AbortSignal
): Promise<void> {
  const response = await fetch(`${API_BASE_URL}${path}`, {
    method: "POST",
    credentials: "include",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
    signal,
  });

  if (!response.ok) {
    throw await _buildApiError(response);
  }

  if (!response.body) {
    throw new Error("Streaming response body is empty.");
  }

  const reader = response.body.getReader();
  const decoder = new TextDecoder("utf-8");
  let buffer = "";

  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;

      buffer += decoder.decode(value, { stream: true });
      const lines = buffer.split("\n");
      // Keep the trailing incomplete segment until the next TCP chunk arrives.
      buffer = lines.pop() ?? "";

      for (const line of lines) {
        _dispatchLine(line, handlers);
      }
    }

    buffer += decoder.decode();
    if (buffer.trim()) {
      _dispatchLine(buffer, handlers);
    }
  } finally {
    reader.releaseLock();
  }
}
