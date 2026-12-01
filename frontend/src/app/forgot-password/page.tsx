"use client";

import Link from "next/link";
import { FormEvent, useState } from "react";

import { ApiClientError, forgotPassword } from "@/lib/auth";

export default function ForgotPasswordPage() {
  const [email, setEmail] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);
  const [statusMessage, setStatusMessage] = useState<string | null>(null);

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setSubmitting(true);
    setErrorMessage(null);
    setStatusMessage(null);

    try {
      const result = await forgotPassword(email);
      setStatusMessage(result.message);
    } catch (err) {
      setErrorMessage(
        err instanceof ApiClientError
          ? err.message
          : "Tidak dapat memproses permintaan reset kata sandi.",
      );
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <main className="mx-auto flex min-h-screen max-w-md flex-col justify-center px-6 py-12">
      <div className="rounded-2xl border border-slate-200 bg-white p-8 shadow-sm">
        <h1 className="text-2xl font-semibold text-slate-950">Lupa Kata Sandi</h1>
        <p className="mt-1 text-sm text-slate-600">
          Masukkan email akun Anda. Jika terdaftar, instruksi pemulihan akan dikirimkan.
        </p>

        <form onSubmit={(e) => void handleSubmit(e)} className="mt-6 space-y-4">
          <div className="space-y-1">
            <label htmlFor="forgot-email" className="block text-sm font-medium text-slate-700">
              Email Terdaftar
            </label>
            <input
              id="forgot-email"
              type="email"
              required
              value={email}
              onChange={(event) => setEmail(event.target.value)}
              placeholder="nama@perusahaan.com"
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
              <Link href="/reset-password" className="inline-block text-xs font-medium underline">
                Sudah menerima token? Atur ulang kata sandi di sini
              </Link>
            </div>
          )}

          <button
            type="submit"
            disabled={submitting}
            className="w-full rounded-lg bg-slate-900 px-4 py-2.5 text-sm font-medium text-white hover:bg-slate-800 disabled:opacity-60"
          >
            {submitting ? "Mengirim..." : "Kirim Permintaan Reset"}
          </button>
        </form>

        <div className="mt-6 flex items-center justify-between border-t border-slate-100 pt-4 text-xs text-slate-600">
          <Link href="/login" className="underline hover:text-slate-900">
            Kembali ke halaman masuk
          </Link>
          <Link href="/reset-password" className="underline hover:text-slate-900">
            Punya token reset?
          </Link>
        </div>
      </div>
    </main>
  );
}

