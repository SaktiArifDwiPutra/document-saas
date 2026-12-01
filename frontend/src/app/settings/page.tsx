"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect, useState } from "react";

import { AppShell } from "@/components/AppShell";
import { ApiClientError, fetchCurrentUser, forgotPassword, type UserProfile } from "@/lib/auth";
import { useAppSession } from "@/lib/session-context";

export default function SettingsPage() {
  const router = useRouter();
  const { status, accessToken, user, logout } = useAppSession();
  const [profile, setProfile] = useState<UserProfile | null>(user);
  const [loading, setLoading] = useState(false);
  const [sendingReset, setSendingReset] = useState(false);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);
  const [statusMessage, setStatusMessage] = useState<string | null>(null);

  useEffect(() => {
    if (status !== "authenticated" || !accessToken) {
      return;
    }
    let cancelled = false;
    setLoading(true);
    setErrorMessage(null);

    void fetchCurrentUser(accessToken)
      .then((data) => {
        if (!cancelled) {
          setProfile(data);
        }
      })
      .catch((err) => {
        if (!cancelled) {
          setErrorMessage(
            err instanceof ApiClientError ? err.message : "Gagal memuat profil akun.",
          );
        }
      })
      .finally(() => {
        if (!cancelled) {
          setLoading(false);
        }
      });

    return () => {
      cancelled = true;
    };
  }, [status, accessToken]);

  async function handleRequestPasswordReset() {
    const email = profile?.email ?? user?.email;
    if (!email) {
      return;
    }
    setSendingReset(true);
    setErrorMessage(null);
    setStatusMessage(null);
    try {
      const res = await forgotPassword(email);
      setStatusMessage(res.message);
    } catch (err) {
      setErrorMessage(
        err instanceof ApiClientError ? err.message : "Gagal mengirim permintaan reset kata sandi.",
      );
    } finally {
      setSendingReset(false);
    }
  }

  async function handleLogoutAll() {
    await logout();
    router.push("/login");
  }

  const displayedProfile = profile ?? user;

  return (
    <AppShell
      title="Pengaturan Akun"
      description="Informasi profil pengguna, verifikasi email, dan pengelolaan keamanan sesi Anda."
    >
      {errorMessage && (
        <div
          role="alert"
          className="mb-6 rounded-xl border border-rose-200 bg-rose-50 px-4 py-3 text-sm text-rose-800"
        >
          {errorMessage}
        </div>
      )}

      {statusMessage && (
        <div
          role="status"
          className="mb-6 rounded-xl border border-emerald-200 bg-emerald-50 px-4 py-3 text-sm text-emerald-800"
        >
          {statusMessage}
        </div>
      )}

      <div className="grid gap-6 lg:grid-cols-2">
        <section className="rounded-xl border border-slate-200 bg-white p-6 shadow-sm">
          <h2 className="text-base font-semibold text-slate-950">Profil Pengguna</h2>
          <p className="mt-1 text-xs text-slate-600">
            Detail identitas akun yang terhubung dengan seluruh workspace Anda.
          </p>

          {loading && !displayedProfile ? (
            <p className="mt-4 text-sm text-slate-500">Memuat profil...</p>
          ) : displayedProfile ? (
            <dl className="mt-5 space-y-4 text-sm">
              <div>
                <dt className="text-xs font-medium uppercase tracking-wider text-slate-500">
                  Nama Tampilan
                </dt>
                <dd className="mt-1 font-medium text-slate-950">{displayedProfile.display_name}</dd>
              </div>

              <div>
                <dt className="text-xs font-medium uppercase tracking-wider text-slate-500">
                  Alamat Email
                </dt>
                <dd className="mt-1 font-medium text-slate-950">{displayedProfile.email}</dd>
              </div>

              <div>
                <dt className="text-xs font-medium uppercase tracking-wider text-slate-500">
                  Status Verifikasi Email
                </dt>
                <dd className="mt-1 flex flex-wrap items-center gap-3">
                  <span
                    className={`inline-flex rounded-full px-2.5 py-0.5 text-xs font-medium ${
                      displayedProfile.email_verified
                        ? "bg-emerald-100 text-emerald-800"
                        : "bg-amber-100 text-amber-800"
                    }`}
                  >
                    {displayedProfile.email_verified ? "Terverifikasi" : "Belum Terverifikasi"}
                  </span>
                  {!displayedProfile.email_verified && (
                    <Link
                      href="/verify-email"
                      className="text-xs font-medium text-slate-700 underline hover:text-slate-950"
                    >
                      Masukkan token verifikasi
                    </Link>
                  )}
                </dd>
              </div>

              <div>
                <dt className="text-xs font-medium uppercase tracking-wider text-slate-500">
                  Status Akun
                </dt>
                <dd className="mt-1 text-slate-800">{displayedProfile.status}</dd>
              </div>
            </dl>
          ) : null}
        </section>

        <section className="space-y-5 rounded-xl border border-slate-200 bg-white p-6 shadow-sm">
          <div>
            <h2 className="text-base font-semibold text-slate-950">Keamanan & Sesi</h2>
            <p className="mt-1 text-xs text-slate-600">
              Pembaruan kata sandi dan pengelolaan sesi masuk aktif.
            </p>
          </div>

          <div className="space-y-3 rounded-lg border border-slate-200 bg-slate-50 p-4">
            <h3 className="text-sm font-medium text-slate-900">Pemulihan Kata Sandi</h3>
            <p className="text-xs text-slate-600">
              Minta token pemulihan untuk mengatur ulang kata sandi akun ini.
            </p>
            <div className="flex flex-wrap items-center gap-3">
              <button
                type="button"
                disabled={sendingReset}
                onClick={() => void handleRequestPasswordReset()}
                className="rounded-lg border border-slate-300 bg-white px-3.5 py-2 text-xs font-medium text-slate-800 hover:bg-slate-100 disabled:opacity-60"
              >
                {sendingReset ? "Mengirim..." : "Kirim Tautan Reset Kata Sandi"}
              </button>
              <Link
                href="/reset-password"
                className="text-xs font-medium text-slate-700 underline hover:text-slate-950"
              >
                Atur ulang dengan token
              </Link>
            </div>
          </div>

          <div className="space-y-3 rounded-lg border border-slate-200 bg-slate-50 p-4">
            <h3 className="text-sm font-medium text-slate-900">Keluar Sesi</h3>
            <p className="text-xs text-slate-600">
              Akhiri sesi masuk Anda pada perangkat ini dan hapus token refresh aktif.
            </p>
            <button
              type="button"
              onClick={() => void handleLogoutAll()}
              className="rounded-lg bg-slate-900 px-4 py-2 text-xs font-medium text-white hover:bg-slate-800"
            >
              Keluar dari Akun
            </button>
          </div>
        </section>
      </div>
    </AppShell>
  );
}

