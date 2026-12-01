"use client";

import Link from "next/link";
import { useEffect, useState } from "react";

import { AppShell } from "@/components/AppShell";
import { ApiClientError } from "@/lib/auth";
import { getWorkspaceCredits, type CreditWalletData } from "@/lib/credits";
import {
  getWorkspaceUsageSummary,
  listWorkspaceDocuments,
  type DocumentStatus,
  type DocumentSummaryData,
  type UsageSummaryData,
} from "@/lib/documents";
import { useAppSession } from "@/lib/session-context";
import { listWorkspaceTemplates } from "@/lib/templates";

const STATUS_BADGE_MAP: Record<DocumentStatus, { label: string; className: string }> = {
  draft: { label: "Draf", className: "bg-slate-100 text-slate-700" },
  processing: { label: "Diproses", className: "bg-blue-100 text-blue-800" },
  review_required: { label: "Perlu Ditinjau", className: "bg-amber-100 text-amber-900" },
  approved: { label: "Disetujui", className: "bg-emerald-100 text-emerald-800" },
  rendering: { label: "Merender DOCX", className: "bg-indigo-100 text-indigo-800" },
  completed: { label: "Selesai", className: "bg-emerald-100 text-emerald-900" },
  failed: { label: "Gagal", className: "bg-rose-100 text-rose-800" },
  archived: { label: "Diarsipkan", className: "bg-slate-100 text-slate-500" },
};

function formatDateTime(iso: string): string {
  try {
    return new Intl.DateTimeFormat("id-ID", {
      dateStyle: "medium",
      timeStyle: "short",
    }).format(new Date(iso));
  } catch {
    return iso;
  }
}

