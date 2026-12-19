"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { FormEvent, KeyboardEvent, useCallback, useEffect, useRef, useState } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import {
  ExternalLink,
  LogOut,
  MessageSquarePlus,
  Send,
  Shield,
  Square,
  ThumbsDown,
  ThumbsUp,
  Trash2,
} from "lucide-react";

import { ApiError, apiRequest, streamChat } from "@/lib/api";
import type { ChatMessageItem, ChatSession, Citation, User } from "@/lib/types";

function isSafeHttpUrl(raw: string): boolean {
  return /^https?:\/\//i.test(raw.trim());
}

export default function ChatPage() {
  const router = useRouter();
  const [user, setUser] = useState<User | null>(null);
  const [sessions, setSessions] = useState<ChatSession[]>([]);
  const [activeConvId, setActiveConvId] = useState<string | null>(null);
  const [messages, setMessages] = useState<ChatMessageItem[]>([]);
  const [input, setInput] = useState("");
  const [streaming, setStreaming] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const abortRef = useRef<AbortController | null>(null);
  const bottomRef = useRef<HTMLDivElement | null>(null);

  const loadSessions = useCallback(async () => {
    const list = await apiRequest<ChatSession[]>("/chat/sessions");
    setSessions(list);
  }, []);

  useEffect(() => {
    let active = true;
    (async () => {
      try {
        const me = await apiRequest<User>("/auth/me");
        if (!active) return;
        setUser(me);
        await loadSessions();
      } catch (err) {
        if (!active) return;
        if (err instanceof ApiError && err.status === 401) {
          router.replace("/login");
        } else {
          setError("Failed to initialize chat session.");
        }
      }
    })();

    return () => {
      active = false;
      abortRef.current?.abort();
    };
  }, [loadSessions, router]);

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages, streaming]);

  async function selectSession(convId: string) {
    if (streaming) {
      abortRef.current?.abort();
    }
    setError(null);
    setActiveConvId(convId);
    try {
      const data = await apiRequest<{ conversation: ChatSession; messages: ChatMessageItem[] }>(
        `/chat/sessions/${convId}`
      );
      setMessages(data.messages);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not load conversation.");
    }
  }

  function startNewChat() {
    if (streaming) {
      abortRef.current?.abort();
    }
    setActiveConvId(null);
    setMessages([]);
    setError(null);
  }

  async function deleteSession(convId: string) {
    try {
      await apiRequest(`/chat/sessions/${convId}`, { method: "DELETE" });
      setSessions((prev) => prev.filter((s) => s.id !== convId));
      if (activeConvId === convId) {
        setActiveConvId(null);
        setMessages([]);
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to delete conversation.");
    }
  }

  async function handleFeedback(messageId: string, rating: "up" | "down") {
    try {
      await apiRequest(`/chat/messages/${messageId}/feedback`, {
        method: "POST",
        body: JSON.stringify({ rating, comment: "" }),
      });
      setMessages((prev) =>
        prev.map((m) => (m.id === messageId ? { ...m, feedback: { rating, comment: "" } } : m))
      );
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to save feedback.");
    }
  }

  async function handleLogout() {
    abortRef.current?.abort();
    await apiRequest("/auth/logout", { method: "POST" }).catch(() => undefined);
    router.replace("/login");
  }

  async function sendMessage() {
    const trimmed = input.trim();
    if (!trimmed || streaming) return;

    setError(null);
    setInput("");
    setStreaming(true);

    const wasNew = activeConvId === null;
    const tempUserId = `temp-user-${Date.now()}`;
    const tempAssistantId = `temp-assistant-${Date.now()}`;

    setMessages((prev) => [
      ...prev,
      {
        id: tempUserId,
        conversation_id: activeConvId ?? "pending",
        role: "user",
        content: trimmed,
        citations: [],
        tools_used: [],
        created_at: new Date().toISOString(),
      },
      {
        id: tempAssistantId,
        conversation_id: activeConvId ?? "pending",
        role: "assistant",
        content: "",
        citations: [],
        tools_used: [],
        created_at: new Date().toISOString(),
      },
    ]);

    const controller = new AbortController();
    abortRef.current = controller;

    let resolvedConvId = activeConvId;
    let streamErrored = false;

    try {
      await streamChat(
        "/chat/send",
        { message: trimmed, conversation_id: activeConvId },
        {
          onMetadata(meta) {
            resolvedConvId = meta.conversation_id;
            setActiveConvId(meta.conversation_id);
            setMessages((prev) =>
              prev.map((m) =>
                m.id === tempAssistantId
                  ? {
                      ...m,
                      id: meta.message_id,
                      conversation_id: meta.conversation_id,
                      citations: meta.citations,
                      tools_used: meta.tools_used,
                      abstained: meta.abstained,
                    }
                  : m.id === tempUserId
                  ? { ...m, conversation_id: meta.conversation_id }
                  : m
              )
            );
          },
          onDelta(delta) {
            setMessages((prev) => {
              const next = [...prev];
              const lastIdx = next.length - 1;
              if (lastIdx >= 0 && next[lastIdx].role === "assistant") {
                next[lastIdx] = {
                  ...next[lastIdx],
                  content: next[lastIdx].content + delta,
                };
              }
              return next;
            });
          },
          onError(msg) {
            streamErrored = true;
            setError(msg);
          },
          onEnd(endEvt) {
            if (endEvt.errored) streamErrored = true;
          },
        },
        controller.signal
      );

      if (wasNew && resolvedConvId && !streamErrored) {
        await apiRequest(`/chat/sessions/${resolvedConvId}/title`, {
          method: "POST",
        }).catch(() => undefined);
      }
      await loadSessions();
    } catch (err) {
      if (err instanceof DOMException && err.name === "AbortError") {
        // User stopped generation intentionally; keep partial assistant text.
        await loadSessions().catch(() => undefined);
      } else if (err instanceof ApiError && err.status === 401) {
        router.replace("/login");
      } else {
        setError(err instanceof Error ? err.message : "Streaming failed.");
      }
    } finally {
      abortRef.current = null;
      setStreaming(false);
    }
  }

  function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    void sendMessage();
  }

  function handleKeyDown(event: KeyboardEvent<HTMLTextAreaElement>) {
    if (event.key === "Enter" && !event.shiftKey) {
      event.preventDefault();
      void sendMessage();
    }
  }

  if (!user) {
    return (
      <main className="flex min-h-screen items-center justify-center bg-slate-50 text-sm text-slate-500">
        Loading workspace...
      </main>
    );
  }

  return (
    <div className="flex h-screen bg-slate-50 text-slate-900">
      {/* Sidebar */}
      <aside className="flex w-72 flex-col border-r border-slate-200 bg-white">
        <div className="flex items-center justify-between border-b border-slate-200 px-4 py-3">
          <span className="text-sm font-semibold">Knowledge Chat</span>
          <button
            type="button"
            onClick={startNewChat}
            className="inline-flex items-center gap-1 rounded-md border border-slate-300 px-2.5 py-1 text-xs font-medium hover:bg-slate-100"
          >
            <MessageSquarePlus className="h-3.5 w-3.5" />
            New
          </button>
        </div>

        <div className="flex-1 overflow-y-auto p-2 space-y-1">
          {sessions.length === 0 ? (
            <p className="px-3 py-4 text-xs text-slate-400">No conversations yet.</p>
          ) : (
            sessions.map((session) => (
              <div
                key={session.id}
                className={`group flex items-center justify-between rounded-lg px-3 py-2 text-sm ${
                  activeConvId === session.id
                    ? "bg-slate-900 text-white"
                    : "text-slate-700 hover:bg-slate-100"
                }`}
              >
                <button
                  type="button"
                  onClick={() => void selectSession(session.id)}
                  className="flex-1 truncate text-left"
                >
                  {session.title}
                </button>
                <button
                  type="button"
                  aria-label="Delete conversation"
                  onClick={() => void deleteSession(session.id)}
                  className={`ml-2 opacity-70 hover:opacity-100 ${
                    activeConvId === session.id ? "text-slate-200" : "text-slate-400"
                  }`}
                >
                  <Trash2 className="h-3.5 w-3.5" />
                </button>
              </div>
            ))
          )}
        </div>

        <div className="border-t border-slate-200 p-3 space-y-2">
          <div className="truncate text-xs text-slate-500">
            Signed in as <span className="font-medium text-slate-800">{user.email}</span>
          </div>
          <div className="flex items-center gap-2">
            {user.role === "admin" && (
              <Link
                href="/admin/sources"
                className="inline-flex flex-1 items-center justify-center gap-1 rounded-md border border-slate-300 px-2.5 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-100"
              >
                <Shield className="h-3.5 w-3.5" />
                Admin
              </Link>
            )}
            <button
              type="button"
              onClick={() => void handleLogout()}
              className="inline-flex flex-1 items-center justify-center gap-1 rounded-md border border-slate-300 px-2.5 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-100"
            >
              <LogOut className="h-3.5 w-3.5" />
              Logout
            </button>
          </div>
        </div>
      </aside>

      {/* Main chat area */}
      <main className="flex flex-1 flex-col">
        <div className="flex-1 overflow-y-auto px-6 py-6">
          <div className="mx-auto max-w-3xl space-y-5">
            {messages.length === 0 && (
              <div className="rounded-xl border border-dashed border-slate-300 bg-white p-8 text-center">
                <h2 className="text-base font-semibold text-slate-900">
                  Ask anything from your Knowledge Base
                </h2>
                <p className="mt-1 text-sm text-slate-500">
                  Answers stream in real time with verified source citations or honest refusal when
                  documentation is missing.
                </p>
              </div>
            )}

            {messages.map((msg) => (
              <div
                key={msg.id}
                className={`flex ${msg.role === "user" ? "justify-end" : "justify-start"}`}
              >
                <div
                  className={`max-w-[85%] rounded-xl px-4 py-3 text-sm ${
                    msg.role === "user"
                      ? "bg-slate-900 text-white"
                      : "border border-slate-200 bg-white text-slate-800 shadow-xs"
                  }`}
                >
                  {msg.role === "user" ? (
                    <p className="whitespace-pre-wrap">{msg.content}</p>
                  ) : (
                    <>
                      <div className="markdown-body max-w-none text-slate-800">
                        {msg.content ? (
                          <ReactMarkdown remarkPlugins={[remarkGfm]}>{msg.content}</ReactMarkdown>
                        ) : (
                          <span className="text-slate-400">Thinking...</span>
                        )}
                      </div>

                      {msg.citations && msg.citations.length > 0 && (
                        <div className="mt-3 border-t border-slate-100 pt-2">
                          <div className="mb-1.5 text-xs font-medium text-slate-500">Sources</div>
                          <div className="flex flex-wrap gap-1.5">
                            {msg.citations.map((cit: Citation, idx: number) =>
                              isSafeHttpUrl(cit.url) ? (
                                <a
                                  key={`${cit.url}-${idx}`}
                                  href={cit.url}
                                  target="_blank"
                                  rel="noopener noreferrer"
                                  title={cit.heading_path || cit.title}
                                  className="inline-flex items-center gap-1 rounded-full border border-slate-200 bg-slate-50 px-2.5 py-0.5 text-xs text-slate-700 hover:bg-slate-100"
                                >
                                  <span className="max-w-[200px] truncate">{cit.title}</span>
                                  <span className="text-slate-400">({cit.score.toFixed(2)})</span>
                                  <ExternalLink className="h-3 w-3 shrink-0" />
                                </a>
                              ) : (
                                <span
                                  key={`${cit.url}-${idx}`}
                                  className="inline-flex items-center gap-1 rounded-full border border-slate-200 bg-slate-50 px-2.5 py-0.5 text-xs text-slate-700"
                                >
                                  {cit.title}
                                </span>
                              )
                            )}
                          </div>
                        </div>
                      )}

                      {!msg.id.startsWith("temp-") && msg.content && (
                        <div className="mt-2 flex items-center gap-2 text-slate-400">
                          <button
                            type="button"
                            aria-label="Thumbs up"
                            onClick={() => void handleFeedback(msg.id, "up")}
                            className={`rounded p-1 hover:bg-slate-100 ${
                              msg.feedback?.rating === "up" ? "text-emerald-600" : ""
                            }`}
                          >
                            <ThumbsUp className="h-3.5 w-3.5" />
                          </button>
                          <button
                            type="button"
                            aria-label="Thumbs down"
                            onClick={() => void handleFeedback(msg.id, "down")}
                            className={`rounded p-1 hover:bg-slate-100 ${
                              msg.feedback?.rating === "down" ? "text-red-600" : ""
                            }`}
                          >
                            <ThumbsDown className="h-3.5 w-3.5" />
                          </button>
                        </div>
                      )}
                    </>
                  )}
                </div>
              </div>
            ))}
            <div ref={bottomRef} />
          </div>
        </div>

        <div className="border-t border-slate-200 bg-white px-6 py-3">
          <div className="mx-auto max-w-3xl">
            {error && (
              <div className="mb-2 rounded-lg border border-red-200 bg-red-50 px-3 py-1.5 text-xs text-red-700">
                {error}
              </div>
            )}
            <form onSubmit={handleSubmit} className="flex items-end gap-2">
              <textarea
                rows={1}
                value={input}
                onChange={(e) => setInput(e.target.value)}
                onKeyDown={handleKeyDown}
                placeholder="Ask a question about your knowledge base..."
                className="flex-1 resize-none rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-slate-900 focus:outline-none"
              />
              {streaming ? (
                <button
                  type="button"
                  onClick={() => abortRef.current?.abort()}
                  className="inline-flex items-center gap-1.5 rounded-lg bg-red-600 px-4 py-2 text-sm font-medium text-white hover:bg-red-700"
                >
                  <Square className="h-3.5 w-3.5" />
                  Stop
                </button>
              ) : (
                <button
                  type="submit"
                  disabled={!input.trim()}
                  className="inline-flex items-center gap-1.5 rounded-lg bg-slate-900 px-4 py-2 text-sm font-medium text-white hover:bg-slate-800 disabled:cursor-not-allowed disabled:opacity-50"
                >
                  <Send className="h-3.5 w-3.5" />
                  Send
                </button>
              )}
            </form>
          </div>
        </div>
      </main>
    </div>
  );
}
