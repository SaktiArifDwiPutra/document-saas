"use client";

import Link from "next/link";
import { FormEvent, useCallback, useEffect, useState } from "react";

import { ApiClientError, verifyEmail, type UserProfile } from "@/lib/auth";
import { useAppSession } from "@/lib/session-context";

export default function VerifyEmailPage() {
  const { status, refreshUser } = useAppSession();
  const [token, setToken] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);
  const [verifiedUser, setVerifiedUser] = useState<UserProfile | null>(null);

  const performVerification = useCallback(
    async (rawToken: string) => {
      const cleaned = rawToken.trim();
      if (!cleaned) {
        setErrorMessage("Token verifikasi wajib diisi.");
        return;
      }
      setSubmitting(true);
      setErrorMessage(null);
      try {
        const profile = await verifyEmail(cleaned);
        setVerifiedUser(profile);
        if (status === "authenticated") {
          await refreshUser().catch(() => null);
        }
      } catch (err) {
        setErrorMessage(
          err instanceof ApiClientError ? err.message : "Token verifikasi tidak valid atau kedaluwarsa.",
        );
      } finally {
        setSubmitting(false);
      }
    },
    [status, refreshUser],
  );

  useEffect(() => {
    if (typeof window === "undefined") {
      return;
    }
    const params = new URLSearchParams(window.location.search);
    const queryToken = params.get("token");
    if (queryToken && queryToken.trim()) {
      const cleaned = queryToken.trim();
      setToken(cleaned);
      void performVerification(cleaned);
    }
  }, [performVerification]);

  function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    void performVerification(token);
  }

  return (
    <main className="mx-auto flex min-h-screen max-w-md flex-col justify-center px-6 py-12">
      <div className="rounded-2xl border border-slate-200 bg-white p-8 shadow-sm">
        <h1 className="text-2xl font-semibold text-slate-950">Verifikasi Email</h1>
        <p className="mt-1 text-sm text-slate-600">
          Masukkan atau konfirmasi token verifikasi email akun Anda.
        </p>

        <form onSubmit={handleSubmit} className="mt-6 space-y-4">
          <div className="space-y-1">
            <label htmlFor="verify-token" className="block text-sm font-medium text-slate-700">
              Token Verifikasi
            </label>
            <input
              id="verify-token"
              type="text"
              required
              value={token}
              onChange={(event) => setToken(event.target.value)}
              placeholder="Tempel token verifikasi email"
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

          {verifiedUser && (
            <div
              role="status"
              className="space-y-2 rounded-lg border border-emerald-200 bg-emerald-50 px-3 py-2.5 text-sm text-emerald-800"
            >
              <p>Email {verifiedUser.email} berhasil diverifikasi.</p>
              <div className="flex flex-wrap gap-3 text-xs font-medium underline">
                <Link href="/login">Masuk</Link>
                <Link href="/">Buka Dasbor</Link>
              </div>
            </div>
          )}

          <button
            type="submit"
            disabled={submitting}
            className="w-full rounded-lg bg-slate-900 px-4 py-2.5 text-sm font-medium text-white hover:bg-slate-800 disabled:opacity-60"
          >
            {submitting ? "Memverifikasi..." : "Verifikasi Email"}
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