export default function HomePage() {
  const { status, accessToken, activeWorkspace } = useAppSession();
  const [loading, setLoading] = useState(false);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);
  const [wallet, setWallet] = useState<CreditWalletData | null>(null);
  const [documents, setDocuments] = useState<DocumentSummaryData[]>([]);
  const [documentsTotal, setDocumentsTotal] = useState(0);
  const [templatesTotal, setTemplatesTotal] = useState(0);
  const [usageSummary, setUsageSummary] = useState<UsageSummaryData | null>(null);

  useEffect(() => {
    if (status !== "authenticated" || !accessToken || !activeWorkspace) {
      return;
    }
    let cancelled = false;
    setLoading(true);
    setErrorMessage(null);

    void Promise.all([
      getWorkspaceCredits(accessToken, activeWorkspace.id),
      listWorkspaceDocuments(accessToken, activeWorkspace.id, 1, 5),
      listWorkspaceTemplates(accessToken, activeWorkspace.id),
      getWorkspaceUsageSummary(accessToken, activeWorkspace.id),
    ])
      .then(([creditData, docData, tplData, usageData]) => {
        if (cancelled) return;
        setWallet(creditData);
        setDocuments(docData.items);
        setDocumentsTotal(docData.total);
        setTemplatesTotal(tplData.items.length);
        setUsageSummary(usageData);
      })
      .catch((err) => {
        if (cancelled) return;
        setErrorMessage(
          err instanceof ApiClientError ? err.message : "Gagal memuat ringkasan dasbor workspace.",
        );
      })
      .finally(() => {
        if (!cancelled) {
          setLoading(false);
        }
      });

    return () => {
      cancelled = true;
    };
  }, [status, accessToken, activeWorkspace]);

  if (status === "loading") {
    return (
      <div className="flex min-h-screen items-center justify-center bg-slate-50 px-6 text-slate-700">
        <div className="rounded-xl border border-slate-200 bg-white px-6 py-5 text-sm shadow-sm">
          Memuat sesi workspace...
        </div>
      </div>
    );
  }

  if (status === "unauthenticated") {
    return (
      <main className="mx-auto flex min-h-screen max-w-4xl flex-col justify-center px-6 py-14">
        <section className="space-y-6 rounded-2xl border border-slate-200 bg-white p-8 shadow-sm sm:p-10">
          <div className="space-y-3">
            <p className="text-xs font-semibold uppercase tracking-widest text-slate-500">
              Platform Notula & Dokumen Formal
            </p>
            <h1 className="text-3xl font-semibold tracking-tight text-slate-950">
              Penyusunan Dokumen Berbasis Sumber dengan Persetujuan Manusia
            </h1>
            <p className="max-w-2xl text-sm leading-relaxed text-slate-600">
              Kelola sumber rapat, tinjau draf dengan penandaan ketertelusuran fakta, setujui versi
              final secara sadar, dan hasilkan berkas DOCX menggunakan templat resmi workspace Anda.
            </p>
          </div>

          <div className="flex flex-wrap gap-3">
            <Link
              href="/login"
              className="rounded-lg bg-slate-900 px-5 py-2.5 text-sm font-medium text-white hover:bg-slate-800"
            >
              Masuk ke Ruang Kerja
            </Link>
            <Link
              href="/register"
              className="rounded-lg border border-slate-300 px-5 py-2.5 text-sm font-medium text-slate-800 hover:bg-slate-50"
            >
              Daftar Akun Baru
            </Link>
          </div>

          <div className="grid gap-4 border-t border-slate-100 pt-6 sm:grid-cols-3">
            <div className="rounded-xl border border-slate-200 bg-slate-50 p-4">
              <h2 className="text-sm font-semibold text-slate-900">Terhubung ke Sumber</h2>
              <p className="mt-1 text-xs leading-relaxed text-slate-600">
                Setiap poin penting diverifikasi terhadap transkrip, catatan, atau unggahan resmi.
              </p>
            </div>
            <div className="rounded-xl border border-slate-200 bg-slate-50 p-4">
              <h2 className="text-sm font-semibold text-slate-900">Kontrol Templat DOCX</h2>
              <p className="mt-1 text-xs leading-relaxed text-slate-600">
                Pemetaan placeholder templat organisasi dengan pratinjau struktur sebelum ekspor.
              </p>
            </div>
            <div className="rounded-xl border border-slate-200 bg-slate-50 p-4">
              <h2 className="text-sm font-semibold text-slate-900">Tata Kelola Workspace</h2>
              <p className="mt-1 text-xs leading-relaxed text-slate-600">
                Isolasi data personal dan organisasi dengan kontrol peran Owner, Admin, Editor, dan
                Member.
              </p>
            </div>
          </div>
        </section>
      </main>
    );
  }

  return (
    <AppShell
      title="Dasbor Workspace"
      description={
        activeWorkspace
          ? `Ringkasan operasional untuk ${activeWorkspace.name} (${
              activeWorkspace.type === "personal" ? "Personal" : "Organisasi"
            }).`
          : "Ringkasan operasional ruang kerja."
      }
      actions={
        <>
          <Link
            href="/documents"
            className="rounded-lg bg-slate-900 px-4 py-2 text-sm font-medium text-white hover:bg-slate-800"
          >
            Buat Dokumen
          </Link>
          <Link
            href="/templates"
            className="rounded-lg border border-slate-300 bg-white px-4 py-2 text-sm font-medium text-slate-700 hover:bg-slate-50"
          >
            Kelola Templat
          </Link>
        </>
      }
    >
      {errorMessage && (
        <div
          role="alert"
          className="mb-6 rounded-xl border border-rose-200 bg-rose-50 px-4 py-3 text-sm text-rose-800"
        >
          {errorMessage}
        </div>
      )}

      <section aria-label="Ringkasan Metrik" className="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
        <div className="rounded-xl border border-slate-200 bg-white p-5 shadow-sm">
          <p className="text-xs font-medium uppercase tracking-wider text-slate-500">
            Kredit Tersedia
          </p>
          <p className="mt-2 text-2xl font-semibold text-slate-950">
            {loading && !wallet ? "..." : (wallet?.available_balance ?? 0).toLocaleString("id-ID")}
          </p>
          <p className="mt-1 text-xs text-slate-600">
            Dicadangkan: {(wallet?.reserved_balance ?? 0).toLocaleString("id-ID")} kredit
          </p>
        </div>

        <div className="rounded-xl border border-slate-200 bg-white p-5 shadow-sm">
          <p className="text-xs font-medium uppercase tracking-wider text-slate-500">
            Total Dokumen
          </p>
          <p className="mt-2 text-2xl font-semibold text-slate-950">
            {loading ? "..." : documentsTotal}
          </p>
          <p className="mt-1 text-xs text-slate-600">
            Dokumen notulen pada workspace aktif
          </p>
        </div>

        <div className="rounded-xl border border-slate-200 bg-white p-5 shadow-sm">
          <p className="text-xs font-medium uppercase tracking-wider text-slate-500">
            Templat Tersedia
          </p>
          <p className="mt-2 text-2xl font-semibold text-slate-950">
            {loading ? "..." : templatesTotal}
          </p>
          <p className="mt-1 text-xs text-slate-600">
            Siap digunakan untuk merender DOCX
          </p>
        </div>

        <div className="rounded-xl border border-slate-200 bg-white p-5 shadow-sm">
          <p className="text-xs font-medium uppercase tracking-wider text-slate-500">
            Proses AI Tercatat
          </p>
          <p className="mt-2 text-2xl font-semibold text-slate-950">
            {loading && !usageSummary ? "..." : usageSummary?.total_events ?? 0}
          </p>
          <p className="mt-1 text-xs text-slate-600">
            Token total:{" "}
            {(
              (usageSummary?.total_input_tokens ?? 0) + (usageSummary?.total_output_tokens ?? 0)
            ).toLocaleString("id-ID")}
          </p>
        </div>
      </section>

      <section className="mt-6 rounded-xl border border-slate-200 bg-white shadow-sm">
        <div className="flex items-center justify-between border-b border-slate-200 px-5 py-4">
          <div>
            <h2 className="text-base font-semibold text-slate-950">Dokumen Terbaru</h2>
            <p className="text-xs text-slate-600">
              Akses cepat ke dokumen terakhir yang sedang disusun atau siap ditinjau.
            </p>
          </div>
          <Link
            href="/documents"
            className="text-xs font-medium text-slate-700 underline-offset-2 hover:text-slate-950 hover:underline"
          >
            Lihat semua dokumen
          </Link>
        </div>

        {loading ? (
          <div className="px-5 py-8 text-center text-sm text-slate-500">Memuat daftar dokumen...</div>
        ) : documents.length === 0 ? (
          <div className="space-y-3 px-5 py-8 text-center">
            <p className="text-sm text-slate-600">
              Belum ada dokumen di workspace ini. Mulai dengan membuat notulen rapat baru.
            </p>
            <Link
              href="/documents"
              className="inline-flex rounded-lg bg-slate-900 px-4 py-2 text-xs font-medium text-white hover:bg-slate-800"
            >
              Buat Dokumen Pertama
            </Link>
          </div>
        ) : (
          <ul className="divide-y divide-slate-100">
            {documents.map((doc) => {
              const badge = STATUS_BADGE_MAP[doc.status] ?? {
                label: doc.status,
                className: "bg-slate-100 text-slate-700",
              };
              return (
                <li
                  key={doc.id}
                  className="flex flex-col gap-2 px-5 py-3.5 sm:flex-row sm:items-center sm:justify-between"
                >
                  <div className="min-w-0">
                    <Link
                      href={`/documents?id=${encodeURIComponent(doc.id)}`}
                      className="block truncate text-sm font-medium text-slate-900 hover:underline"
                    >
                      {doc.title}
                    </Link>
                    <p className="text-xs text-slate-500">
                      Diperbarui {formatDateTime(doc.updated_at)}
                    </p>
                  </div>
                  <div className="flex items-center gap-3">
                    <span
                      className={`inline-flex rounded-full px-2.5 py-0.5 text-xs font-medium ${badge.className}`}
                    >
                      {badge.label}
                    </span>
                    <Link
                      href={`/documents?id=${encodeURIComponent(doc.id)}`}
                      className="rounded-lg border border-slate-200 px-3 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-50"
                    >
                      Buka
                    </Link>
                  </div>
                </li>
              );
            })}
          </ul>
        )}
      </section>
    </AppShell>
  );
}
