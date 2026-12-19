"use client";

import { FormEvent, useCallback, useEffect, useRef, useState } from "react";
import { RefreshCw, Save, Trash2 } from "lucide-react";

import { apiRequest } from "@/lib/api";
import type { ChunkItem, DocumentItem, SourceItem } from "@/lib/types";

type SourceTab = "url" | "sitemap" | "pdf" | "text";

export default function AdminSourcesPage() {
  const [tab, setTab] = useState<SourceTab>("url");
  const [name, setName] = useState("");
  const [url, setUrl] = useState("");
  const [crawl, setCrawl] = useState(false);
  const [rawText, setRawText] = useState("");
  const [pdfFile, setPdfFile] = useState<File | null>(null);
  const fileInputRef = useRef<HTMLInputElement | null>(null);

  const [sources, setSources] = useState<SourceItem[]>([]);
  const [selectedSourceId, setSelectedSourceId] = useState<string | null>(null);
  const [documents, setDocuments] = useState<DocumentItem[]>([]);
  const [selectedDocId, setSelectedDocId] = useState<string | null>(null);
  const [chunks, setChunks] = useState<ChunkItem[]>([]);
  const [editingChunkId, setEditingChunkId] = useState<string | null>(null);
  const [editingText, setEditingText] = useState("");

  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const loadSources = useCallback(async () => {
    const list = await apiRequest<SourceItem[]>("/admin/sources");
    setSources(list);
  }, []);

  useEffect(() => {
    let active = true;
    (async () => {
      try {
        const list = await apiRequest<SourceItem[]>("/admin/sources");
        if (!active) return;
        setSources(list);
      } catch (err) {
        if (!active) return;
        setError(err instanceof Error ? err.message : "Failed to load sources.");
      }
    })();
    return () => {
      active = false;
    };
  }, []);

  const hasPending = sources.some(
    (s) => s.status === "pending" || s.status === "processing"
  );

  useEffect(() => {
    if (!hasPending) return;
    const timer = setInterval(() => {
      void loadSources();
    }, 2500);
    return () => clearInterval(timer);
  }, [hasPending, loadSources]);

  async function handleCreateSource(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setError(null);
    setSubmitting(true);

    try {
      if (tab === "pdf") {
        const selectedFile = pdfFile ?? fileInputRef.current?.files?.[0] ?? null;
        if (!selectedFile) {
          setError("Please select a PDF file using the Choose File button below.");
          return;
        }
        const form = new FormData();
        form.append("type", "pdf");
        form.append("name", name);
        form.append("file", selectedFile);
        await apiRequest<SourceItem>("/admin/sources", {
          method: "POST",
          body: form,
        });
      } else {
        await apiRequest<SourceItem>("/admin/sources", {
          method: "POST",
          body: JSON.stringify({
            type: tab,
            name,
            url: tab === "url" || tab === "sitemap" ? url : undefined,
            raw_text: tab === "text" ? rawText : undefined,
            crawl: tab === "url" ? crawl : false,
          }),
        });
      }

      setName("");
      setUrl("");
      setRawText("");
      setPdfFile(null);
      if (fileInputRef.current) {
        fileInputRef.current.value = "";
      }
      await loadSources();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to create source.");
    } finally {
      setSubmitting(false);
    }
  }

  async function handleResync(sourceId: string) {
    setError(null);
    try {
      await apiRequest(`/admin/sources/${sourceId}/sync`, { method: "POST" });
      await loadSources();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Re-sync failed.");
    }
  }

  async function handleDeleteSource(sourceId: string) {
    setError(null);
    try {
      await apiRequest(`/admin/sources/${sourceId}`, { method: "DELETE" });
      if (selectedSourceId === sourceId) {
        setSelectedSourceId(null);
        setDocuments([]);
        setSelectedDocId(null);
        setChunks([]);
      }
      await loadSources();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Delete failed.");
    }
  }

  async function inspectDocuments(sourceId: string) {
    setError(null);
    setSelectedSourceId(sourceId);
    setSelectedDocId(null);
    setChunks([]);
    try {
      const docs = await apiRequest<DocumentItem[]>(`/admin/sources/${sourceId}/documents`);
      setDocuments(docs);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load documents.");
    }
  }

  async function inspectChunks(documentId: string) {
    setError(null);
    setSelectedDocId(documentId);
    setEditingChunkId(null);
    try {
      const list = await apiRequest<ChunkItem[]>(`/admin/documents/${documentId}/chunks`);
      setChunks(list);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load chunks.");
    }
  }

  async function toggleChunkActive(chunk: ChunkItem) {
    setError(null);
    try {
      const updated = await apiRequest<ChunkItem>(`/admin/chunks/${chunk.point_id}`, {
        method: "PATCH",
        body: JSON.stringify({ is_active: !chunk.is_active }),
      });
      setChunks((prev) => prev.map((c) => (c.point_id === updated.point_id ? updated : c)));
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to toggle chunk.");
    }
  }

  async function saveChunkText(pointId: string) {
    setError(null);
    try {
      const updated = await apiRequest<ChunkItem>(`/admin/chunks/${pointId}`, {
        method: "PATCH",
        body: JSON.stringify({ text: editingText }),
      });
      setChunks((prev) => prev.map((c) => (c.point_id === updated.point_id ? updated : c)));
      setEditingChunkId(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to update chunk.");
    }
  }

  async function deleteChunk(pointId: string) {
    setError(null);
    try {
      await apiRequest(`/admin/chunks/${pointId}`, { method: "DELETE" });
      setChunks((prev) => prev.filter((c) => c.point_id !== pointId));
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to delete chunk.");
    }
  }

  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-xl font-semibold">Knowledge Base Sources</h1>
        <p className="text-sm text-slate-500">
          Add URLs, sitemaps, PDFs, or plain text, then inspect and edit indexed Qdrant chunks.
        </p>
      </div>

      {error && (
        <div className="rounded-lg border border-red-200 bg-red-50 px-3 py-2 text-sm text-red-700">
          {error}
        </div>
      )}

      {/* Add Source Card */}
      <section className="rounded-xl border border-slate-200 bg-white p-5">
        <div className="flex flex-wrap gap-2 border-b border-slate-200 pb-3">
          {(["url", "sitemap", "pdf", "text"] as SourceTab[]).map((t) => (
            <button
              key={t}
              type="button"
              onClick={() => {
                setTab(t);
                setError(null);
              }}
              className={`rounded-lg px-3 py-1.5 text-xs font-medium uppercase ${
                tab === t
                  ? "bg-slate-900 text-white"
                  : "border border-slate-300 text-slate-700 hover:bg-slate-100"
              }`}
            >
              {t}
            </button>
          ))}
        </div>

        <form onSubmit={handleCreateSource} className="mt-4 space-y-3">
          <div>
            <label className="block text-xs font-medium text-slate-700">Source Name</label>
            <input
              type="text"
              required
              value={name}
              onChange={(e) => setName(e.target.value)}
              placeholder="e.g., Product Docs"
              className="mt-1 w-full rounded-lg border border-slate-300 px-3 py-2 text-sm"
            />
          </div>

          {(tab === "url" || tab === "sitemap") && (
            <div>
              <label className="block text-xs font-medium text-slate-700">
                {tab === "sitemap" ? "Sitemap XML URL" : "Target URL"}
              </label>
              <input
                type="url"
                required
                value={url}
                onChange={(e) => setUrl(e.target.value)}
                placeholder={
                  tab === "sitemap"
                    ? "https://docs.example.com/sitemap.xml"
                    : "https://docs.example.com/guide"
                }
                className="mt-1 w-full rounded-lg border border-slate-300 px-3 py-2 text-sm"
              />
              {tab === "url" && (
                <label className="mt-2 inline-flex items-center gap-2 text-xs text-slate-700">
                  <input
                    type="checkbox"
                    checked={crawl}
                    onChange={(e) => setCrawl(e.target.checked)}
                  />
                  Crawl same-domain links recursively
                </label>
              )}
            </div>
          )}

          {tab === "pdf" && (
            <div>
              <label htmlFor="pdf-upload" className="block text-xs font-medium text-slate-700">
                PDF File
              </label>
              <div
                onDragOver={(e) => e.preventDefault()}
                onDrop={(e) => {
                  e.preventDefault();
                  const dropped = e.dataTransfer.files?.[0] ?? null;
                  if (dropped) {
                    setPdfFile(dropped);
                    setError(null);
                  }
                }}
                className="mt-1 rounded-lg border border-dashed border-slate-300 bg-slate-50 p-3"
              >
                <input
                  id="pdf-upload"
                  ref={fileInputRef}
                  type="file"
                  accept=".pdf,application/pdf"
                  onChange={(e) => {
                    setPdfFile(e.target.files?.[0] ?? null);
                    setError(null);
                  }}
                  className="block w-full cursor-pointer text-sm text-slate-700 file:mr-3 file:cursor-pointer file:rounded-md file:border file:border-slate-300 file:bg-white file:px-3 file:py-1.5 file:text-xs file:font-medium file:text-slate-800 hover:file:bg-slate-100"
                />
                {pdfFile ? (
                  <p className="mt-2 text-xs font-medium text-emerald-700">
                    Selected: {pdfFile.name} ({(pdfFile.size / 1024).toFixed(1)} KB)
                  </p>
                ) : (
                  <p className="mt-1.5 text-xs text-slate-500">
                    Click &ldquo;Choose File&rdquo; or drag &amp; drop a `.pdf` file here (max 10 MB).
                  </p>
                )}
              </div>
            </div>
          )}

          {tab === "text" && (
            <div>
              <label className="block text-xs font-medium text-slate-700">
                Markdown / Plain Text
              </label>
              <textarea
                rows={5}
                required
                value={rawText}
                onChange={(e) => setRawText(e.target.value)}
                placeholder="# Pricing&#10;&#10;Our starter plan..."
                className="mt-1 w-full rounded-lg border border-slate-300 px-3 py-2 text-sm"
              />
            </div>
          )}

          <button
            type="submit"
            disabled={submitting}
            className="rounded-lg bg-slate-900 px-4 py-2 text-sm font-medium text-white hover:bg-slate-800 disabled:opacity-60"
          >
            {submitting ? "Adding & Queueing Sync..." : "Add Source"}
          </button>
        </form>
      </section>

      {/* Sources Table */}
      <section className="rounded-xl border border-slate-200 bg-white p-5">
        <div className="mb-3 flex items-center justify-between">
          <h2 className="text-sm font-semibold">Configured Sources ({sources.length})</h2>
          <button
            type="button"
            onClick={() => void loadSources()}
            className="inline-flex items-center gap-1 rounded-md border border-slate-300 px-2.5 py-1 text-xs hover:bg-slate-100"
          >
            <RefreshCw className="h-3.5 w-3.5" />
            Refresh
          </button>
        </div>

        <div className="overflow-x-auto">
          <table className="w-full text-left text-sm">
            <thead>
              <tr className="border-b border-slate-200 text-xs text-slate-500">
                <th className="py-2 pr-3">Name</th>
                <th className="py-2 pr-3">Type</th>
                <th className="py-2 pr-3">Status</th>
                <th className="py-2 pr-3">Docs</th>
                <th className="py-2 pr-3">Last Synced</th>
                <th className="py-2 text-right">Actions</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100">
              {sources.map((src) => (
                <tr key={src.id}>
                  <td className="py-2.5 pr-3">
                    <div className="font-medium">{src.name}</div>
                    {src.url && <div className="max-w-xs truncate text-xs text-slate-400">{src.url}</div>}
                    {src.last_error && (
                      <div className="mt-0.5 text-xs text-red-600">{src.last_error}</div>
                    )}
                  </td>
                  <td className="py-2.5 pr-3 uppercase text-xs text-slate-600">{src.type}</td>
                  <td className="py-2.5 pr-3">
                    <span
                      className={`inline-block rounded-full px-2 py-0.5 text-xs font-medium ${
                        src.status === "completed"
                          ? "bg-emerald-50 text-emerald-700"
                          : src.status === "error"
                          ? "bg-red-50 text-red-700"
                          : "bg-amber-50 text-amber-700"
                      }`}
                    >
                      {src.status}
                    </span>
                  </td>
                  <td className="py-2.5 pr-3 text-xs">{src.document_count}</td>
                  <td className="py-2.5 pr-3 text-xs text-slate-500">
                    {src.last_synced_at ? new Date(src.last_synced_at).toLocaleString() : "—"}
                  </td>
                  <td className="py-2.5 text-right space-x-2">
                    <button
                      type="button"
                      onClick={() => void inspectDocuments(src.id)}
                      className="rounded border border-slate-300 px-2 py-1 text-xs hover:bg-slate-100"
                    >
                      Docs
                    </button>
                    <button
                      type="button"
                      onClick={() => void handleResync(src.id)}
                      className="rounded border border-slate-300 px-2 py-1 text-xs hover:bg-slate-100"
                    >
                      Re-sync
                    </button>
                    <button
                      type="button"
                      onClick={() => void handleDeleteSource(src.id)}
                      className="rounded border border-red-200 px-2 py-1 text-xs text-red-700 hover:bg-red-50"
                    >
                      Delete
                    </button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>

      {/* Documents Inspector */}
      {selectedSourceId && (
        <section className="rounded-xl border border-slate-200 bg-white p-5">
          <h2 className="mb-3 text-sm font-semibold">Documents ({documents.length})</h2>
          <div className="space-y-2">
            {documents.map((doc) => (
              <div
                key={doc.id}
                className="flex items-center justify-between rounded-lg border border-slate-200 px-3 py-2 text-sm"
              >
                <div className="min-w-0 flex-1 pr-3">
                  <div className="truncate font-medium">{doc.title}</div>
                  <div className="truncate text-xs text-slate-400">
                    {doc.url} · {doc.chunk_count} chunks · {doc.status}
                  </div>
                </div>
                <button
                  type="button"
                  onClick={() => void inspectChunks(doc.id)}
                  className="rounded border border-slate-300 px-2.5 py-1 text-xs hover:bg-slate-100"
                >
                  Inspect Chunks
                </button>
              </div>
            ))}
          </div>
        </section>
      )}

      {/* Chunks Editor */}
      {selectedDocId && (
        <section className="rounded-xl border border-slate-200 bg-white p-5">
          <h2 className="mb-3 text-sm font-semibold">Chunks ({chunks.length})</h2>
          <div className="space-y-3">
            {chunks.map((chunk) => (
              <div
                key={chunk.point_id}
                className="rounded-lg border border-slate-200 p-3 text-sm"
              >
                <div className="mb-2 flex items-center justify-between gap-2">
                  <div className="text-xs font-medium text-slate-600">
                    #{chunk.chunk_index} · {chunk.heading_path || "(no heading)"}
                  </div>
                  <div className="flex items-center gap-2">
                    <button
                      type="button"
                      onClick={() => void toggleChunkActive(chunk)}
                      className={`rounded-full px-2.5 py-0.5 text-xs font-medium ${
                        chunk.is_active
                          ? "bg-emerald-50 text-emerald-700"
                          : "bg-slate-100 text-slate-500"
                      }`}
                    >
                      {chunk.is_active ? "Active" : "Disabled"}
                    </button>
                    <button
                      type="button"
                      onClick={() => {
                        setEditingChunkId(chunk.point_id);
                        setEditingText(chunk.text);
                      }}
                      className="rounded border border-slate-300 px-2 py-0.5 text-xs hover:bg-slate-100"
                    >
                      Edit
                    </button>
                    <button
                      type="button"
                      aria-label="Delete chunk"
                      onClick={() => void deleteChunk(chunk.point_id)}
                      className="rounded border border-red-200 p-1 text-red-600 hover:bg-red-50"
                    >
                      <Trash2 className="h-3.5 w-3.5" />
                    </button>
                  </div>
                </div>

                {editingChunkId === chunk.point_id ? (
                  <div className="space-y-2">
                    <textarea
                      rows={4}
                      value={editingText}
                      onChange={(e) => setEditingText(e.target.value)}
                      className="w-full rounded-lg border border-slate-300 p-2 text-xs"
                    />
                    <div className="flex gap-2">
                      <button
                        type="button"
                        onClick={() => void saveChunkText(chunk.point_id)}
                        className="inline-flex items-center gap-1 rounded bg-slate-900 px-3 py-1 text-xs font-medium text-white hover:bg-slate-800"
                      >
                        <Save className="h-3 w-3" />
                        Save & Re-embed
                      </button>
                      <button
                        type="button"
                        onClick={() => setEditingChunkId(null)}
                        className="rounded border border-slate-300 px-3 py-1 text-xs hover:bg-slate-100"
                      >
                        Cancel
                      </button>
                    </div>
                  </div>
                ) : (
                  <pre className="whitespace-pre-wrap font-sans text-xs text-slate-700">
                    {chunk.text}
                  </pre>
                )}
              </div>
            ))}
          </div>
        </section>
      )}
    </div>
  );
}
