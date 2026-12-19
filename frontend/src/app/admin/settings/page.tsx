"use client";

import { FormEvent, useCallback, useEffect, useState } from "react";
import { Play, Trash2 } from "lucide-react";

import { apiRequest } from "@/lib/api";
import type { ChatSettings, WebhookItem, WebhookParam } from "@/lib/types";

export default function AdminSettingsPage() {
  const [chatSettings, setChatSettings] = useState<ChatSettings>({
    persona: "",
    system_instructions: "",
    top_k: 5,
    similarity_threshold: 0.45,
    fallback_message: "",
  });
  const [savingSettings, setSavingSettings] = useState(false);
  const [settingsSavedMsg, setSettingsSavedMsg] = useState<string | null>(null);

  const [webhooks, setWebhooks] = useState<WebhookItem[]>([]);
  const [whName, setWhName] = useState("");
  const [whDesc, setWhDesc] = useState("");
  const [whUrl, setWhUrl] = useState("");
  const [whMethod, setWhMethod] = useState<"GET" | "POST" | "PUT" | "PATCH">("GET");
  const [whAuthType, setWhAuthType] = useState<"none" | "bearer" | "api_key">("none");
  const [whAuthToken, setWhAuthToken] = useState("");
  const [whPaths, setWhPaths] = useState("");
  const [whParams, setWhParams] = useState<WebhookParam[]>([]);

  const [testParamsJson, setTestParamsJson] = useState("{}");
  const [testOutput, setTestOutput] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const loadAll = useCallback(async () => {
    const [cfg, whList] = await Promise.all([
      apiRequest<ChatSettings>("/admin/chat-settings"),
      apiRequest<WebhookItem[]>("/admin/webhooks"),
    ]);
    setChatSettings(cfg);
    setWebhooks(whList);
  }, []);

  useEffect(() => {
    let active = true;
    (async () => {
      try {
        const [cfg, whList] = await Promise.all([
          apiRequest<ChatSettings>("/admin/chat-settings"),
          apiRequest<WebhookItem[]>("/admin/webhooks"),
        ]);
        if (!active) return;
        setChatSettings(cfg);
        setWebhooks(whList);
      } catch (err) {
        if (!active) return;
        setError(err instanceof Error ? err.message : "Failed to load admin settings.");
      }
    })();
    return () => {
      active = false;
    };
  }, []);

  async function handleSaveSettings(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setError(null);
    setSettingsSavedMsg(null);
    setSavingSettings(true);
    try {
      const updated = await apiRequest<ChatSettings>("/admin/chat-settings", {
        method: "PUT",
        body: JSON.stringify(chatSettings),
      });
      setChatSettings(updated);
      setSettingsSavedMsg("Chat settings saved.");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to save settings.");
    } finally {
      setSavingSettings(false);
    }
  }

  async function handleCreateWebhook(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setError(null);
    try {
      await apiRequest<WebhookItem>("/admin/webhooks", {
        method: "POST",
        body: JSON.stringify({
          name: whName,
          description: whDesc,
          url: whUrl,
          method: whMethod,
          auth_type: whAuthType,
          auth_token: whAuthToken,
          response_paths: whPaths
            .split(",")
            .map((s) => s.trim())
            .filter(Boolean),
          parameters: whParams,
        }),
      });
      setWhName("");
      setWhDesc("");
      setWhUrl("");
      setWhAuthToken("");
      setWhPaths("");
      setWhParams([]);
      await loadAll();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to create webhook.");
    }
  }

  async function handleTestWebhook(webhookId: string) {
    setError(null);
    setTestOutput(null);
    try {
      const parsedParams = JSON.parse(testParamsJson || "{}") as Record<string, unknown>;
      const res = await apiRequest<Record<string, unknown>>("/admin/webhooks/test", {
        method: "POST",
        body: JSON.stringify({ webhook_id: webhookId, params: parsedParams }),
      });
      setTestOutput(JSON.stringify(res, null, 2));
    } catch (err) {
      setError(err instanceof Error ? err.message : "Webhook test failed.");
    }
  }

  async function handleDeleteWebhook(webhookId: string) {
    setError(null);
    try {
      await apiRequest(`/admin/webhooks/${webhookId}`, { method: "DELETE" });
      await loadAll();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to delete webhook.");
    }
  }

  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-xl font-semibold">Chat Settings & Webhooks</h1>
        <p className="text-sm text-slate-500">
          Tune retrieval thresholds, bot persona, and SSRF-protected REST webhook tools.
        </p>
      </div>

      {error && (
        <div className="rounded-lg border border-red-200 bg-red-50 px-3 py-2 text-sm text-red-700">
          {error}
        </div>
      )}

      {/* Chat Settings Form */}
      <section className="rounded-xl border border-slate-200 bg-white p-5">
        <h2 className="mb-3 text-sm font-semibold">RAG & Persona Settings</h2>
        <form onSubmit={handleSaveSettings} className="space-y-3">
          <div>
            <label className="block text-xs font-medium text-slate-700">Persona</label>
            <input
              type="text"
              required
              value={chatSettings.persona}
              onChange={(e) => setChatSettings({ ...chatSettings, persona: e.target.value })}
              className="mt-1 w-full rounded-lg border border-slate-300 px-3 py-2 text-sm"
            />
          </div>

          <div>
            <label className="block text-xs font-medium text-slate-700">
              System Instructions
            </label>
            <textarea
              rows={3}
              required
              value={chatSettings.system_instructions}
              onChange={(e) =>
                setChatSettings({ ...chatSettings, system_instructions: e.target.value })
              }
              className="mt-1 w-full rounded-lg border border-slate-300 px-3 py-2 text-sm"
            />
          </div>

          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <div>
              <label className="block text-xs font-medium text-slate-700">Top K</label>
              <input
                type="number"
                min={1}
                max={50}
                required
                value={chatSettings.top_k}
                onChange={(e) =>
                  setChatSettings({ ...chatSettings, top_k: Number(e.target.value) })
                }
                className="mt-1 w-full rounded-lg border border-slate-300 px-3 py-2 text-sm"
              />
            </div>
            <div>
              <label className="block text-xs font-medium text-slate-700">
                Similarity Threshold (0.0 – 1.0)
              </label>
              <input
                type="number"
                min={0}
                max={1}
                step={0.01}
                required
                value={chatSettings.similarity_threshold}
                onChange={(e) =>
                  setChatSettings({
                    ...chatSettings,
                    similarity_threshold: Number(e.target.value),
                  })
                }
                className="mt-1 w-full rounded-lg border border-slate-300 px-3 py-2 text-sm"
              />
            </div>
          </div>

          <div>
            <label className="block text-xs font-medium text-slate-700">Fallback Message</label>
            <textarea
              rows={2}
              required
              value={chatSettings.fallback_message}
              onChange={(e) =>
                setChatSettings({ ...chatSettings, fallback_message: e.target.value })
              }
              className="mt-1 w-full rounded-lg border border-slate-300 px-3 py-2 text-sm"
            />
          </div>

          <div className="flex items-center gap-3">
            <button
              type="submit"
              disabled={savingSettings}
              className="rounded-lg bg-slate-900 px-4 py-2 text-sm font-medium text-white hover:bg-slate-800 disabled:opacity-60"
            >
              {savingSettings ? "Saving..." : "Save Settings"}
            </button>
            {settingsSavedMsg && (
              <span className="text-xs font-medium text-emerald-700">{settingsSavedMsg}</span>
            )}
          </div>
        </form>
      </section>

      {/* Webhooks Manager */}
      <section className="rounded-xl border border-slate-200 bg-white p-5 space-y-4">
        <h2 className="text-sm font-semibold">Custom Webhook Tools</h2>

        <form onSubmit={handleCreateWebhook} className="space-y-3 border-b border-slate-200 pb-4">
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <input
              type="text"
              required
              pattern="^[a-zA-Z0-9_]+$"
              value={whName}
              onChange={(e) => setWhName(e.target.value)}
              placeholder="Tool name (e.g., get_order_status)"
              className="rounded-lg border border-slate-300 px-3 py-2 text-sm"
            />
            <select
              value={whMethod}
              onChange={(e) =>
                setWhMethod(e.target.value as "GET" | "POST" | "PUT" | "PATCH")
              }
              className="rounded-lg border border-slate-300 px-3 py-2 text-sm"
            >
              <option value="GET">GET</option>
              <option value="POST">POST</option>
              <option value="PUT">PUT</option>
              <option value="PATCH">PATCH</option>
            </select>
          </div>

          <input
            type="url"
            required
            value={whUrl}
            onChange={(e) => setWhUrl(e.target.value)}
            placeholder="https://api.example.com/orders/{order_id}"
            className="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm"
          />

          <input
            type="text"
            value={whDesc}
            onChange={(e) => setWhDesc(e.target.value)}
            placeholder="Description for the AI planner"
            className="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm"
          />

          <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
            <select
              value={whAuthType}
              onChange={(e) => setWhAuthType(e.target.value as "none" | "bearer" | "api_key")}
              className="rounded-lg border border-slate-300 px-3 py-2 text-sm"
            >
              <option value="none">No Auth</option>
              <option value="bearer">Bearer Token</option>
              <option value="api_key">API Key Header</option>
            </select>
            <input
              type="password"
              value={whAuthToken}
              onChange={(e) => setWhAuthToken(e.target.value)}
              placeholder="Auth token (optional)"
              className="rounded-lg border border-slate-300 px-3 py-2 text-sm"
            />
            <input
              type="text"
              value={whPaths}
              onChange={(e) => setWhPaths(e.target.value)}
              placeholder="Dot paths: data.status, items.0.id"
              className="rounded-lg border border-slate-300 px-3 py-2 text-sm"
            />
          </div>

          <div className="space-y-2">
            <div className="flex items-center justify-between">
              <span className="text-xs font-medium text-slate-600">Parameters</span>
              <button
                type="button"
                onClick={() =>
                  setWhParams((prev) => [
                    ...prev,
                    { name: "", type: "str", location: "query", required: false, description: "" },
                  ])
                }
                className="rounded border border-slate-300 px-2 py-0.5 text-xs hover:bg-slate-100"
              >
                + Add Parameter
              </button>
            </div>
            {whParams.map((param, idx) => (
              <div key={idx} className="grid grid-cols-4 gap-2">
                <input
                  type="text"
                  required
                  value={param.name}
                  onChange={(e) =>
                    setWhParams((prev) =>
                      prev.map((p, i) => (i === idx ? { ...p, name: e.target.value } : p))
                    )
                  }
                  placeholder="name"
                  className="rounded border border-slate-300 px-2 py-1 text-xs"
                />
                <select
                  value={param.type}
                  onChange={(e) =>
                    setWhParams((prev) =>
                      prev.map((p, i) =>
                        i === idx
                          ? { ...p, type: e.target.value as WebhookParam["type"] }
                          : p
                      )
                    )
                  }
                  className="rounded border border-slate-300 px-2 py-1 text-xs"
                >
                  <option value="str">str</option>
                  <option value="int">int</option>
                  <option value="float">float</option>
                  <option value="bool">bool</option>
                </select>
                <select
                  value={param.location}
                  onChange={(e) =>
                    setWhParams((prev) =>
                      prev.map((p, i) =>
                        i === idx
                          ? { ...p, location: e.target.value as WebhookParam["location"] }
                          : p
                      )
                    )
                  }
                  className="rounded border border-slate-300 px-2 py-1 text-xs"
                >
                  <option value="query">query</option>
                  <option value="path">path</option>
                  <option value="body">body</option>
                  <option value="header">header</option>
                </select>
                <label className="flex items-center gap-1 text-xs">
                  <input
                    type="checkbox"
                    checked={param.required}
                    onChange={(e) =>
                      setWhParams((prev) =>
                        prev.map((p, i) =>
                          i === idx ? { ...p, required: e.target.checked } : p
                        )
                      )
                    }
                  />
                  Required
                </label>
              </div>
            ))}
          </div>

          <button
            type="submit"
            className="rounded-lg bg-slate-900 px-4 py-2 text-sm font-medium text-white hover:bg-slate-800"
          >
            Add Webhook
          </button>
        </form>

        <div>
          <label className="block text-xs font-medium text-slate-700">
            Test Parameters JSON
          </label>
          <input
            type="text"
            value={testParamsJson}
            onChange={(e) => setTestParamsJson(e.target.value)}
            className="mt-1 w-full rounded-lg border border-slate-300 px-3 py-1.5 font-mono text-xs"
          />
        </div>

        <div className="space-y-2">
          {webhooks.map((wh) => (
            <div
              key={wh.id}
              className="flex items-center justify-between rounded-lg border border-slate-200 px-3 py-2 text-sm"
            >
              <div className="min-w-0 flex-1 pr-3">
                <div className="font-medium">
                  {wh.name} <span className="text-xs text-slate-400">({wh.method})</span>
                </div>
                <div className="truncate text-xs text-slate-500">{wh.url}</div>
              </div>
              <div className="flex items-center gap-2">
                <button
                  type="button"
                  onClick={() => void handleTestWebhook(wh.id)}
                  className="inline-flex items-center gap-1 rounded border border-slate-300 px-2.5 py-1 text-xs hover:bg-slate-100"
                >
                  <Play className="h-3 w-3" />
                  Test Webhook
                </button>
                <button
                  type="button"
                  aria-label="Delete webhook"
                  onClick={() => void handleDeleteWebhook(wh.id)}
                  className="rounded border border-red-200 p-1 text-red-600 hover:bg-red-50"
                >
                  <Trash2 className="h-3.5 w-3.5" />
                </button>
              </div>
            </div>
          ))}
        </div>

        {testOutput && (
          <pre className="overflow-x-auto rounded-lg bg-slate-900 p-3 text-xs text-slate-100">
            {testOutput}
          </pre>
        )}
      </section>
    </div>
  );
}
