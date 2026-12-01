"use client";

import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";
import { useEffect, useState, type ReactNode } from "react";

import { useAppSession } from "@/lib/session-context";

interface AppShellProps {
  title: string;
  description?: string;
  actions?: ReactNode;
  children: ReactNode;
}

const ROLE_LABELS: Record<string, string> = {
  owner: "Owner",
  admin: "Admin",
  editor: "Editor",
  member: "Member",
};

export function AppShell({ title, description, actions, children }: AppShellProps) {
  const pathname = usePathname() || "/";
  const router = useRouter();
  const {
    status,
    user,
    workspaces,
    activeWorkspace,
    errorMessage,
    switchWorkspace,
    logout,
  } = useAppSession();
  const [mobileMenuOpen, setMobileMenuOpen] = useState(false);

  useEffect(() => {
    setMobileMenuOpen(false);
  }, [pathname]);

  useEffect(() => {
    if (status === "unauthenticated" && !pathname.startsWith("/login")) {
      const nextTarget = encodeURIComponent(pathname);
      router.replace(`/login?next=${nextTarget}`);
    }
  }, [status, pathname, router]);

  async function handleLogout() {
    await logout();
    router.push("/login");
  }

  const isPersonalWorkspace = activeWorkspace?.type === "personal";

  const navItems = [
    { href: "/", label: "Dasbor" },
    { href: "/documents", label: "Dokumen" },
    { href: "/templates", label: "Templat" },
    ...(!isPersonalWorkspace ? [{ href: "/workspaces", label: "Anggota Workspace" }] : []),
    { href: "/credits", label: "Kredit & Penggunaan" },
    { href: "/settings", label: "Pengaturan Akun" },
  ];

  function renderSidebarContent() {
    return (
      <div className="flex h-full flex-col justify-between bg-white px-4 py-5 text-slate-900">
        <div className="space-y-6">
          <div className="flex items-center justify-between border-b border-slate-200 pb-4">
            <Link href="/" className="block">
              <span className="text-lg font-semibold tracking-tight text-slate-950">Notula</span>
              <span className="block text-xs text-slate-500">Ruang Kerja Dokumen</span>
            </Link>
          </div>

          <div className="space-y-2">
            <label
              htmlFor="shell-workspace-select"
              className="block text-[11px] font-semibold uppercase tracking-wider text-slate-500"
            >
              Workspace Aktif
            </label>
            <select
              id="shell-workspace-select"
              aria-label="Workspace Aktif"
              value={activeWorkspace?.id ?? ""}
              onChange={(event) => switchWorkspace(event.target.value)}
              disabled={workspaces.length === 0}
              className="w-full rounded-lg border border-slate-300 bg-slate-50 px-3 py-2 text-sm font-medium text-slate-900 focus:border-slate-500 focus:bg-white focus:outline-none"
            >
              {workspaces.length === 0 ? (
                <option value="">Tidak ada workspace</option>
              ) : (
                workspaces.map((ws) => (
                  <option key={ws.id} value={ws.id}>
                    {ws.name} ({ws.type === "personal" ? "Personal" : "Organisasi"})
                  </option>
                ))
              )}
            </select>
            <Link
              href="/workspaces"
              className="inline-flex text-xs font-medium text-slate-600 underline-offset-2 hover:text-slate-900 hover:underline"
            >
              {isPersonalWorkspace ? "Buat atau gabung organisasi" : "Kelola workspace"}
            </Link>
          </div>

          <nav aria-label="Navigasi utama" className="space-y-1">
            {navItems.map((item) => {
              const isActive =
                item.href === "/"
                  ? pathname === "/"
                  : pathname === item.href || pathname.startsWith(`${item.href}/`);
              return (
                <Link
                  key={item.href}
                  href={item.href}
                  onClick={() => setMobileMenuOpen(false)}
                  aria-current={isActive ? "page" : undefined}
                  className={`block rounded-lg px-3 py-2 text-sm font-medium transition ${
                    isActive
                      ? "bg-slate-900 text-white"
                      : "text-slate-700 hover:bg-slate-100 hover:text-slate-950"
                  }`}
                >
                  {item.label}
                </Link>
              );
            })}
          </nav>
        </div>

        <div className="space-y-3 border-t border-slate-200 pt-4">
          {user && (
            <div className="rounded-lg bg-slate-50 px-3 py-2.5 text-xs">
              <div className="truncate font-semibold text-slate-900">{user.display_name}</div>
              <div className="truncate text-slate-600">{user.email}</div>
              {activeWorkspace && (
                <div className="mt-1 inline-flex rounded bg-slate-200 px-1.5 py-0.5 text-[11px] font-medium text-slate-800">
                  Peran: {ROLE_LABELS[activeWorkspace.my_role] ?? activeWorkspace.my_role}
                </div>
              )}
            </div>
          )}
          <button
            type="button"
            onClick={() => void handleLogout()}
            className="w-full rounded-lg border border-slate-300 px-3 py-2 text-left text-sm font-medium text-slate-700 hover:bg-slate-100 hover:text-slate-950"
          >
            Keluar
          </button>
        </div>
      </div>
    );
  }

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
      <main className="mx-auto flex min-h-screen max-w-lg flex-col justify-center px-6 py-12">
        <section className="space-y-4 rounded-xl border border-slate-200 bg-white p-6 shadow-sm">
          <h1 className="text-xl font-semibold text-slate-950">Sesi Masuk Diperlukan</h1>
          <p className="text-sm leading-relaxed text-slate-600">
            Silakan masuk ke akun Anda untuk mengakses halaman{" "}
            <span className="font-medium text-slate-900">{title}</span>.
          </p>
          {errorMessage && (
            <p role="alert" className="rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-800">
              {errorMessage}
            </p>
          )}
          <div className="flex flex-wrap gap-3 pt-1">
            <Link
              href="/login"
              className="rounded-lg bg-slate-900 px-4 py-2 text-sm font-medium text-white hover:bg-slate-800"
            >
              Masuk
            </Link>
            <Link
              href="/register"
              className="rounded-lg border border-slate-300 px-4 py-2 text-sm font-medium text-slate-800 hover:bg-slate-50"
            >
              Daftar Akun
            </Link>
          </div>
        </section>
      </main>
    );
  }

  return (
    <div className="min-h-screen bg-slate-50 text-slate-900 md:flex">
      {/* Desktop Sidebar */}
      <aside className="hidden border-r border-slate-200 md:block md:w-64 md:shrink-0">
        <div className="sticky top-0 h-screen overflow-y-auto">{renderSidebarContent()}</div>
      </aside>

      {/* Mobile Header + Drawer */}
      <div className="flex min-w-0 flex-1 flex-col">
        <header className="sticky top-0 z-20 flex items-center justify-between border-b border-slate-200 bg-white px-4 py-3 md:hidden">
          <div className="flex items-center gap-3">
            <button
              type="button"
              aria-label="Buka menu navigasi"
              aria-expanded={mobileMenuOpen}
              onClick={() => setMobileMenuOpen((prev) => !prev)}
              className="rounded-lg border border-slate-300 px-2.5 py-1.5 text-sm font-medium text-slate-700 hover:bg-slate-100"
            >
              Menu
            </button>
            <Link href="/" className="text-base font-semibold text-slate-950">
              Notula
            </Link>
          </div>
          <span className="max-w-[160px] truncate text-xs font-medium text-slate-600">
            {activeWorkspace?.name ?? ""}
          </span>
        </header>

        {mobileMenuOpen && (
          <div className="fixed inset-0 z-30 flex md:hidden" role="dialog" aria-modal="true" aria-label="Menu navigasi">
            <div className="w-72 max-w-[85vw] border-r border-slate-200 bg-white shadow-xl">
              <div className="flex items-center justify-end border-b border-slate-200 px-4 py-2">
                <button
                  type="button"
                  aria-label="Tutup menu navigasi"
                  onClick={() => setMobileMenuOpen(false)}
                  className="rounded px-2 py-1 text-xs font-medium text-slate-600 hover:bg-slate-100"
                >
                  Tutup
                </button>
              </div>
              <div className="h-[calc(100%-41px)] overflow-y-auto">{renderSidebarContent()}</div>
            </div>
            <button
              type="button"
              aria-label="Tutup latar menu"
              onClick={() => setMobileMenuOpen(false)}
              className="flex-1 bg-slate-950/40"
            />
          </div>
        )}

        <main className="mx-auto w-full max-w-6xl flex-1 px-4 py-6 sm:px-6 lg:px-8">
          <div className="mb-6 flex flex-col gap-3 border-b border-slate-200 pb-5 sm:flex-row sm:items-center sm:justify-between">
            <div className="space-y-1">
              <h1 className="text-2xl font-semibold tracking-tight text-slate-950">{title}</h1>
              {description && <p className="text-sm text-slate-600">{description}</p>}
            </div>
            {actions && <div className="flex flex-wrap items-center gap-2">{actions}</div>}
          </div>
          {children}
        </main>
      </div>
    </div>
  );
}

