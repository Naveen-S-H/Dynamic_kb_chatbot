"use client";

import { useRouter } from "next/navigation";
import { useEffect } from "react";

import { apiRequest } from "@/lib/api";
import type { User } from "@/lib/types";

export default function HomePage() {
  const router = useRouter();

  useEffect(() => {
    let active = true;
    apiRequest<User>("/auth/me")
      .then((user) => {
        if (!active) return;
        router.replace(user.role === "admin" ? "/admin/sources" : "/chat");
      })
      .catch(() => {
        if (!active) return;
        router.replace("/login");
      });
    return () => {
      active = false;
    };
  }, [router]);

  return (
    <main className="flex min-h-screen items-center justify-center bg-slate-50 text-sm text-slate-500">
      Checking session...
    </main>
  );
}
