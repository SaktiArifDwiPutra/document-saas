import { expect, test, type Page } from "@playwright/test";

const USER_SANTI = {
  id: "user-sakti",
  email: "sakti@perusahaan.id",
  display_name: "Sakti Pratama",
  email_verified: true,
  status: "active",
  created_at: "2026-11-20T00:00:00Z",
};

const WS_PERSONAL = {
  id: "ws-personal-1",
  name: "Personal Sakti",
  type: "personal",
  owner_user_id: USER_SANTI.id,
  status: "active",
  my_role: "owner",
  created_at: "2026-11-20T00:00:00Z",
  updated_at: "2026-11-20T00:00:00Z",
};

const WS_ORG = {
  id: "ws-org-1",
  name: "Divisi Operasional",
  type: "organization",
  owner_user_id: USER_SANTI.id,
  status: "active",
  my_role: "owner",
  created_at: "2026-11-20T00:00:00Z",
  updated_at: "2026-11-20T00:00:00Z",
};

const TEMPLATE_BUILTIN = {
  id: "tpl-builtin-1",
  workspace_id: null,
  name: "Notulen Rapat Resmi v1",
  document_type: "meeting_minutes",
  description: "Templat resmi bawaan sistem.",
  is_builtin: true,
  status: "active",
  created_by_user_id: null,
  created_at: "2026-11-20T00:00:00Z",
  updated_at: "2026-11-20T00:00:00Z",
  latest_version: {
    id: "tpl-ver-1",
    template_id: "tpl-builtin-1",
    version_number: 1,
    storage_object_key: "builtin/notulen-v1.docx",
    content_hash: "a".repeat(64),
    placeholder_schema: {
      placeholders: [
        {
          name: "meeting_title",
          occurrences: [{ part: "word/document.xml", location: "body", table_row_key: null }],
          locations: ["body"],
          required: true,
        },
      ],
    },
    mapping: { meeting_title: "meeting_title" },
    validation_status: "valid",
    created_at: "2026-11-20T00:00:00Z",
    published_at: "2026-11-20T00:00:00Z",
    archived_at: null,
  },
  published_version: {
    id: "tpl-ver-1",
    template_id: "tpl-builtin-1",
    version_number: 1,
    storage_object_key: "builtin/notulen-v1.docx",
    content_hash: "a".repeat(64),
    placeholder_schema: {
      placeholders: [
        {
          name: "meeting_title",
          occurrences: [{ part: "word/document.xml", location: "body", table_row_key: null }],
          locations: ["body"],
          required: true,
        },
      ],
    },
    mapping: { meeting_title: "meeting_title" },
    validation_status: "valid",
    created_at: "2026-11-20T00:00:00Z",
    published_at: "2026-11-20T00:00:00Z",
    archived_at: null,
  },
  versions: [] as Array<Record<string, unknown>>,
};
TEMPLATE_BUILTIN.versions = [TEMPLATE_BUILTIN.published_version];

function okJson(data: unknown, status = 200) {
  return {
    status,
    contentType: "application/json",
    body: JSON.stringify({ success: true, data }),
  };
}

interface MockState {
  authenticated: boolean;
  user: typeof USER_SANTI;
  workspaces: Array<typeof WS_PERSONAL>;
  members: Array<{
    user_id: string;
    email: string;
    display_name: string;
    role: string;
    status: string;
    joined_at: string;
  }>;
  invitations: Array<{
    id: string;
    workspace_id: string;
    email_normalized: string;
    role: string;
    expires_at: string;
    accepted_at: string | null;
    cancelled_at: string | null;
    created_by_user_id: string;
    created_at: string;
  }>;
  templates: Array<typeof TEMPLATE_BUILTIN>;
  docs: Array<Record<string, unknown>>;
  sourcesByDoc: Record<string, Array<Record<string, unknown>>>;
}

