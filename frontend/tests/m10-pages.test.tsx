import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import DocumentsPage from "@/app/documents/page";
import ForgotPasswordPage from "@/app/forgot-password/page";
import ResetPasswordPage from "@/app/reset-password/page";
import SettingsPage from "@/app/settings/page";
import VerifyEmailPage from "@/app/verify-email/page";

function jsonOk(data: unknown) {
  return new Response(JSON.stringify({ success: true, data }), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });
}

describe("M10 Settings and Auth Recovery Pages", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it("submits forgot-password request and shows recovery guidance", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(() =>
        Promise.resolve(
          jsonOk({ message: "Jika email terdaftar, instruksi pemulihan telah dikirim." }),
        ),
      ),
    );

    render(<ForgotPasswordPage />);
    fireEvent.change(screen.getByLabelText("Email Terdaftar"), {
      target: { value: "sakti@example.com" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Kirim Permintaan Reset" }));

    await waitFor(() => {
      expect(
        screen.getByText("Jika email terdaftar, instruksi pemulihan telah dikirim."),
      ).toBeInTheDocument();
    });
  });

  it("validates password confirmation mismatch and submits reset-password token", async () => {
    const fetchMock = vi.fn(() =>
      Promise.resolve(jsonOk({ message: "Kata sandi berhasil diperbarui." })),
    );
    vi.stubGlobal("fetch", fetchMock);

    render(<ResetPasswordPage />);
    fireEvent.change(screen.getByLabelText("Token Pemulihan"), {
      target: { value: "reset-tok-123" },
    });
    fireEvent.change(screen.getByLabelText("Kata Sandi Baru"), {
      target: { value: "passwordbaru123" },
    });
    fireEvent.change(screen.getByLabelText("Konfirmasi Kata Sandi Baru"), {
      target: { value: "tidaksama123" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Simpan Kata Sandi Baru" }));

    expect(screen.getByText("Konfirmasi kata sandi tidak cocok.")).toBeInTheDocument();
    expect(fetchMock).not.toHaveBeenCalled();

    fireEvent.change(screen.getByLabelText("Konfirmasi Kata Sandi Baru"), {
      target: { value: "passwordbaru123" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Simpan Kata Sandi Baru" }));

    await waitFor(() => {
      expect(screen.getByText("Kata sandi berhasil diperbarui.")).toBeInTheDocument();
    });
  });

  it("verifies email token on /verify-email", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL) => {
        const url = String(input);
        if (url.endsWith("/auth/refresh")) {
          return Promise.resolve(
            new Response(
              JSON.stringify({
                success: false,
                error: { code: "UNAUTHENTICATED", message: "No session" },
              }),
              { status: 401, headers: { "Content-Type": "application/json" } },
            ),
          );
        }
        return Promise.resolve(
          jsonOk({
            id: "u-1",
            email: "sakti@example.com",
            display_name: "Sakti",
            email_verified: true,
            status: "active",
            created_at: "2026-11-20T00:00:00Z",
          }),
        );
      }),
    );

    render(<VerifyEmailPage />);
    fireEvent.change(screen.getByLabelText("Token Verifikasi"), {
      target: { value: "verify-tok-1" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Verifikasi Email" }));

    await waitFor(() => {
      expect(
        screen.getByText("Email sakti@example.com berhasil diverifikasi."),
      ).toBeInTheDocument();
    });
  });

  it("renders account profile, password reset trigger, and mobile drawer toggle on /settings", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL) => {
        const url = String(input);
        if (url.endsWith("/auth/refresh")) {
          return Promise.resolve(
            jsonOk({
              access_token: "tok-set",
              token_type: "bearer",
              expires_in: 900,
              csrf_token: "csrf-set",
              user: {
                id: "u-set",
                email: "sakti@example.com",
                display_name: "Sakti Putra",
                email_verified: false,
                status: "active",
                created_at: "2026-11-20T00:00:00Z",
              },
            }),
          );
        }
        if (url.includes("/workspaces?")) {
          return Promise.resolve(
            jsonOk({
              items: [
                {
                  id: "ws-p",
                  name: "Personal Sakti",
                  type: "personal",
                  owner_user_id: "u-set",
                  status: "active",
                  my_role: "owner",
                  created_at: "2026-11-20T00:00:00Z",
                  updated_at: "2026-11-20T00:00:00Z",
                },
              ],
              page: 1,
              page_size: 50,
              total: 1,
            }),
          );
        }
        if (url.endsWith("/auth/me")) {
          return Promise.resolve(
            jsonOk({
              id: "u-set",
              email: "sakti@example.com",
              display_name: "Sakti Putra",
              email_verified: false,
              status: "active",
              created_at: "2026-11-20T00:00:00Z",
            }),
          );
        }
        if (url.endsWith("/auth/forgot-password")) {
          return Promise.resolve(jsonOk({ message: "Tautan reset dikirim ke email Anda." }));
        }
        return Promise.reject(new Error(`Unexpected fetch ${url}`));
      }),
    );

    render(<SettingsPage />);

    await waitFor(() => {
      expect(screen.getByRole("heading", { name: "Pengaturan Akun" })).toBeInTheDocument();
      expect(screen.getByText("Belum Terverifikasi")).toBeInTheDocument();
    });

    // Mobile drawer menu toggle accessible
    fireEvent.click(screen.getByRole("button", { name: "Buka menu navigasi" }));
    expect(screen.getByRole("dialog", { name: "Menu navigasi" })).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Kirim Tautan Reset Kata Sandi" }));
    await waitFor(() => {
      expect(screen.getByText("Tautan reset dikirim ke email Anda.")).toBeInTheDocument();
    });
  });

  it("supports creating draft documents, submitting text sources, triggering AI processing, and switching workspace in AppShell", async () => {
    const docs: Array<Record<string, unknown>> = [];
    const sourcesByDoc: Record<string, Array<Record<string, unknown>>> = {};

    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const method = init?.method ?? "GET";
        if (url.endsWith("/auth/refresh")) {
          return Promise.resolve(
            jsonOk({
              access_token: "tok-doc-flow",
              token_type: "bearer",
              expires_in: 900,
              csrf_token: "csrf-doc-flow",
              user: {
                id: "u-doc",
                email: "doc@example.com",
                display_name: "Sakti",
                email_verified: true,
                status: "active",
                created_at: "2026-11-20T00:00:00Z",
              },
            }),
          );
        }
        if (url.includes("/workspaces?")) {
          return Promise.resolve(
            jsonOk({
              items: [
                {
                  id: "ws-personal",
                  name: "Personal Sakti",
                  type: "personal",
                  owner_user_id: "u-doc",
                  status: "active",
                  my_role: "owner",
                  created_at: "2026-11-20T00:00:00Z",
                  updated_at: "2026-11-20T00:00:00Z",
                },
                {
                  id: "ws-org",
                  name: "Tim Legal",
                  type: "organization",
                  owner_user_id: "u-doc",
                  status: "active",
                  my_role: "owner",
                  created_at: "2026-11-20T00:00:00Z",
                  updated_at: "2026-11-20T00:00:00Z",
                },
              ],
              page: 1,
              page_size: 50,
              total: 2,
            }),
          );
        }
        if (url.includes("/templates") && method === "GET") {
          return Promise.resolve(jsonOk({ items: [] }));
        }
        if (url.includes("/documents?") && method === "GET") {
          return Promise.resolve(jsonOk({ items: docs, total: docs.length, page: 1, page_size: 100 }));
        }
        if (url.endsWith("/workspaces/ws-personal/documents") && method === "POST") {
          const body = JSON.parse(String(init?.body ?? "{}")) as { title: string };
          const created = {
            id: "doc-new-1",
            workspace_id: "ws-personal",
            created_by_user_id: "u-doc",
            document_type: "meeting_minutes",
            title: body.title,
            status: "draft",
            current_version_id: null,
            selected_template_version_id: null,
            approved_version_id: null,
            created_at: "2026-11-20T00:00:00Z",
            updated_at: "2026-11-20T00:00:00Z",
            current_version: null,
            sources_count: 0,
            jobs: [],
            review_readiness: null,
            latest_artifact: null,
          };
          docs.unshift(created);
          sourcesByDoc[created.id] = [];
          return Promise.resolve(jsonOk(created));
        }
        if (url.endsWith("/workspaces/ws-personal/documents/doc-new-1/sources") && method === "POST") {
          const src = {
            id: "src-1",
            workspace_id: "ws-personal",
            document_id: "doc-new-1",
            document_version_id: null,
            source_bundle_id: "bundle-1",
            source_type: "text",
            has_stored_object: false,
            source_name: "Catatan Rapat",
            content_hash: "a".repeat(64),
            validation_status: "valid",
            metadata: {},
            extracted_text_preview: "Isi rapat penting",
            created_by_user_id: "u-doc",
            created_at: "2026-11-20T00:01:00Z",
          };
          sourcesByDoc["doc-new-1"] = [src];
          return Promise.resolve(jsonOk(src));
        }
        if (url.endsWith("/documents/doc-new-1/process") && method === "POST") {
          docs[0] = { ...(docs[0] as object), status: "processing" };
          return Promise.resolve(
            jsonOk({
              document: docs[0],
              source_bundle_id: "bundle-1",
              jobs: [],
              reservation_id: "res-1",
              reserved_credits: 5,
            }),
          );
        }
        if (url.endsWith("/documents/doc-new-1") && method === "GET") {
          return Promise.resolve(jsonOk(docs[0]));
        }
        if (url.endsWith("/documents/doc-new-1/sources") && method === "GET") {
          const items = sourcesByDoc["doc-new-1"] ?? [];
          return Promise.resolve(jsonOk({ items, total: items.length }));
        }
        if (url.endsWith("/documents/doc-new-1/versions") && method === "GET") {
          return Promise.resolve(jsonOk({ items: [], total: 0 }));
        }
        return Promise.reject(new Error(`Unexpected fetch ${method} ${url}`));
      }),
    );

    render(<DocumentsPage />);

    await waitFor(() => {
      expect(screen.getByRole("button", { name: "+ Buat Dokumen Baru" })).toBeInTheDocument();
    });

    // Personal workspace hides Anggota Workspace
    expect(screen.queryByRole("link", { name: "Anggota Workspace" })).not.toBeInTheDocument();

    // Switch to Org workspace reveals Anggota Workspace
    fireEvent.change(screen.getByLabelText("Workspace Aktif"), {
      target: { value: "ws-org" },
    });
    expect(screen.getByRole("link", { name: "Anggota Workspace" })).toBeInTheDocument();

    // Switch back to personal and create document
    fireEvent.change(screen.getByLabelText("Workspace Aktif"), {
      target: { value: "ws-personal" },
    });
    fireEvent.click(screen.getByRole("button", { name: "+ Buat Dokumen Baru" }));
    fireEvent.change(screen.getByLabelText("Judul Dokumen"), {
      target: { value: "Notulen Sprint M10" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Buat Draf Dokumen" }));

    await waitFor(() => {
      expect(screen.getByRole("heading", { name: "Notulen Sprint M10" })).toBeInTheDocument();
    });

    fireEvent.change(screen.getByPlaceholderText("Tempel catatan atau transkrip rapat di sini..."), {
      target: { value: "Keputusan rapat: finalisasi seluruh halaman M10." },
    });
    fireEvent.click(screen.getByRole("button", { name: "Tambah Sumber Teks" }));

    await waitFor(() => {
      expect(screen.getByText("Sumber teks berhasil ditambahkan ke dokumen.")).toBeInTheDocument();
    });

    const processBtn = screen.getByRole("button", { name: "Proses Dokumen (AI)" });
    expect(processBtn).toBeEnabled();
    fireEvent.click(processBtn);

    await waitFor(() => {
      expect(screen.getByText("Pemrosesan AI telah dimasukkan ke antrean.")).toBeInTheDocument();
    });
  });
});

