"use client";

import Link from "next/link";
import { FormEvent, useEffect, useState } from "react";

import { ApiClientError, resetPassword } from "@/lib/auth";

export default function ResetPasswordPage() {
  const [token, setToken] = useState("");
  const [newPassword, setNewPassword] = useState("");
  const [confirmPassword, setConfirmPassword] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);
  const [statusMessage, setStatusMessage] = useState<string | null>(null);

  useEffect(() => {
    if (typeof window === "undefined") {
      return;
    }
    const params = new URLSearchParams(window.location.search);
    const queryToken = params.get("token");
    if (queryToken && queryToken.trim()) {
      setToken(queryToken.trim());
    }
  }, []);

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setErrorMessage(null);
    setStatusMessage(null);

    if (newPassword !== confirmPassword) {
      setErrorMessage("Konfirmasi kata sandi tidak cocok.");
      return;
    }

    setSubmitting(true);
    try {
      const result = await resetPassword(token.trim(), newPassword);
      setStatusMessage(result.message);
      setNewPassword("");
      setConfirmPassword("");
    } catch (err) {
      setErrorMessage(
        err instanceof ApiClientError ? err.message : "Gagal mengatur ulang kata sandi.",
      );
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <main className="mx-auto flex min-h-screen max-w-md flex-col justify-center px-6 py-12">
      <div className="rounded-2xl border border-slate-200 bg-white p-8 shadow-sm">
        <h1 className="text-2xl font-semibold text-slate-950">Atur Ulang Kata Sandi</h1>
        <p className="mt-1 text-sm text-slate-600">
          Masukkan token pemulihan beserta kata sandi baru Anda.
        </p>

        <form onSubmit={(e) => void handleSubmit(e)} className="mt-6 space-y-4">
          <div className="space-y-1">
            <label htmlFor="reset-token" className="block text-sm font-medium text-slate-700">
              Token Pemulihan
            </label>
            <input
              id="reset-token"
              type="text"
              required
              value={token}
              onChange={(event) => setToken(event.target.value)}
              placeholder="Tempel token reset kata sandi"
              className="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm text-slate-900 focus:border-slate-500 focus:outline-none"
            />
          </div>

          <div className="space-y-1">
            <label htmlFor="new-password" className="block text-sm font-medium text-slate-700">
              Kata Sandi Baru
            </label>
            <input
              id="new-password"
              type="password"
              required
              minLength={8}
              value={newPassword}
              onChange={(event) => setNewPassword(event.target.value)}
              placeholder="Minimal 8 karakter"
              className="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm text-slate-900 focus:border-slate-500 focus:outline-none"
            />
          </div>

          <div className="space-y-1">
            <label htmlFor="confirm-password" className="block text-sm font-medium text-slate-700">
              Konfirmasi Kata Sandi Baru
            </label>
            <input
              id="confirm-password"
              type="password"
              required
              minLength={8}
              value={confirmPassword}
              onChange={(event) => setConfirmPassword(event.target.value)}
              placeholder="Ulangi kata sandi baru"
              className="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm text-slate-900 focus:border-slate-500 focus:outline-none"
            />
          </div>

          {errorMessage && (
            <p
              role="alert"
              className="rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-sm text-rose-800"
            >
              {errorMessage}
            </p>
          )}

          {statusMessage && (
            <div
              role="status"
              className="space-y-2 rounded-lg border border-emerald-200 bg-emerald-50 px-3 py-2.5 text-sm text-emerald-800"
            >
              <p>{statusMessage}</p>
              <Link href="/login" className="inline-block text-xs font-medium underline">
                Masuk dengan kata sandi baru
              </Link>
            </div>
          )}

          <button
            type="submit"
            disabled={submitting}
            className="w-full rounded-lg bg-slate-900 px-4 py-2.5 text-sm font-medium text-white hover:bg-slate-800 disabled:opacity-60"
          >
            {submitting ? "Menyimpan..." : "Simpan Kata Sandi Baru"}
          </button>
        </form>

        <p className="mt-6 text-center text-xs text-slate-600">
          <Link href="/login" className="underline hover:text-slate-900">
            Kembali ke halaman masuk
          </Link>
        </p>
      </div>
    </main>
  );
}