function createInitialState(): MockState {
  return {
    authenticated: true,
    user: { ...USER_SANTI },
    workspaces: [{ ...WS_PERSONAL }, { ...WS_ORG }],
    members: [
      {
        user_id: USER_SANTI.id,
        email: USER_SANTI.email,
        display_name: USER_SANTI.display_name,
        role: "owner",
        status: "active",
        joined_at: "2026-11-20T00:00:00Z",
      },
      {
        user_id: "user-budi",
        email: "budi@perusahaan.id",
        display_name: "Budi Santoso",
        role: "editor",
        status: "active",
        joined_at: "2026-11-21T00:00:00Z",
      },
    ],
    invitations: [
      {
        id: "inv-1",
        workspace_id: WS_ORG.id,
        email_normalized: "ani@perusahaan.id",
        role: "member",
        expires_at: "2026-12-31T00:00:00Z",
        accepted_at: null,
        cancelled_at: null,
        created_by_user_id: USER_SANTI.id,
        created_at: "2026-11-22T00:00:00Z",
      },
    ],
    templates: [JSON.parse(JSON.stringify(TEMPLATE_BUILTIN))],
    docs: [],
    sourcesByDoc: {},
  };
}

async function installApiMocks(page: Page, state: MockState) {
  await page.route("**/api/v1/**", async (route) => {
    const req = route.request();
    const url = new URL(req.url());
    const path = url.pathname.replace(/^\/api\/v1/, "");
    const method = req.method();

    if (path === "/auth/login" && method === "POST") {
      state.authenticated = true;
      return route.fulfill(
        okJson({
          access_token: "e2e-access-token",
          token_type: "bearer",
          expires_in: 900,
          csrf_token: "e2e-csrf-token",
          user: state.user,
        }),
      );
    }

    if (path === "/auth/refresh" && method === "POST") {
      if (!state.authenticated) {
        return route.fulfill({
          status: 401,
          contentType: "application/json",
          body: JSON.stringify({
            success: false,
            error: { code: "UNAUTHENTICATED", message: "Sesi telah berakhir." },
          }),
        });
      }
      return route.fulfill(
        okJson({
          access_token: "e2e-access-token",
          token_type: "bearer",
          expires_in: 900,
          csrf_token: "e2e-csrf-token",
          user: state.user,
        }),
      );
    }

    if (path === "/auth/logout" && method === "POST") {
      state.authenticated = false;
      return route.fulfill(okJson({ message: "Keluar berhasil." }));
    }

    if (path === "/auth/me" && method === "GET") {
      return route.fulfill(okJson(state.user));
    }

    if (path === "/auth/forgot-password" && method === "POST") {
      return route.fulfill(
        okJson({ message: "Jika email terdaftar, tautan pemulihan telah dikirim." }),
      );
    }

    if (path === "/auth/reset-password" && method === "POST") {
      return route.fulfill(okJson({ message: "Kata sandi berhasil diperbarui." }));
    }

    if (path === "/auth/verify-email" && method === "POST") {
      state.user.email_verified = true;
      return route.fulfill(okJson(state.user));
    }

    if (path === "/workspaces" && method === "GET") {
      return route.fulfill(
        okJson({
          items: state.workspaces,
          page: 1,
          page_size: 50,
          total: state.workspaces.length,
        }),
      );
    }

    const wsUpdateMatch = path.match(/^\/workspaces\/([^/]+)$/);
    if (wsUpdateMatch && method === "PATCH") {
      const wsId = wsUpdateMatch[1];
      const payload = req.postDataJSON() as { name: string };
      const ws = state.workspaces.find((w) => w.id === wsId);
      if (ws) {
        ws.name = payload.name;
      }
      return route.fulfill(okJson(ws));
    }

    const membersMatch = path.match(/^\/workspaces\/([^/]+)\/members$/);
    if (membersMatch && method === "GET") {
      return route.fulfill(
        okJson({
          items: state.members,
          page: 1,
          page_size: 50,
          total: state.members.length,
        }),
      );
    }

    const memberPatchMatch = path.match(/^\/workspaces\/([^/]+)\/members\/([^/]+)$/);
    if (memberPatchMatch && method === "PATCH") {
      const userId = memberPatchMatch[2];
      const payload = req.postDataJSON() as { role: string };
      const member = state.members.find((m) => m.user_id === userId);
      if (member) {
        member.role = payload.role;
      }
      return route.fulfill(okJson(member));
    }

    const invitationsMatch = path.match(/^\/workspaces\/([^/]+)\/invitations$/);
    if (invitationsMatch && method === "GET") {
      return route.fulfill(
        okJson({
          items: state.invitations,
          page: 1,
          page_size: 50,
          total: state.invitations.length,
        }),
      );
    }

    const inviteCancelMatch = path.match(/^\/workspaces\/([^/]+)\/invitations\/([^/]+)$/);
    if (inviteCancelMatch && method === "DELETE") {
      const invId = inviteCancelMatch[2];
      state.invitations = state.invitations.map((inv) =>
        inv.id === invId ? { ...inv, cancelled_at: "2026-11-23T00:00:00Z" } : inv,
      );
      return route.fulfill(okJson({ message: "Undangan dibatalkan." }));
    }

    const creditsMatch = path.match(/^\/workspaces\/([^/]+)\/credits$/);
    if (creditsMatch && method === "GET") {
      return route.fulfill(
        okJson({
          id: "wallet-1",
          workspace_id: creditsMatch[1],
          available_balance: 150,
          reserved_balance: 10,
          total_balance: 160,
          updated_at: "2026-11-22T00:00:00Z",
        }),
      );
    }

    const txMatch = path.match(/^\/workspaces\/([^/]+)\/credits\/transactions$/);
    if (txMatch && method === "GET") {
      return route.fulfill(
        okJson({
          items: [
            {
              id: "tx-1",
              wallet_id: "wallet-1",
              workspace_id: txMatch[1],
              transaction_type: "grant",
              amount: 160,
              reference_type: "beta_grant",
              reference_id: txMatch[1],
              idempotency_key: "grant-1",
              description: "Kredit awal workspace",
              created_by_user_id: USER_SANTI.id,
              created_at: "2026-11-20T00:00:00Z",
            },
          ],
          page: 1,
          page_size: 10,
          total: 1,
        }),
      );
    }

    if (path === "/credit-packages" && method === "GET") {
      return route.fulfill(
        okJson({
          items: [
            {
              id: "pkg-pro",
              name: "Paket Tim",
              credits: 500,
              price_minor_units: 250000,
              currency: "IDR",
              workspace_type: "organization",
              is_active: true,
            },
          ],
        }),
      );
    }

    const usageSummaryMatch = path.match(/^\/workspaces\/([^/]+)\/usage\/summary$/);
    if (usageSummaryMatch && method === "GET") {
      return route.fulfill(
        okJson({
          workspace_id: usageSummaryMatch[1],
          total_events: 3,
          completed_events: 3,
          failed_events: 0,
          total_input_tokens: 1800,
          total_output_tokens: 950,
          total_estimated_cost_minor_units: 45,
          total_duration_ms: 3400,
        }),
      );
    }

    const usageListMatch = path.match(/^\/workspaces\/([^/]+)\/usage$/);
    if (usageListMatch && method === "GET") {
      return route.fulfill(
        okJson({
          items: [
            {
              id: "usage-1",
              workspace_id: usageListMatch[1],
              user_id: USER_SANTI.id,
              document_id: "doc-1",
              job_id: "job-1",
              provider: "google",
              model: "gemini-2.5-flash",
              workflow_key: "meeting_minutes_v1",
              input_tokens: 1800,
              output_tokens: 950,
              estimated_cost_minor_units: 45,
              duration_ms: 3400,
              status: "completed",
              created_at: "2026-11-22T01:00:00Z",
            },
          ],
          total: 1,
          page: 1,
          page_size: 10,
        }),
      );
    }

    const tplListMatch = path.match(/^\/workspaces\/([^/]+)\/templates$/);
    if (tplListMatch && method === "GET") {
      return route.fulfill(okJson({ items: state.templates }));
    }
    if (tplListMatch && method === "POST") {
      const payload = req.postDataJSON() as { name: string; description?: string | null };
      const createdTpl = {
        ...JSON.parse(JSON.stringify(TEMPLATE_BUILTIN)),
        id: `tpl-custom-${state.templates.length + 1}`,
        workspace_id: tplListMatch[1],
        name: payload.name,
        description: payload.description ?? null,
        is_builtin: false,
      };
      state.templates.push(createdTpl);
      return route.fulfill(okJson(createdTpl, 201));
    }

    const tplDetailMatch = path.match(/^\/templates\/([^/]+)$/);
    if (tplDetailMatch && method === "GET") {
      const tpl = state.templates.find((t) => t.id === tplDetailMatch[1]) ?? state.templates[0];
      return route.fulfill(okJson(tpl));
    }

    const tplPhMatch = path.match(/^\/templates\/([^/]+)\/versions\/([^/]+)\/placeholders$/);
    if (tplPhMatch && method === "GET") {
      return route.fulfill(
        okJson({
          template_id: tplPhMatch[1],
          template_version_id: tplPhMatch[2],
          version_number: 1,
          placeholder_schema: TEMPLATE_BUILTIN.published_version.placeholder_schema,
          mapping: { meeting_title: "meeting_title" },
          supported_targets: [
            { key: "meeting_title", label: "Judul Rapat", scope: "document" },
          ],
        }),
      );
    }

    const tplPreviewMatch = path.match(/^\/templates\/([^/]+)\/preview$/);
    if (tplPreviewMatch && method === "POST") {
      return route.fulfill(
        okJson({
          template_id: tplPreviewMatch[1],
          template_version_id: "tpl-ver-1",
          version_number: 1,
          resolved_placeholders: { meeting_title: "Rapat Evaluasi Kuartal IV" },
          unmapped_placeholders: [],
          missing_placeholders: [],
          action_item_rows_preview: [],
          has_action_item_repeating_row: false,
          warnings: [],
        }),
      );
    }

    const docsMatch = path.match(/^\/workspaces\/([^/]+)\/documents$/);
    if (docsMatch && method === "GET") {
      return route.fulfill(
        okJson({
          items: state.docs,
          total: state.docs.length,
          page: 1,
          page_size: 100,
        }),
      );
    }

    if (docsMatch && method === "POST") {
      const payload = req.postDataJSON() as { title: string; selected_template_version_id?: string | null };
      const docId = `doc-e2e-${state.docs.length + 1}`;
      const created = {
        id: docId,
        workspace_id: docsMatch[1],
        created_by_user_id: USER_SANTI.id,
        document_type: "meeting_minutes",
        title: payload.title,
        status: "draft",
        current_version_id: null,
        selected_template_version_id: payload.selected_template_version_id ?? null,
        approved_version_id: null,
        created_at: "2026-11-23T00:00:00Z",
        updated_at: "2026-11-23T00:00:00Z",
        current_version: null,
        sources_count: 0,
        jobs: [],
        review_readiness: null,
        latest_artifact: null,
      };
      state.docs.unshift(created);
      state.sourcesByDoc[docId] = [];
      return route.fulfill(okJson(created, 201));
    }

    const submitSourceMatch = path.match(/^\/workspaces\/([^/]+)\/documents\/([^/]+)\/sources$/);
    if (submitSourceMatch && method === "POST") {
      const docId = submitSourceMatch[2];
      const payload = req.postDataJSON() as { source_name?: string; source_type: string };
      const source = {
        id: `src-${(state.sourcesByDoc[docId]?.length ?? 0) + 1}`,
        workspace_id: submitSourceMatch[1],
        document_id: docId,
        document_version_id: null,
        source_bundle_id: "bundle-1",
        source_type: payload.source_type,
        has_stored_object: false,
        source_name: payload.source_name || "Catatan Rapat",
        content_hash: "c".repeat(64),
        validation_status: "valid",
        metadata: {},
        extracted_text_preview: "Pembahasan jadwal rilis M10 dan penunjukan PIC.",
        created_by_user_id: USER_SANTI.id,
        created_at: "2026-11-23T00:01:00Z",
      };
      state.sourcesByDoc[docId] = [...(state.sourcesByDoc[docId] ?? []), source];
      return route.fulfill(okJson(source, 201));
    }

    const docProcessMatch = path.match(/^\/documents\/([^/]+)\/process$/);
    if (docProcessMatch && method === "POST") {
      const docId = docProcessMatch[1];
      const doc = state.docs.find((d) => d.id === docId);
      if (doc) {
        const verId = "ver-e2e-1";
        doc.status = "review_required";
        doc.current_version_id = verId;
        doc.current_version = {
          id: verId,
          document_id: docId,
          version_number: 1,
          structured_content: {
            meeting_title: "Rapat Sinkronisasi M10",
            meeting_date: "2026-11-23",
            meeting_time: "09:00 WIB",
            location: "Ruang Rapat Utama",
            organizer: "Divisi Operasional",
            chairperson: "Sakti Pratama",
            attendees: ["Sakti Pratama", "Budi Santoso"],
            absentees: [],
            agenda_items: ["Evaluasi Frontend M10"],
            discussion_summary: "Menyetujui penyelesaian seluruh rute UI M10.",
            decisions: ["Lanjutkan ke pengujian menyeluruh sebelum rilis."],
            action_items: [
              {
                task: "Finalisasi E2E",
                owner: "Budi Santoso",
                due_date: "2026-11-25",
                status: "open",
              },
            ],
            unresolved_questions: [],
            field_statuses: {
              meeting_title: "grounded",
              meeting_date: "grounded",
            },
            provenance: [],
            conflicts: [],
          },
          content_hash: "d".repeat(64),
          created_by_user_id: USER_SANTI.id,
          created_at: "2026-11-23T00:02:00Z",
          approval_status: "pending",
          approved_by_user_id: null,
          approved_at: null,
        };
      }
      return route.fulfill(
        okJson(
          {
            document: doc,
            source_bundle_id: "bundle-1",
            jobs: [],
            reservation_id: "res-1",
            reserved_credits: 5,
          },
          202,
        ),
      );
    }

    const docApproveMatch = path.match(/^\/documents\/([^/]+)\/approve$/);
    if (docApproveMatch && method === "POST") {
      const docId = docApproveMatch[1];
      const doc = state.docs.find((d) => d.id === docId) as Record<string, unknown> | undefined;
      if (doc && doc.current_version) {
        const curVer = doc.current_version as Record<string, unknown>;
        curVer.approval_status = "approved";
        curVer.approved_at = "2026-11-23T00:03:00Z";
        doc.status = "approved";
        doc.approved_version_id = curVer.id;
      }
      return route.fulfill(okJson(doc));
    }

    const docGenerateMatch = path.match(/^\/documents\/([^/]+)\/generate$/);
    if (docGenerateMatch && method === "POST") {
      const docId = docGenerateMatch[1];
      const doc = state.docs.find((d) => d.id === docId) as Record<string, unknown> | undefined;
      if (doc) {
        doc.status = "completed";
        doc.latest_artifact = {
          id: "art-e2e-1",
          document_id: docId,
          document_version_id: doc.current_version_id,
          template_version_id: "tpl-ver-1",
          filename: "notulen-m10-e2e.docx",
          content_hash: "e".repeat(64),
          size_bytes: 24576,
          created_at: "2026-11-23T00:04:00Z",
        };
      }
      return route.fulfill(
        okJson(
          {
            document_id: docId,
            document_status: "completed",
            job: {
              id: "job-render-1",
              job_type: "docx_render",
              status: "completed",
              attempt_count: 1,
              max_attempts: 3,
              safe_error_message: null,
              next_retry_at: null,
            },
          },
          202,
        ),
      );
    }

    const docDownloadMatch = path.match(/^\/documents\/([^/]+)\/download$/);
    if (docDownloadMatch && method === "GET") {
      return route.fulfill(
        okJson({
          document_id: docDownloadMatch[1],
          artifact: { filename: "notulen-m10-e2e.docx" },
          download_url: "http://127.0.0.1:3000/#downloaded-docx",
          expires_at: "2026-11-23T01:00:00Z",
        }),
      );
    }

    const docDetailMatch = path.match(/^\/documents\/([^/]+)$/);
    if (docDetailMatch && method === "GET") {
      const doc = state.docs.find((d) => d.id === docDetailMatch[1]);
      return route.fulfill(okJson(doc));
    }

    const docSourcesMatch = path.match(/^\/documents\/([^/]+)\/sources$/);
    if (docSourcesMatch && method === "GET") {
      const items = state.sourcesByDoc[docSourcesMatch[1]] ?? [];
      return route.fulfill(okJson({ items, total: items.length }));
    }

    const docVersionsMatch = path.match(/^\/documents\/([^/]+)\/versions$/);
    if (docVersionsMatch && method === "GET") {
      const doc = state.docs.find((d) => d.id === docVersionsMatch[1]);
      const curVer = doc?.current_version;
      return route.fulfill(okJson({ items: curVer ? [curVer] : [], total: curVer ? 1 : 0 }));
    }

    return route.fulfill({
      status: 404,
      contentType: "application/json",
      body: JSON.stringify({
        success: false,
        error: { code: "NOT_FOUND", message: `Unhandled mock route: ${method} ${path}` },
      }),
    });
  });
}

