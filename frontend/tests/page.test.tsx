import { render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import HomePage from "@/app/page";

function jsonOk(data: unknown) {
  return new Response(JSON.stringify({ success: true, data }), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });
}

function jsonFail(code: string, message: string, status = 401) {
  return new Response(JSON.stringify({ success: false, error: { code, message } }), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

describe("HomePage dashboard & unauthenticated entry", () => {
  it("renders Indonesian-first landing CTAs when unauthenticated", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(() => Promise.resolve(jsonFail("UNAUTHENTICATED", "Sesi tidak ditemukan", 401))),
    );

    render(<HomePage />);

    await waitFor(() => {
      expect(
        screen.getByRole("heading", {
          name: "Penyusunan Dokumen Berbasis Sumber dengan Persetujuan Manusia",
        }),
      ).toBeInTheDocument();
    });
    expect(screen.getByRole("link", { name: "Masuk ke Ruang Kerja" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Daftar Akun Baru" })).toBeInTheDocument();
  });

  it("hydrates workspace dashboard KPIs and recent documents when authenticated", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL) => {
        const url = String(input);
        if (url.endsWith("/auth/refresh")) {
          return Promise.resolve(
            jsonOk({
              access_token: "tok-home",
              token_type: "bearer",
              expires_in: 900,
              csrf_token: "csrf-home",
              user: {
                id: "u-home",
                email: "sakti@example.com",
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
                  owner_user_id: "u-home",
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
        if (url.endsWith("/workspaces/ws-personal/credits")) {
          return Promise.resolve(
            jsonOk({
              id: "wal-1",
              workspace_id: "ws-personal",
              available_balance: 120,
              reserved_balance: 10,
              total_balance: 130,
              updated_at: "2026-11-20T00:00:00Z",
            }),
          );
        }
        if (url.includes("/workspaces/ws-personal/documents?")) {
          return Promise.resolve(
            jsonOk({
              items: [
                {
                  id: "doc-dash-1",
                  workspace_id: "ws-personal",
                  created_by_user_id: "u-home",
                  document_type: "meeting_minutes",
                  title: "Notulen Rapat Mingguan",
                  status: "review_required",
                  current_version_id: "ver-1",
                  selected_template_version_id: null,
                  approved_version_id: null,
                  created_at: "2026-11-20T00:00:00Z",
                  updated_at: "2026-11-20T01:00:00Z",
                },
              ],
              total: 1,
              page: 1,
              page_size: 5,
            }),
          );
        }
        if (url.includes("/workspaces/ws-personal/templates")) {
          return Promise.resolve(jsonOk({ items: [{ id: "tpl-1" }] }));
        }
        if (url.endsWith("/workspaces/ws-personal/usage/summary")) {
          return Promise.resolve(
            jsonOk({
              workspace_id: "ws-personal",
              total_events: 4,
              completed_events: 4,
              failed_events: 0,
              total_input_tokens: 1200,
              total_output_tokens: 800,
              total_estimated_cost_minor_units: 50,
              total_duration_ms: 4200,
            }),
          );
        }
        return Promise.reject(new Error(`Unexpected fetch ${url}`));
      }),
    );

    render(<HomePage />);

    await waitFor(() => {
      expect(screen.getByRole("heading", { name: "Dasbor Workspace" })).toBeInTheDocument();
      expect(screen.getByText("Notulen Rapat Mingguan")).toBeInTheDocument();
    });
    expect(screen.getByText("120")).toBeInTheDocument();
    expect(screen.queryByText("Anggota Workspace")).not.toBeInTheDocument();
  });
});
