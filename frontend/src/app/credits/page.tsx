"use client";

import { useEffect, useState } from "react";

import { AppShell } from "@/components/AppShell";
import { ApiClientError } from "@/lib/auth";
import {
  getWorkspaceCredits,
  listCreditPackages,
  listWorkspaceCreditTransactions,
  type CreditPackageItem,
  type CreditTransactionItem,
  type CreditWalletData,
} from "@/lib/credits";
import {
  getWorkspaceUsage,
  getWorkspaceUsageSummary,
  type UsageEventItem,
  type UsageSummaryData,
} from "@/lib/documents";
import { useAppSession } from "@/lib/session-context";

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

export default function CreditsPage() {
  const { status, accessToken, activeWorkspace } = useAppSession();

  const [wallet, setWallet] = useState<CreditWalletData | null>(null);
  const [packages, setPackages] = useState<CreditPackageItem[]>([]);
  const [transactions, setTransactions] = useState<CreditTransactionItem[]>([]);
  const [txPage, setTxPage] = useState(1);
  const [txTotal, setTxTotal] = useState(0);

  const [usageSummary, setUsageSummary] = useState<UsageSummaryData | null>(null);
  const [usageEvents, setUsageEvents] = useState<UsageEventItem[]>([]);
  const [usagePage, setUsagePage] = useState(1);
  const [usageTotal, setUsageTotal] = useState(0);

  const [loading, setLoading] = useState(false);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);

  const pageSize = 10;

  useEffect(() => {
    setTxPage(1);
    setUsagePage(1);
  }, [activeWorkspace?.id]);

  useEffect(() => {
    if (status !== "authenticated" || !accessToken || !activeWorkspace) {
      return;
    }
    let cancelled = false;
    setLoading(true);
    setErrorMessage(null);

    void Promise.all([
      getWorkspaceCredits(accessToken, activeWorkspace.id),
      listWorkspaceCreditTransactions(accessToken, activeWorkspace.id, txPage, pageSize),
      listCreditPackages(activeWorkspace.type),
      getWorkspaceUsageSummary(accessToken, activeWorkspace.id),
      getWorkspaceUsage(accessToken, activeWorkspace.id, usagePage, pageSize),
    ])
      .then(([walletData, txData, pkgData, summaryData, usageData]) => {
        if (cancelled) return;
        setWallet(walletData);
        setTransactions(txData.items);
        setTxTotal(txData.total);
        setPackages(pkgData.items);
        setUsageSummary(summaryData);
        setUsageEvents(usageData.items);
        setUsageTotal(usageData.total);
      })
      .catch((err) => {
        if (cancelled) return;
        setErrorMessage(
          err instanceof ApiClientError
            ? err.message
            : "Gagal memuat data kredit dan penggunaan AI.",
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
  }, [status, accessToken, activeWorkspace, txPage, usagePage]);

  const txMaxPage = Math.max(1, Math.ceil(txTotal / pageSize));
  const usageMaxPage = Math.max(1, Math.ceil(usageTotal / pageSize));

  return (
    <AppShell
      title="Kredit & Penggunaan"
      description="Saldo kredit workspace, riwayat transaksi ledger, statistik AI, dan referensi paket."
    >
      {errorMessage && (
        <div
          role="alert"
          className="mb-6 rounded-xl border border-rose-200 bg-rose-50 px-4 py-3 text-sm text-rose-800"
        >
          {errorMessage}
        </div>
      )}

      {/* Wallet KPIs */}
      <section aria-label="Dompet Kredit" className="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
        <div className="rounded-xl border border-slate-200 bg-white p-5 shadow-sm">
          <p className="text-xs font-medium uppercase tracking-wider text-slate-500">
            Saldo Tersedia
          </p>
          <p className="mt-2 text-2xl font-semibold text-slate-950">
            {loading && !wallet ? "..." : (wallet?.available_balance ?? 0).toLocaleString("id-ID")}
          </p>
          <p className="mt-1 text-xs text-slate-600">kredit siap digunakan</p>
        </div>

        <div className="rounded-xl border border-slate-200 bg-white p-5 shadow-sm">
          <p className="text-xs font-medium uppercase tracking-wider text-slate-500">
            Saldo Dicadangkan
          </p>
          <p className="mt-2 text-2xl font-semibold text-slate-950">
            {loading && !wallet ? "..." : (wallet?.reserved_balance ?? 0).toLocaleString("id-ID")}
          </p>
          <p className="mt-1 text-xs text-slate-600">Untuk proses AI yang sedang berjalan</p>
        </div>

        <div className="rounded-xl border border-slate-200 bg-white p-5 shadow-sm">
          <p className="text-xs font-medium uppercase tracking-wider text-slate-500">Total Saldo</p>
          <p className="mt-2 text-2xl font-semibold text-slate-950">
            {loading && !wallet ? "..." : (wallet?.total_balance ?? 0).toLocaleString("id-ID")}
          </p>
          <p className="mt-1 text-xs text-slate-600">Tersedia + dicadangkan</p>
        </div>

        <div className="rounded-xl border border-slate-200 bg-white p-5 shadow-sm">
          <p className="text-xs font-medium uppercase tracking-wider text-slate-500">
            Penggunaan AI
          </p>
          <p className="mt-2 text-2xl font-semibold text-slate-950">
            {loading && !usageSummary ? "..." : usageSummary?.total_events ?? 0} proses
          </p>
          <p className="mt-1 text-xs text-slate-600">
            Berhasil {usageSummary?.completed_events ?? 0} • Gagal {usageSummary?.failed_events ?? 0}
          </p>
        </div>
      </section>

      {/* Informational Packages (Payment Disabled) */}
      <section className="mt-6 rounded-xl border border-slate-200 bg-white p-6 shadow-sm">
        <div className="flex flex-col gap-2 sm:flex-row sm:items-center sm:justify-between">
          <div>
            <h2 className="text-base font-semibold text-slate-950">Referensi Paket Kredit</h2>
            <p className="text-xs text-slate-600">
              Informasi paket kredit hanya sebagai acuan kapasitas workspace.
            </p>
          </div>
          <span
            role="status"
            className="inline-flex rounded-full border border-amber-200 bg-amber-50 px-3 py-1 text-xs font-medium text-amber-800"
          >
            Pembayaran belum diaktifkan
          </span>
        </div>

        <div className="mt-4 grid gap-4 sm:grid-cols-3">
          {packages.length === 0 ? (
            <p className="text-sm text-slate-500">Belum ada paket kredit terdaftar.</p>
          ) : (
            packages.map((pkg) => (
              <div
                key={pkg.id}
                className="flex flex-col justify-between rounded-xl border border-slate-200 bg-slate-50 p-4"
              >
                <div>
                  <h3 className="text-sm font-semibold text-slate-950">{pkg.name}</h3>
                  <p className="mt-1 text-lg font-semibold text-slate-900">
                    {pkg.credits.toLocaleString("id-ID")} kredit
                  </p>
                  <p className="mt-1 text-xs text-slate-600">
                    Tipe workspace: {pkg.workspace_type}
                  </p>
                </div>
                <div className="mt-4 flex items-center justify-between border-t border-slate-200 pt-3">
                  <span className="text-xs font-medium text-slate-700">
                    {pkg.price_minor_units.toLocaleString("id-ID")} {pkg.currency}
                  </span>
                  <button
                    type="button"
                    disabled
                    className="cursor-not-allowed rounded-lg border border-slate-300 bg-slate-100 px-3 py-1 text-xs font-medium text-slate-500"
                  >
                    Pembelian Nonaktif
                  </button>
                </div>
              </div>
            ))
          )}
        </div>
      </section>

      {/* Credit Transactions Table */}
      <section className="mt-6 rounded-xl border border-slate-200 bg-white shadow-sm">
        <div className="flex items-center justify-between border-b border-slate-200 px-6 py-4">
          <div>
            <h2 className="text-base font-semibold text-slate-950">Riwayat Transaksi Kredit</h2>
            <p className="text-xs text-slate-600">Catatan ledger kredit pada workspace aktif.</p>
          </div>
          <span className="text-xs text-slate-500">Total: {txTotal}</span>
        </div>

        {transactions.length === 0 ? (
          <p className="px-6 py-6 text-sm text-slate-500">Belum ada transaksi kredit tercatat.</p>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-left text-sm">
              <thead className="border-b border-slate-200 bg-slate-50 text-xs uppercase text-slate-500">
                <tr>
                  <th className="px-6 py-3 font-medium">Waktu</th>
                  <th className="px-6 py-3 font-medium">Tipe</th>
                  <th className="px-6 py-3 font-medium">Deskripsi</th>
                  <th className="px-6 py-3 text-right font-medium">Jumlah</th>
                  <th className="px-6 py-3 font-medium">Referensi</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100">
                {transactions.map((tx) => (
                  <tr key={tx.id}>
                    <td className="whitespace-nowrap px-6 py-3 text-xs text-slate-600">
                      {formatDateTime(tx.created_at)}
                    </td>
                    <td className="whitespace-nowrap px-6 py-3 text-xs font-medium text-slate-800">
                      {tx.transaction_type}
                    </td>
                    <td className="px-6 py-3 text-xs text-slate-700">{tx.description}</td>
                    <td
                      className={`whitespace-nowrap px-6 py-3 text-right text-xs font-semibold ${
                        tx.amount >= 0 ? "text-emerald-700" : "text-rose-700"
                      }`}
                    >
                      {tx.amount >= 0 ? `+${tx.amount}` : tx.amount}
                    </td>
                    <td className="whitespace-nowrap px-6 py-3 text-xs text-slate-600">
                      {tx.reference_type ?? "-"}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}

        <div className="flex items-center justify-between border-t border-slate-200 px-6 py-3 text-xs text-slate-600">
          <span>
            Halaman {txPage} dari {txMaxPage}
          </span>
          <div className="flex gap-2">
            <button
              type="button"
              disabled={txPage <= 1}
              onClick={() => setTxPage((prev) => Math.max(1, prev - 1))}
              className="rounded border border-slate-300 px-2.5 py-1 hover:bg-slate-50 disabled:opacity-50"
            >
              Sebelumnya
            </button>
            <button
              type="button"
              disabled={txPage >= txMaxPage}
              onClick={() => setTxPage((prev) => prev + 1)}
              className="rounded border border-slate-300 px-2.5 py-1 hover:bg-slate-50 disabled:opacity-50"
            >
              Berikutnya
            </button>
          </div>
        </div>
      </section>

      {/* AI Usage Events Table */}
      <section className="mt-6 rounded-xl border border-slate-200 bg-white shadow-sm">
        <div className="flex flex-col gap-1 border-b border-slate-200 px-6 py-4 sm:flex-row sm:items-center sm:justify-between">
          <div>
            <h2 className="text-base font-semibold text-slate-950">Log Penggunaan AI</h2>
            <p className="text-xs text-slate-600">
              Token masuk: {(usageSummary?.total_input_tokens ?? 0).toLocaleString("id-ID")} • Token
              keluar: {(usageSummary?.total_output_tokens ?? 0).toLocaleString("id-ID")}
            </p>
          </div>
          <span className="text-xs text-slate-500">Total: {usageTotal}</span>
        </div>

        {usageEvents.length === 0 ? (
          <p className="px-6 py-6 text-sm text-slate-500">Belum ada log eksekusi AI tercatat.</p>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-left text-sm">
              <thead className="border-b border-slate-200 bg-slate-50 text-xs uppercase text-slate-500">
                <tr>
                  <th className="px-6 py-3 font-medium">Waktu</th>
                  <th className="px-6 py-3 font-medium">Workflow</th>
                  <th className="px-6 py-3 font-medium">Model</th>
                  <th className="px-6 py-3 text-right font-medium">Token (Masuk / Keluar)</th>
                  <th className="px-6 py-3 text-right font-medium">Durasi</th>
                  <th className="px-6 py-3 font-medium">Status</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100">
                {usageEvents.map((ev) => (
                  <tr key={ev.id}>
                    <td className="whitespace-nowrap px-6 py-3 text-xs text-slate-600">
                      {formatDateTime(ev.created_at)}
                    </td>
                    <td className="whitespace-nowrap px-6 py-3 text-xs font-medium text-slate-800">
                      {ev.workflow_key}
                    </td>
                    <td className="whitespace-nowrap px-6 py-3 text-xs text-slate-700">
                      {ev.provider} / {ev.model}
                    </td>
                    <td className="whitespace-nowrap px-6 py-3 text-right text-xs text-slate-700">
                      {ev.input_tokens.toLocaleString("id-ID")} /{" "}
                      {ev.output_tokens.toLocaleString("id-ID")}
                    </td>
                    <td className="whitespace-nowrap px-6 py-3 text-right text-xs text-slate-700">
                      {ev.duration_ms.toLocaleString("id-ID")} ms
                    </td>
                    <td className="whitespace-nowrap px-6 py-3 text-xs">
                      <span
                        className={`inline-flex rounded-full px-2 py-0.5 font-medium ${
                          ev.status === "completed"
                            ? "bg-emerald-100 text-emerald-800"
                            : "bg-rose-100 text-rose-800"
                        }`}
                      >
                        {ev.status === "completed" ? "Selesai" : "Gagal"}
                      </span>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}

        <div className="flex items-center justify-between border-t border-slate-200 px-6 py-3 text-xs text-slate-600">
          <span>
            Halaman {usagePage} dari {usageMaxPage}
          </span>
          <div className="flex gap-2">
            <button
              type="button"
              disabled={usagePage <= 1}
              onClick={() => setUsagePage((prev) => Math.max(1, prev - 1))}
              className="rounded border border-slate-300 px-2.5 py-1 hover:bg-slate-50 disabled:opacity-50"
            >
              Sebelumnya
            </button>
            <button
              type="button"
              disabled={usagePage >= usageMaxPage}
              onClick={() => setUsagePage((prev) => prev + 1)}
              className="rounded border border-slate-300 px-2.5 py-1 hover:bg-slate-50 disabled:opacity-50"
            >
              Berikutnya
            </button>
          </div>
        </div>
      </section>
    </AppShell>
  );
}