test.describe("M10 Complete Product UI Journeys", () => {
  test("login, dashboard hydration, workspace switching & member RBAC, and logout", async ({
    page,
  }) => {
    const state = createInitialState();
    state.authenticated = false;
    await installApiMocks(page, state);

    await page.goto("/login/");
    await page.getByLabel("Email").fill("sakti@perusahaan.id");
    await page.getByLabel("Kata Sandi").fill("Rahasia123!");
    await page.getByRole("button", { name: "Masuk" }).click();

    await expect(page.getByRole("heading", { name: "Dasbor Workspace" })).toBeVisible();
    // Personal workspace must hide Anggota Workspace nav link
    await expect(page.getByRole("link", { name: "Anggota Workspace" })).toHaveCount(0);

    // Switch to Organization Workspace in sidebar
    await page.getByLabel("Workspace Aktif").selectOption(WS_ORG.id);
    await expect(page.getByRole("link", { name: "Anggota Workspace" })).toBeVisible();

    await page.getByRole("link", { name: "Anggota Workspace" }).click();
    await expect(
      page.getByRole("heading", { name: "Anggota Organisasi (Divisi Operasional)" }),
    ).toBeVisible();
    await expect(page.getByText("ani@perusahaan.id")).toBeVisible();

    await page.getByRole("button", { name: "Batalkan Undangan" }).click();
    await expect(page.getByText("Undangan berhasil dibatalkan.")).toBeVisible();

    await page.getByRole("button", { name: "Keluar", exact: true }).click();
    await expect(page.getByRole("heading", { name: "Masuk ke Akun" })).toBeVisible();
  });

  test("document end-to-end journey: create draft -> submit source -> process AI -> approve -> generate & download DOCX", async ({
    page,
  }) => {
    const state = createInitialState();
    await installApiMocks(page, state);

    await page.goto("/documents/");
    await expect(page.getByRole("heading", { name: "Dokumen Notulen" })).toBeVisible();

    await page.getByRole("button", { name: "+ Buat Dokumen Baru" }).click();
    await page.getByLabel("Judul Dokumen").fill("Notulen Rapat E2E");
    await page.getByRole("button", { name: "Buat Draf Dokumen" }).click();

    await expect(page.getByRole("heading", { name: "Notulen Rapat E2E" })).toBeVisible();
    await page
      .getByPlaceholder("Tempel catatan atau transkrip rapat di sini...")
      .fill("Pembahasan finalisasi M10 bersama Budi Santoso.");
    await page.getByRole("button", { name: "Tambah Sumber Teks" }).click();
    await expect(page.getByText("Sumber teks berhasil ditambahkan ke dokumen.")).toBeVisible();

    await page.getByRole("button", { name: "Proses Dokumen (AI)" }).click();
    await expect(page.getByLabel(/Judul Rapat/i)).toHaveValue("Rapat Sinkronisasi M10");

    await page.getByRole("button", { name: "Setujui Dokumen" }).click();
    await page.getByRole("button", { name: "Konfirmasi & Setujui Dokumen" }).click();
    await expect(page.getByText("Dokumen Versi #1 telah disetujui.")).toBeVisible();

    await page.getByRole("button", { name: "Generate DOCX" }).click();
    await expect(page.getByText(/notulen-m10-e2e\.docx/i)).toBeVisible();
    const downloadBtn = page.getByRole("button", { name: "Unduh DOCX" });
    await expect(downloadBtn).toBeEnabled();
    await downloadBtn.click();
    await expect(
      page.getByRole("link", { name: "Klik di sini jika unduhan otomatis tidak dimulai" }),
    ).toBeVisible();
  });

  test("templates library, credits with disabled payments, settings, auth recovery, and mobile nav drawer", async ({
    page,
  }) => {
    const state = createInitialState();
    await installApiMocks(page, state);

    // Templates page preview flow
    await page.goto("/templates/");
    await expect(page.getByRole("heading", { name: "Templat Notulen" })).toBeVisible();
    await page.getByRole("button", { name: "Muat Pratinjau Sampel (0 Kredit)" }).click();
    await expect(page.getByText("Rapat Evaluasi Kuartal IV")).toBeVisible();

    // Credits page & disabled billing
    await page.goto("/credits/");
    await expect(page.getByRole("heading", { name: "Kredit & Penggunaan" })).toBeVisible();
    await expect(page.getByText("Pembayaran belum diaktifkan")).toBeVisible();
    await expect(page.getByRole("button", { name: "Pembelian Nonaktif" })).toBeDisabled();
    await expect(page.getByText("meeting_minutes_v1")).toBeVisible();

    // Settings & Mobile Viewport navigation drawer
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto("/settings/");
    await expect(page.getByRole("heading", { name: "Pengaturan Akun" })).toBeVisible();
    await page.getByRole("button", { name: "Kirim Tautan Reset Kata Sandi" }).click();
    await expect(
      page.getByText("Jika email terdaftar, tautan pemulihan telah dikirim."),
    ).toBeVisible();

    await page.getByRole("button", { name: "Buka menu navigasi" }).click();
    await expect(page.getByRole("dialog", { name: "Menu navigasi" })).toBeVisible();
    await page.getByRole("dialog", { name: "Menu navigasi" }).getByRole("link", { name: "Dasbor" }).click();
    await expect(page.getByRole("heading", { name: "Dasbor Workspace" })).toBeVisible();

    // Auth recovery routes with query tokens
    await page.goto("/verify-email/?token=verify-tok-e2e");
    await expect(
      page.getByText("Email sakti@perusahaan.id berhasil diverifikasi."),
    ).toBeVisible();

    await page.goto("/reset-password/?token=reset-tok-e2e");
    await page.getByLabel("Kata Sandi Baru", { exact: true }).fill("PasswordBaru123");
    await page.getByLabel("Konfirmasi Kata Sandi Baru").fill("PasswordBaru123");
    await page.getByRole("button", { name: "Simpan Kata Sandi Baru" }).click();
    await expect(page.getByText("Kata sandi berhasil diperbarui.")).toBeVisible();
  });
});
