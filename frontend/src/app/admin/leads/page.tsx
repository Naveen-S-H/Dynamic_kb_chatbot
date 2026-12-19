"use client";

import { useEffect, useState } from "react";

import { apiRequest } from "@/lib/api";
import type { LeadItem } from "@/lib/types";

export default function AdminLeadsPage() {
  const [leads, setLeads] = useState<LeadItem[]>([]);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    apiRequest<LeadItem[]>("/admin/leads")
      .then(setLeads)
      .catch((err) => setError(err instanceof Error ? err.message : "Failed to load leads."));
  }, []);

  return (
    <div className="space-y-4">
      <div>
        <h1 className="text-xl font-semibold">Captured Leads</h1>
        <p className="text-sm text-slate-500">
          Contact requests submitted by users during chat conversations.
        </p>
      </div>

      {error && (
        <div className="rounded-lg border border-red-200 bg-red-50 px-3 py-2 text-sm text-red-700">
          {error}
        </div>
      )}

      <div className="overflow-x-auto rounded-xl border border-slate-200 bg-white p-4">
        <table className="w-full text-left text-sm">
          <thead>
            <tr className="border-b border-slate-200 text-xs text-slate-500">
              <th className="py-2 pr-3">Name</th>
              <th className="py-2 pr-3">Email</th>
              <th className="py-2 pr-3">Phone</th>
              <th className="py-2 pr-3">Notes</th>
              <th className="py-2">Captured</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-slate-100">
            {leads.length === 0 ? (
              <tr>
                <td colSpan={5} className="py-6 text-center text-xs text-slate-400">
                  No leads captured yet.
                </td>
              </tr>
            ) : (
              leads.map((lead) => (
                <tr key={lead.id}>
                  <td className="py-2.5 pr-3 font-medium">{lead.name}</td>
                  <td className="py-2.5 pr-3">{lead.email}</td>
                  <td className="py-2.5 pr-3 text-slate-500">{lead.phone || "—"}</td>
                  <td className="py-2.5 pr-3 text-slate-600">{lead.notes || "—"}</td>
                  <td className="py-2.5 text-xs text-slate-400">
                    {new Date(lead.created_at).toLocaleString()}
                  </td>
                </tr>
              ))
            )}
          </tbody>
        </table>
      </div>
    </div>
  );
}
