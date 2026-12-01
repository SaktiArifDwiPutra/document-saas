import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import CreditsPage from "@/app/credits/page";
import {
  getWorkspaceCredits,
  listCreditPackages,
  listWorkspaceCreditTransactions,
} from "@/lib/credits";

describe("Frontend credit wallet and ledger helpers", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it("fetches workspace wallet summary, transactions, and credit packages", async () => {
    const walletPayload = {
      id: "wallet-1",
      workspace_id: "ws-1",
      available_balance: 25,
      reserved_balance: 5,
      total_balance: 30,
      updated_at: "2026-11-18T00:00:00Z",
    };
    const txPayload = {
      items: [
        {
          id: "tx-1",
          wallet_id: "wallet-1",
          workspace_id: "ws-1",
          transaction_type: "grant",
          amount: 30,
          reference_type: "beta_complimentary_grant",
          reference_id: "ws-1",
          idempotency_key: "initial_beta_grant:ws-1",
          description: "Alokasi kredit beta awal",
          created_by_user_id: "user-1",
          created_at: "2026-11-18T00:00:00Z",
        },
      ],
      page: 1,
      page_size: 10,
      total: 1,
    };
    const packagesPayload = {
      items: [
        {
          id: "pkg-1",
          name: "Paket Beta",
          credits: 100,
          price_minor_units: 0,
          currency: "IDR",
          workspace_type: "all",
          is_active: true,
        },
      ],
    };

    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ success: true, data: walletPayload }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        }),
      )
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ success: true, data: txPayload }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        }),
      )
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ success: true, data: packagesPayload }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        }),
      );
    vi.stubGlobal("fetch", fetchMock);

    const wallet = await getWorkspaceCredits("jwt-1", "ws-1");
    expect(wallet.available_balance).toBe(25);
    expect(wallet.reserved_balance).toBe(5);
    expect(wallet.total_balance).toBe(30);
    expect(fetchMock).toHaveBeenNthCalledWith(
      1,
      "http://localhost:8000/api/v1/workspaces/ws-1/credits",
      expect.objectContaining({
        method: "GET",
        headers: { Authorization: "Bearer jwt-1" },
      }),
    );

    const txs = await listWorkspaceCreditTransactions("jwt-1", "ws-1", 1, 10);
    expect(txs.items).toHaveLength(1);
    expect(fetchMock).toHaveBeenNthCalledWith(
      2,
      "http://localhost:8000/api/v1/workspaces/ws-1/credits/transactions?page=1&page_size=10",
      expect.objectContaining({
        method: "GET",
        headers: { Authorization: "Bearer jwt-1" },
      }),
    );

    const packages = await listCreditPackages("organization");
    expect(packages.items[0]?.name).toBe("Paket Beta");
    expect(fetchMock).toHaveBeenNthCalledWith(
      3,
      "http://localhost:8000/api/v1/credit-packages?workspace_type=organization",
      expect.objectContaining({ method: "GET" }),
    );
  });

  it("renders credit wallet summary, ledger, AI usage, and disabled payment banner on /credits", async () => {
    const ws = {
      id: "ws-personal-1",
      name: "Workspace Pribadi - Sakti",
      type: "personal",
      owner_user_id: "user-1",
      status: "active",
      my_role: "owner",
      created_at: "2026-11-18T00:00:00Z",
      updated_at: "2026-11-18T00:00:00Z",
    };
    const fetchMock = vi.fn((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith("/auth/refresh")) {
        return Promise.resolve(
          new Response(
            JSON.stringify({
              success: true,
              data: {
                access_token: "jwt-token-1",
                token_type: "bearer",
                expires_in: 900,
                csrf_token: "csrf-1",
                user: {
                  id: "user-1",
                  email: "sakti@example.com",
                  display_name: "Sakti",
                  email_verified: true,
                  status: "active",
                  created_at: "2026-11-18T00:00:00Z",
                },
              },
            }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          ),
        );
      }
      if (url.includes("/workspaces?")) {
        return Promise.resolve(
          new Response(
            JSON.stringify({
              success: true,
              data: { items: [ws], page: 1, page_size: 50, total: 1 },
            }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          ),
        );
      }
      if (url.endsWith("/workspaces/ws-personal-1/credits")) {
        return Promise.resolve(
          new Response(
            JSON.stringify({
              success: true,
              data: {
                id: "wallet-1",
                workspace_id: "ws-personal-1",
                available_balance: 20,
                reserved_balance: 5,
                total_balance: 25,
                updated_at: "2026-11-18T00:00:00Z",
              },
            }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          ),
        );
      }
      if (url.includes("/workspaces/ws-personal-1/credits/transactions")) {
        return Promise.resolve(
          new Response(
            JSON.stringify({
              success: true,
              data: {
                items: [
                  {
                    id: "tx-1",
                    wallet_id: "wallet-1",
                    workspace_id: "ws-personal-1",
                    transaction_type: "grant",
                    amount: 25,
                    reference_type: "beta_complimentary_grant",
                    reference_id: "ws-personal-1",
                    idempotency_key: "initial_beta_grant:ws-personal-1",
                    description: "Alokasi kredit beta awal",
                    created_by_user_id: "user-1",
                    created_at: "2026-11-18T00:00:00Z",
                  },
                ],
                page: 1,
                page_size: 10,
                total: 1,
              },
            }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          ),
        );
      }
      if (url.includes("/credit-packages")) {
        return Promise.resolve(
          new Response(
            JSON.stringify({
              success: true,
              data: {
                items: [
                  {
                    id: "pkg-starter",
                    name: "Starter",
                    credits: 100,
                    price_minor_units: 99000,
                    currency: "IDR",
                    workspace_type: "personal",
                    is_active: true,
                  },
                ],
              },
            }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          ),
        );
      }
      if (url.endsWith("/workspaces/ws-personal-1/usage/summary")) {
        return Promise.resolve(
          new Response(
            JSON.stringify({
              success: true,
              data: {
                workspace_id: "ws-personal-1",
                total_events: 2,
                completed_events: 2,
                failed_events: 0,
                total_input_tokens: 900,
                total_output_tokens: 450,
                total_estimated_cost_minor_units: 30,
                total_duration_ms: 2100,
              },
            }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          ),
        );
      }
      if (url.includes("/workspaces/ws-personal-1/usage?")) {
        return Promise.resolve(
          new Response(
            JSON.stringify({
              success: true,
              data: {
                items: [
                  {
                    id: "ue-1",
                    workspace_id: "ws-personal-1",
                    user_id: "user-1",
                    document_id: "doc-1",
                    job_id: "job-1",
                    provider: "google",
                    model: "gemini-2.5-flash",
                    workflow_key: "meeting_minutes_v1",
                    input_tokens: 500,
                    output_tokens: 250,
                    estimated_cost_minor_units: 15,
                    duration_ms: 1100,
                    status: "completed",
                    created_at: "2026-11-18T01:00:00Z",
                  },
                ],
                page: 1,
                page_size: 10,
                total: 1,
              },
            }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          ),
        );
      }
      return Promise.reject(new Error(`Unexpected fetch ${url}`));
    });
    vi.stubGlobal("fetch", fetchMock);

    render(<CreditsPage />);

    await waitFor(() => {
      expect(screen.getByRole("heading", { name: "Kredit & Penggunaan" })).toBeInTheDocument();
      expect(screen.getByText("Alokasi kredit beta awal")).toBeInTheDocument();
    });
    expect(screen.getByText("Saldo Tersedia")).toBeInTheDocument();
    expect(screen.getByText("Saldo Dicadangkan")).toBeInTheDocument();
    expect(screen.getByText("Total Saldo")).toBeInTheDocument();
    expect(screen.getByText("Pembayaran belum diaktifkan")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Pembelian Nonaktif" })).toBeDisabled();
    expect(screen.getByText("meeting_minutes_v1")).toBeInTheDocument();
  });
});

