import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import DocumentsPage from "@/app/documents/page";
import {
  approveDocument,
  createDocumentSourceUploadIntent,
  createWorkspaceDocument,
  deleteDocument,
  evaluateClientReviewReadiness,
  getDocument,
  getJobStatus,
  getWorkspaceUsage,
  getWorkspaceUsageSummary,
  listDocumentSources,
  listDocumentVersions,
  listWorkspaceDocuments,
  MeetingMinutesDraftContent,
  normalizeDraftForEditor,
  processDocument,
  submitDocumentSource,
  updateDocument,
} from "@/lib/documents";

function jsonOk(data: unknown, status = 200): Response {
  return new Response(JSON.stringify({ success: true, data }), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

describe("Frontend M5 documents, sources, and jobs client", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it("creates, lists, updates, and soft-deletes workspace documents", async () => {
    const docSummary = {
      id: "doc-1",
      workspace_id: "ws-1",
      created_by_user_id: "user-1",
      document_type: "meeting_minutes",
      title: "Notulen Rapat Mingguan",
      status: "draft",
      current_version_id: null,
      selected_template_version_id: null,
      approved_version_id: null,
      created_at: "2026-11-18T00:00:00Z",
      updated_at: "2026-11-18T00:00:00Z",
    };
    const docDetail = {
      ...docSummary,
      current_version: null,
      sources_count: 0,
      jobs: [],
    };
    const updatedDetail = {
      ...docDetail,
      title: "Notulen Rapat Q4",
      current_version_id: "ver-1",
      current_version: {
        id: "ver-1",
        document_id: "doc-1",
        version_number: 1,
        structured_content: { ringkasan: "Draf awal" },
        content_hash: "abc123",
        created_by_user_id: "user-1",
        created_at: "2026-11-18T00:01:00Z",
        approval_status: "pending",
        approved_by_user_id: null,
        approved_at: null,
      },
    };

    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(jsonOk(docDetail, 201))
      .mockResolvedValueOnce(
        jsonOk({ items: [docSummary], total: 1, page: 1, page_size: 20 }),
      )
      .mockResolvedValueOnce(jsonOk(updatedDetail))
      .mockResolvedValueOnce(jsonOk(updatedDetail))
      .mockResolvedValueOnce(
        jsonOk({ id: "doc-1", status: "archived", deleted_at: "2026-11-18T00:02:00Z" }),
      );
    vi.stubGlobal("fetch", fetchMock);

    const created = await createWorkspaceDocument("tok-1", "ws-1", {
      title: "Notulen Rapat Mingguan",
    });
    expect(created.status).toBe("draft");

    const listed = await listWorkspaceDocuments("tok-1", "ws-1", 1, 20);
    expect(listed.items).toHaveLength(1);
    expect(listed.items[0].title).toBe("Notulen Rapat Mingguan");

    const loaded = await getDocument("tok-1", "doc-1");
    expect(loaded.title).toBe("Notulen Rapat Q4");

    const patched = await updateDocument("tok-1", "doc-1", {
      title: "Notulen Rapat Q4",
      structured_content: { ringkasan: "Draf awal" },
    });
    expect(patched.current_version?.version_number).toBe(1);

    const archived = await deleteDocument("tok-1", "doc-1");
    expect(archived.status).toBe("archived");
  });

  it("handles upload intents, form/text/upload sources, processing, versions, and jobs", async () => {
    const intent = {
      object_key: "workspaces/ws-1/documents/doc-1/sources/rand/notes.docx",
      upload_url: "http://localhost:3000/storage/presigned-upload?key=...",
      method: "PUT",
      required_headers: {
        "Content-Type":
          "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
      },
      expires_at: "2026-11-18T00:05:00Z",
      max_file_size_bytes: 10485760,
    };
    const formSource = {
      id: "src-1",
      workspace_id: "ws-1",
      document_id: "doc-1",
      document_version_id: null,
      source_bundle_id: null,
      source_type: "form",
      has_stored_object: false,
      source_name: "Rapat Evaluasi",
      content_hash: "h1",
      validation_status: "valid",
      metadata: { form_data: { meeting_title: "Rapat Evaluasi" } },
      extracted_text_preview: "Judul Rapat: Rapat Evaluasi",
      created_by_user_id: "user-1",
      created_at: "2026-11-18T00:00:00Z",
    };
    const uploadSource = {
      ...formSource,
      id: "src-2",
      source_type: "upload",
      has_stored_object: true,
      source_name: "notes.docx",
      content_hash: "h2",
    };
    const job = {
      id: "job-1",
      workspace_id: "ws-1",
      document_id: "doc-1",
      job_type: "ai_generation",
      status: "queued",
      source_bundle_id: "bundle-1",
      workflow_key: "meeting_minutes_v1",
      workflow_version: "v1",
      workflow_provider: "n8n",
      attempt_count: 0,
      started_at: null,
      completed_at: null,
      error_code: null,
      safe_error_message: null,
      created_at: "2026-11-18T00:01:00Z",
      updated_at: "2026-11-18T00:01:00Z",
    };
    const processRes = {
      document: {
        id: "doc-1",
        workspace_id: "ws-1",
        created_by_user_id: "user-1",
        document_type: "meeting_minutes",
        title: "Notulen Rapat Mingguan",
        status: "processing",
        current_version_id: null,
        selected_template_version_id: null,
        approved_version_id: null,
        created_at: "2026-11-18T00:00:00Z",
        updated_at: "2026-11-18T00:01:00Z",
      },
      source_bundle_id: "bundle-1",
      jobs: [job],
      reservation_id: null,
      reserved_credits: 0,
    };

    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(jsonOk(intent, 201))
      .mockResolvedValueOnce(jsonOk(formSource, 201))
      .mockResolvedValueOnce(jsonOk(uploadSource, 201))
      .mockResolvedValueOnce(jsonOk({ items: [formSource, uploadSource], total: 2 }))
      .mockResolvedValueOnce(jsonOk(processRes, 202))
      .mockResolvedValueOnce(jsonOk(job))
      .mockResolvedValueOnce(jsonOk({ items: [], total: 0 }));
    vi.stubGlobal("fetch", fetchMock);

    const createdIntent = await createDocumentSourceUploadIntent("tok-1", "ws-1", "doc-1", {
      filename: "notes.docx",
      content_type:
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
      size_bytes: 2048,
    });
    expect(createdIntent.object_key).toContain("workspaces/ws-1/documents/doc-1/sources/");

    const addedForm = await submitDocumentSource("tok-1", "ws-1", "doc-1", {
      source_type: "form",
      form_data: { meeting_title: "Rapat Evaluasi", attendees: ["Sakti", "Budi"] },
    });
    expect(addedForm.source_type).toBe("form");

    const confirmedUpload = await submitDocumentSource("tok-1", "ws-1", "doc-1", {
      source_type: "upload",
      object_key: createdIntent.object_key,
      filename: "notes.docx",
      content_type:
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    });
    expect(confirmedUpload.has_stored_object).toBe(true);

    const sources = await listDocumentSources("tok-1", "doc-1");
    expect(sources.total).toBe(2);

    const started = await processDocument("tok-1", "doc-1", { idempotency_key: "run-1" });
    expect(started.document.status).toBe("processing");
    expect(started.jobs[0].status).toBe("queued");

    const polled = await getJobStatus("tok-1", "job-1");
    expect(polled.job_type).toBe("ai_generation");

    const versions = await listDocumentVersions("tok-1", "doc-1");
    expect(versions.total).toBe(0);
  });

  it("fetches workspace AI usage history and summary alongside meeting_minutes draft types", async () => {
    const sampleDraft: MeetingMinutesDraftContent = {
      meeting_title: "Rapat M6",
      meeting_date: "2026-11-18",
      meeting_time: null,
      location: "Ruang Rapat 1",
      organizer: null,
      chairperson: null,
      attendees: ["Sakti"],
      absentees: [],
      agenda_items: ["Evaluasi M6"],
      discussion_summary: null,
      opinions: [{ statement: "Perlu uji tambahan", speaker: "Budi", source_id: "src-1", excerpt: "Opini: ..." }],
      proposals: [{ proposal: "Tambah tes", proposer: "Budi", status: "proposed", source_id: "src-1", excerpt: "Usulan: ..." }],
      decisions: [{ decision: "Lanjut rilis", source_id: "src-1", excerpt: "Keputusan: ..." }],
      action_items: [{ task: "Kirim laporan", assignee: "Sakti", due_date: "2026-11-20", source_id: "src-1", excerpt: "Tindak lanjut: ..." }],
      field_statuses: { meeting_title: "grounded", meeting_time: "missing" },
      conflicts: [],
      provenance: [],
      warnings: [],
    };
    expect(sampleDraft.decisions).toHaveLength(1);

    const usageList = {
      items: [
        {
          id: "u-1",
          workspace_id: "ws-1",
          user_id: "user-1",
          document_id: "doc-1",
          job_id: "job-1",
          provider: "gemini",
          model: "gemini-2.5-flash",
          workflow_key: "meeting_minutes_v1",
          input_tokens: 120,
          output_tokens: 80,
          estimated_cost_minor_units: 0,
          duration_ms: 420,
          status: "completed" as const,
          created_at: "2026-11-18T00:00:00Z",
        },
      ],
      total: 1,
      page: 1,
      page_size: 20,
    };
    const usageSummary = {
      workspace_id: "ws-1",
      total_events: 1,
      completed_events: 1,
      failed_events: 0,
      total_input_tokens: 120,
      total_output_tokens: 80,
      total_estimated_cost_minor_units: 0,
      total_duration_ms: 420,
    };

    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(jsonOk(usageList))
      .mockResolvedValueOnce(jsonOk(usageSummary));
    vi.stubGlobal("fetch", fetchMock);

    const listRes = await getWorkspaceUsage("tok-1", "ws-1", 1, 20);
    expect(listRes.items[0].workflow_key).toBe("meeting_minutes_v1");

    const sumRes = await getWorkspaceUsageSummary("tok-1", "ws-1");
    expect(sumRes.completed_events).toBe(1);
    expect(sumRes.total_input_tokens).toBe(120);
  });

  it("evaluates client review readiness, normalizes M6 drafts, and calls approveDocument", async () => {
    const rawM6 = {
      meeting_title: "Rapat M7",
      meeting_date: "2026-11-18",
      attendees: ["Sakti"],
      agenda_items: ["Review"],
      discussion_summary: "Diskusi selesai.",
      decisions: [{ decision: "Lanjut", source_id: "src-1", excerpt: "Keputusan: Lanjut" }],
      field_statuses: { meeting_title: "grounded", meeting_date: "conflicting" },
      conflicts: [
        {
          field_path: "meeting_date",
          values: ["2026-11-18", "2026-11-20"],
          source_ids: ["src-1", "src-2"],
          description: "Tanggal berbeda",
        },
      ],
      provenance: [],
      warnings: [],
    };
    const normalized = normalizeDraftForEditor(rawM6);
    expect(normalized.decisions[0].origin).toBe("grounded");

    const blocked = evaluateClientReviewReadiness(normalized, []);
    expect(blocked.is_ready_for_approval).toBe(false);
    expect(blocked.unresolved_conflict_fields).toEqual(["meeting_date"]);

    const resolved = evaluateClientReviewReadiness(
      { ...normalized, decisions: [] },
      ["meeting_date"],
    );
    expect(resolved.is_ready_for_approval).toBe(true);
    expect(resolved.optional_warnings).toContain(
      "Tidak ada keputusan formal tercatat pada rapat ini (opsional).",
    );

    const approvedDoc = {
      id: "doc-1",
      workspace_id: "ws-1",
      created_by_user_id: "user-1",
      document_type: "meeting_minutes",
      title: "Notulen",
      status: "approved",
      current_version_id: "ver-2",
      selected_template_version_id: null,
      approved_version_id: "ver-2",
      created_at: "2026-11-18T00:00:00Z",
      updated_at: "2026-11-18T00:02:00Z",
      current_version: null,
      sources_count: 1,
      jobs: [],
      review_readiness: resolved,
    };
    const fetchMock = vi.fn().mockResolvedValueOnce(jsonOk(approvedDoc));
    vi.stubGlobal("fetch", fetchMock);

    const res = await approveDocument("tok-1", "doc-1", {
      version_id: "ver-2",
      content_hash: "a".repeat(64),
    });
    expect(res.status).toBe("approved");
    expect(fetchMock).toHaveBeenCalledWith(
      "http://localhost:8000/api/v1/documents/doc-1/approve",
      expect.objectContaining({
        method: "POST",
        body: JSON.stringify({ version_id: "ver-2", content_hash: "a".repeat(64) }),
      }),
    );
  });

  it("supports M7 review UX: conflict resolution, dirty tracking, historical load, and approval", async () => {
    const hashV1 = "1".repeat(64);
    const hashV2 = "2".repeat(64);
    const hashV3 = "3".repeat(64);

    const v1Content: MeetingMinutesDraftContent = {
      meeting_title: "Rapat M7",
      meeting_date: "2026-11-18",
      meeting_time: null,
      location: "Ruang Lama",
      organizer: null,
      chairperson: null,
      attendees: ["Sakti"],
      absentees: [],
      agenda_items: ["Review"],
      discussion_summary: "Ringkasan awal",
      opinions: [],
      proposals: [],
      decisions: [
        { decision: "Gunakan skema M7", origin: "grounded", source_id: "src-1", excerpt: "Keputusan: Gunakan skema M7" },
      ],
      action_items: [],
      field_statuses: {
        meeting_title: "grounded",
        meeting_date: "conflicting",
        location: "grounded",
        attendees: "grounded",
        agenda_items: "grounded",
        decisions: "grounded",
      },
      conflicts: [
        {
          field_path: "meeting_date",
          values: ["2026-11-18", "2026-11-20"],
          source_ids: ["src-1", "src-2"],
          description: "Tanggal rapat berbeda antar sumber.",
        },
      ],
      provenance: [
        {
          field_path: "meeting_date",
          source_id: "src-1",
          source_name: "Formulir",
          source_type: "form",
          excerpt: "Tanggal: 2026-11-18",
        },
        {
          field_path: "meeting_date",
          source_id: "src-2",
          source_name: "Catatan",
          source_type: "text",
          excerpt: "Tanggal: 2026-11-20",
        },
      ],
      warnings: ["Konflik terdeteksi pada bidang 'meeting_date'."],
    };

    const v2Content: MeetingMinutesDraftContent = {
      ...v1Content,
      location: "Aula Utama",
      field_statuses: { ...v1Content.field_statuses, location: "user_provided" },
    };

    const v3Content: MeetingMinutesDraftContent = {
      ...v2Content,
      meeting_date: "2026-11-20",
      field_statuses: { ...v2Content.field_statuses, meeting_date: "user_provided" },
      conflicts: [],
      warnings: [],
    };

    const v1 = {
      id: "ver-1",
      document_id: "doc-1",
      version_number: 1,
      structured_content: v1Content as unknown as Record<string, unknown>,
      content_hash: hashV1,
      created_by_user_id: null,
      created_at: "2026-11-18T00:01:00Z",
      approval_status: "superseded",
      approved_by_user_id: null,
      approved_at: null,
    };
    const v2 = {
      ...v1,
      id: "ver-2",
      version_number: 2,
      structured_content: v2Content as unknown as Record<string, unknown>,
      content_hash: hashV2,
      created_by_user_id: "user-1",
      approval_status: "pending",
    };
    const v3 = {
      ...v2,
      id: "ver-3",
      version_number: 3,
      structured_content: v3Content as unknown as Record<string, unknown>,
      content_hash: hashV3,
    };
    const v3Approved = {
      ...v3,
      approval_status: "approved",
      approved_by_user_id: "user-1",
      approved_at: "2026-11-18T00:05:00Z",
    };

    const docBase = {
      id: "doc-1",
      workspace_id: "ws-1",
      created_by_user_id: "user-1",
      document_type: "meeting_minutes",
      title: "Notulen M7",
      status: "review_required",
      current_version_id: "ver-2",
      selected_template_version_id: null,
      approved_version_id: null,
      created_at: "2026-11-18T00:00:00Z",
      updated_at: "2026-11-18T00:02:00Z",
    };
    const docV2 = {
      ...docBase,
      current_version: v2,
      sources_count: 2,
      jobs: [],
      review_readiness: evaluateClientReviewReadiness(v2Content, []),
    };
    const docV3 = {
      ...docBase,
      current_version_id: "ver-3",
      current_version: v3,
      sources_count: 2,
      jobs: [],
      review_readiness: evaluateClientReviewReadiness(v3Content, []),
    };
    const docV3Approved = {
      ...docV3,
      status: "approved",
      approved_version_id: "ver-3",
      current_version: v3Approved,
    };
    const sourcesList = {
      items: [
        {
          id: "src-1",
          workspace_id: "ws-1",
          document_id: "doc-1",
          document_version_id: null,
          source_bundle_id: null,
          source_type: "form",
          has_stored_object: false,
          source_name: "Formulir",
          content_hash: "h1",
          validation_status: "valid",
          metadata: {},
          extracted_text_preview: "Judul Rapat: Rapat M7\nTanggal: 2026-11-18",
          created_by_user_id: "user-1",
          created_at: "2026-11-18T00:00:00Z",
        },
      ],
      total: 1,
    };

    const fetchMock = vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = init?.method ?? "GET";
      if (url.endsWith("/auth/refresh")) {
        return Promise.resolve(
          jsonOk({
            access_token: "tok-1",
            token_type: "bearer",
            expires_in: 900,
            csrf_token: "csrf-1",
            user: {
              id: "user-1",
              email: "u1@example.com",
              display_name: "Sakti",
              email_verified: true,
              status: "active",
              created_at: "2026-11-18T00:00:00Z",
            },
          }),
        );
      }
      if (url.includes("/workspaces?") && method === "GET") {
        return Promise.resolve(
          jsonOk({
            items: [
              {
                id: "ws-1",
                name: "Org OSIS",
                type: "organization",
                owner_user_id: "user-1",
                status: "active",
                my_role: "member",
                created_at: "2026-11-18T00:00:00Z",
                updated_at: "2026-11-18T00:00:00Z",
              },
            ],
            page: 1,
            page_size: 20,
            total: 1,
          }),
        );
      }
      if (url.includes("/workspaces/ws-1/documents?")) {
        return Promise.resolve(jsonOk({ items: [docBase], total: 1, page: 1, page_size: 50 }));
      }
      if (url.endsWith("/documents/doc-1") && method === "GET") {
        return Promise.resolve(jsonOk(docV2));
      }
      if (url.endsWith("/documents/doc-1/sources")) {
        return Promise.resolve(jsonOk(sourcesList));
      }
      if (url.endsWith("/documents/doc-1/versions")) {
        return Promise.resolve(jsonOk({ items: [v2, v1], total: 2 }));
      }
      if (url.endsWith("/documents/doc-1") && method === "PATCH") {
        return Promise.resolve(jsonOk(docV3));
      }
      if (url.endsWith("/documents/doc-1/approve") && method === "POST") {
        return Promise.resolve(jsonOk(docV3Approved));
      }
      return Promise.reject(new Error(`Unexpected fetch ${method} ${url}`));
    });
    vi.stubGlobal("fetch", fetchMock);

    render(<DocumentsPage />);

    await waitFor(() => {
      expect(screen.getByText(/Perhatian Peninjau:/i)).toBeInTheDocument();
    });
    expect(screen.getByTestId("conflict-card-meeting_date")).toBeInTheDocument();
    expect(screen.getByText(/Judul Rapat: Rapat M7/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Setujui Dokumen" })).toBeDisabled();

    // Select conflict candidate -> marks dirty & resolved locally
    fireEvent.click(screen.getByRole("button", { name: 'Gunakan Kandidat Ini ("2026-11-20")' }));
    expect(screen.getByTestId("unsaved-indicator")).toBeInTheDocument();

    // Save new version -> PATCH called with expected_version_id, expected_content_hash, resolved_conflict_fields
    fireEvent.click(screen.getByRole("button", { name: "Simpan Versi Baru" }));
    await waitFor(() => {
      expect(screen.getByText("Versi #3")).toBeInTheDocument();
    });

    const patchCall = fetchMock.mock.calls.find(
      ([url, init]) => String(url).endsWith("/documents/doc-1") && init?.method === "PATCH",
    );
    expect(patchCall).toBeDefined();
    const patchBody = JSON.parse(String(patchCall?.[1]?.body));
    expect(patchBody.expected_version_id).toBe("ver-2");
    expect(patchBody.expected_content_hash).toBe(hashV2);
    expect(patchBody.resolved_conflict_fields).toEqual(["meeting_date"]);

    // Load historical v1 into editor -> marks dirty without mutating v3, then reset
    fireEvent.click(screen.getByRole("tab", { name: /Riwayat Versi/i }));
    const v1Card = screen.getByTestId("version-item-v1");
    const loadBtn = v1Card.querySelector("button:nth-of-type(2)") as HTMLButtonElement;
    fireEvent.click(loadBtn);
    expect(screen.getByTestId("unsaved-indicator")).toBeInTheDocument();
    expect(screen.getByText(/Memuat pratinjau dari Versi #1/i)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Reset Perubahan" }));
    expect(screen.queryByTestId("unsaved-indicator")).not.toBeInTheDocument();

    // Approve v3 -> confirmation -> POST /approve
    fireEvent.click(screen.getByRole("button", { name: "Setujui Dokumen" }));
    expect(screen.getByTestId("approve-confirmation-panel")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Konfirmasi & Setujui Dokumen" }));

    await waitFor(() => {
      expect(screen.getByTestId("document-status-badge")).toHaveTextContent("Telah Disetujui");
    });
  });

  it("enforces read-only inspector mode on /documents when an editor views another member's document", async () => {
    const docOther = {
      id: "doc-other",
      workspace_id: "ws-org",
      created_by_user_id: "user-owner",
      document_type: "meeting_minutes",
      title: "Notulen Milik Anggota Lain",
      status: "review_required",
      current_version_id: "ver-1",
      selected_template_version_id: null,
      approved_version_id: null,
      created_at: "2026-11-18T00:00:00Z",
      updated_at: "2026-11-18T00:00:00Z",
      current_version: {
        id: "ver-1",
        document_id: "doc-other",
        version_number: 1,
        structured_content: {
          meeting_title: "Rapat Pengurus",
          meeting_date: "2026-11-18",
          attendees: ["Rudi"],
          agenda_items: ["Evaluasi"],
          discussion_summary: "Ringkasan",
          decisions: [],
          action_items: [],
          opinions: [],
          proposals: [],
          field_statuses: { meeting_title: "grounded" },
          conflicts: [],
          provenance: [],
          warnings: [],
        },
        content_hash: "a".repeat(64),
        created_by_user_id: null,
        created_at: "2026-11-18T00:00:00Z",
        approval_status: "pending",
        approved_by_user_id: null,
        approved_at: null,
      },
      sources_count: 0,
      jobs: [],
    };

    const fetchMock = vi.fn((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith("/auth/refresh")) {
        return Promise.resolve(
          jsonOk({
            access_token: "tok-ed",
            token_type: "bearer",
            expires_in: 900,
            csrf_token: "csrf-ed",
            user: {
              id: "user-editor",
              email: "ed@example.com",
              display_name: "Editor",
              email_verified: true,
              status: "active",
              created_at: "2026-11-18T00:00:00Z",
            },
          }),
        );
      }
      if (url.includes("/workspaces?")) {
        return Promise.resolve(
          jsonOk({
            items: [
              {
                id: "ws-org",
                name: "Org Sekolah",
                type: "organization",
                owner_user_id: "user-owner",
                status: "active",
                my_role: "editor",
                created_at: "2026-11-18T00:00:00Z",
                updated_at: "2026-11-18T00:00:00Z",
              },
            ],
            page: 1,
            page_size: 20,
            total: 1,
          }),
        );
      }
      if (url.includes("/workspaces/ws-org/documents?")) {
        return Promise.resolve(jsonOk({ items: [docOther], total: 1, page: 1, page_size: 50 }));
      }
      if (url.endsWith("/documents/doc-other")) {
        return Promise.resolve(jsonOk(docOther));
      }
      if (url.endsWith("/documents/doc-other/sources")) {
        return Promise.resolve(jsonOk({ items: [], total: 0 }));
      }
      if (url.endsWith("/documents/doc-other/versions")) {
        return Promise.resolve(jsonOk({ items: [docOther.current_version], total: 1 }));
      }
      return Promise.reject(new Error(`Unexpected fetch ${url}`));
    });
    vi.stubGlobal("fetch", fetchMock);

    render(<DocumentsPage />);

    await waitFor(() => {
      expect(screen.getByTestId("readonly-banner")).toBeInTheDocument();
    });
    expect(screen.queryByRole("button", { name: "Simpan Versi Baru" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Setujui Dokumen" })).not.toBeInTheDocument();
    expect(screen.getByLabelText(/Judul Rapat/i)).toBeDisabled();
  });

  it("supports M8 template selection, Generate DOCX, artifact-gated Download, and switch invalidation", async () => {
    const builtinVerId = "11111111-1111-4111-8111-111111110101";
    const customVerId = "ver-org-custom-2";
    const docState = {
      id: "doc-m8-ui",
      workspace_id: "ws-m8",
      created_by_user_id: "u-m8",
      document_type: "meeting_minutes",
      title: "Notulen M8 UI",
      status: "approved",
      current_version_id: "ver-doc-1",
      selected_template_version_id: builtinVerId,
      approved_version_id: "ver-doc-1",
      created_at: "2026-11-19T00:00:00Z",
      updated_at: "2026-11-19T00:00:00Z",
      current_version: {
        id: "ver-doc-1",
        document_id: "doc-m8-ui",
        version_number: 1,
        structured_content: {
          meeting_title: "Rapat M8 UI",
          meeting_date: "2026-11-19",
          attendees: ["Sakti"],
          agenda_items: ["Review M8"],
          decisions: [{ decision: "Lanjut rilis" }],
          action_items: [],
          opinions: [],
          proposals: [],
          conflicts: [],
          field_statuses: { meeting_title: "grounded", meeting_date: "grounded" },
          provenance: [],
        },
        content_hash: "h".repeat(64),
        created_by_user_id: "u-m8",
        created_at: "2026-11-19T00:00:00Z",
        approval_status: "approved",
        approved_by_user_id: "u-m8",
        approved_at: "2026-11-19T00:01:00Z",
      },
      sources_count: 1,
      jobs: [] as Array<Record<string, unknown>>,
      review_readiness: {
        is_ready_for_approval: true,
        missing_required_fields: [],
        unresolved_conflict_fields: [],
        blocking_issues: [],
        optional_warnings: [],
      },
      latest_artifact: null as Record<string, unknown> | null,
    };

    const artifact = {
      id: "art-1",
      document_id: "doc-m8-ui",
      document_version_id: "ver-doc-1",
      template_version_id: builtinVerId,
      job_id: "job-rnd-1",
      filename: "notulen-m8-ui-v1.docx",
      content_type: "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
      size_bytes: 24576,
      content_hash: "f".repeat(64),
      created_at: "2026-11-19T00:02:00Z",
    };

    const fetchMock = vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/auth/refresh")) {
        return Promise.resolve(
          jsonOk({
            access_token: "tok-m8",
            token_type: "bearer",
            expires_in: 900,
            csrf_token: "csrf-m8",
            user: {
              id: "u-m8",
              email: "m8@example.com",
              display_name: "M8 User",
              email_verified: true,
              status: "active",
              created_at: "2026-11-19T00:00:00Z",
            },
          }),
        );
      }
      if (url.includes("/workspaces?")) {
        return Promise.resolve(
          jsonOk({
            items: [
              {
                id: "ws-m8",
                name: "Org M8 UI",
                type: "organization",
                owner_user_id: "u-m8",
                status: "active",
                my_role: "owner",
                created_at: "2026-11-19T00:00:00Z",
                updated_at: "2026-11-19T00:00:00Z",
              },
            ],
            page: 1,
            page_size: 20,
            total: 1,
          }),
        );
      }
      if (url.endsWith("/workspaces/ws-m8/templates")) {
        return Promise.resolve(
          jsonOk({
            items: [
              {
                id: "11111111-1111-4111-8111-111111110001",
                workspace_id: null,
                name: "Notulen Rapat Resmi v1",
                document_type: "meeting_minutes",
                description: null,
                is_builtin: true,
                status: "active",
                created_by_user_id: null,
                created_at: "2026-11-19T00:00:00Z",
                updated_at: "2026-11-19T00:00:00Z",
                latest_version: null,
                published_version: {
                  id: builtinVerId,
                  template_id: "11111111-1111-4111-8111-111111110001",
                  version_number: 1,
                  storage_object_key: "builtin/v1.docx",
                  content_hash: "a".repeat(64),
                  placeholder_schema: { placeholders: [] },
                  mapping: {},
                  validation_status: "valid",
                  created_at: "2026-11-19T00:00:00Z",
                  published_at: "2026-11-19T00:00:00Z",
                  archived_at: null,
                },
              },
              {
                id: "tpl-org-custom",
                workspace_id: "ws-m8",
                name: "Templat Direksi M8",
                document_type: "meeting_minutes",
                description: null,
                is_builtin: false,
                status: "active",
                created_by_user_id: "u-m8",
                created_at: "2026-11-19T00:00:00Z",
                updated_at: "2026-11-19T00:00:00Z",
                latest_version: null,
                published_version: {
                  id: customVerId,
                  template_id: "tpl-org-custom",
                  version_number: 2,
                  storage_object_key: "workspaces/ws-m8/templates/custom.docx",
                  content_hash: "b".repeat(64),
                  placeholder_schema: { placeholders: [] },
                  mapping: {},
                  validation_status: "valid",
                  created_at: "2026-11-19T00:00:00Z",
                  published_at: "2026-11-19T00:00:00Z",
                  archived_at: null,
                },
              },
            ],
          }),
        );
      }
      if (url.includes("/workspaces/ws-m8/documents?")) {
        return Promise.resolve(jsonOk({ items: [docState], total: 1, page: 1, page_size: 50 }));
      }
      if (url.endsWith("/documents/doc-m8-ui") && (!init?.method || init.method === "GET")) {
        return Promise.resolve(jsonOk(docState));
      }
      if (url.endsWith("/documents/doc-m8-ui") && init?.method === "PATCH") {
        const body = JSON.parse(String(init.body)) as { selected_template_version_id?: string };
        if (body.selected_template_version_id) {
          docState.selected_template_version_id = body.selected_template_version_id;
          docState.status = "approved";
          docState.latest_artifact = null;
        }
        return Promise.resolve(jsonOk(docState));
      }
      if (url.endsWith("/documents/doc-m8-ui/generate") && init?.method === "POST") {
        docState.status = "completed";
        docState.latest_artifact = artifact;
        docState.jobs = [
          {
            id: "job-rnd-1",
            workspace_id: "ws-m8",
            document_id: "doc-m8-ui",
            job_type: "docx_render",
            status: "completed",
            source_bundle_id: null,
            workflow_key: "docx_render_v1",
            workflow_version: "v1",
            workflow_provider: "python_worker",
            attempt_count: 1,
            started_at: "2026-11-19T00:02:00Z",
            completed_at: "2026-11-19T00:02:05Z",
            error_code: null,
            safe_error_message: null,
            created_at: "2026-11-19T00:02:00Z",
            updated_at: "2026-11-19T00:02:05Z",
          },
        ];
        return Promise.resolve(
          jsonOk(
            {
              document_id: "doc-m8-ui",
              document_status: "completed",
              job: docState.jobs[0],
              latest_artifact: artifact,
            },
            202,
          ),
        );
      }
      if (url.endsWith("/documents/doc-m8-ui/download") && init?.method === "GET") {
        return Promise.resolve(
          jsonOk({
            document_id: "doc-m8-ui",
            artifact,
            download_url: "http://localhost:8000/api/v1/storage/presigned-download?sig=signed",
            expires_at: "2026-11-19T00:07:00Z",
          }),
        );
      }
      if (url.endsWith("/documents/doc-m8-ui/sources")) {
        return Promise.resolve(jsonOk({ items: [], total: 0 }));
      }
      if (url.endsWith("/documents/doc-m8-ui/versions")) {
        return Promise.resolve(jsonOk({ items: [docState.current_version], total: 1 }));
      }
      return Promise.reject(new Error(`Unexpected fetch ${url}`));
    });
    vi.stubGlobal("fetch", fetchMock);

    render(<DocumentsPage />);

    await waitFor(() => {
      expect(screen.getByTestId("docx-export-panel")).toBeInTheDocument();
    });

    // Before generating DOCX, Download must be strictly disabled
    const generateBtn = screen.getByRole("button", { name: "Generate DOCX" });
    const downloadBtn = screen.getByRole("button", { name: "Unduh DOCX" });
    expect(generateBtn).toBeEnabled();
    expect(downloadBtn).toBeDisabled();

    // Generate DOCX -> enables Download DOCX
    fireEvent.click(generateBtn);
    await waitFor(() => {
      expect(screen.getByText(/notulen-m8-ui-v1.docx/i)).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Unduh DOCX" })).toBeEnabled();
    });

    // Download DOCX calls GET /download and surfaces signed URL link
    fireEvent.click(screen.getByRole("button", { name: "Unduh DOCX" }));
    await waitFor(() => {
      expect(
        screen.getByRole("link", { name: /Klik di sini jika unduhan otomatis tidak dimulai/i }),
      ).toHaveAttribute(
        "href",
        "http://localhost:8000/api/v1/storage/presigned-download?sig=signed",
      );
    });

    // Switching template on completed doc shows invalidation warning & re-disables Download
    fireEvent.change(screen.getByLabelText("Pilih templat DOCX dokumen"), {
      target: { value: customVerId },
    });
    fireEvent.click(screen.getByRole("button", { name: "Terapkan Templat" }));

    await waitFor(() => {
      expect(screen.getByRole("button", { name: "Unduh DOCX" })).toBeDisabled();
      expect(screen.getByRole("button", { name: "Generate DOCX" })).toBeEnabled();
    });
  });

  it("preserves historical template selection in select and refreshes rendering status", async () => {
    const historicalTplVerId = "77777777-7777-4777-8777-777777777777";
    const builtinVerId = "22222222-2222-4222-8222-222222222222";
    const artifact = {
      id: "art-poll-1",
      document_id: "doc-poll",
      document_version_id: "ver-poll-1",
      template_version_id: historicalTplVerId,
      object_key: "workspaces/ws-poll/documents/doc-poll/artifacts/render.docx",
      filename: "notulen-poll-v1.docx",
      content_type:
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
      size_bytes: 4096,
      content_hash: "e".repeat(64),
      created_at: "2026-11-23T09:05:00Z",
    };

    let pollCount = 0;
    const baseDoc = {
      id: "doc-poll",
      workspace_id: "ws-poll",
      created_by_user_id: "user-poll",
      document_type: "meeting_minutes",
      title: "Notulen Polling",
      status: "rendering",
      current_version_id: "ver-poll-1",
      selected_template_version_id: historicalTplVerId,
      approved_version_id: "ver-poll-1",
      created_at: "2026-11-23T09:00:00Z",
      updated_at: "2026-11-23T09:00:00Z",
      current_version: {
        id: "ver-poll-1",
        document_id: "doc-poll",
        version_number: 1,
        structured_content: {
          meeting_title: "Rapat Polling",
          meeting_date: "2026-11-23",
          attendees: ["Sakti"],
          agenda_items: ["Status render"],
          discussion_summary: "Ringkasan",
          decisions: [{ decision: "OK", origin: "user_provided" }],
          action_items: [],
          field_statuses: { meeting_title: "user_provided", meeting_date: "user_provided" },
          conflicts: [],
          provenance: [],
          warnings: [],
        },
        content_hash: "f".repeat(64),
        created_by_user_id: "user-poll",
        created_at: "2026-11-23T09:00:00Z",
        approval_status: "approved",
        approved_by_user_id: "user-poll",
        approved_at: "2026-11-23T09:01:00Z",
      },
      sources_count: 1,
      jobs: [
        {
          id: "job-render-1",
          workspace_id: "ws-poll",
          document_id: "doc-poll",
          job_type: "docx_render",
          status: "running",
          workflow_key: "docx_render_v1",
          workflow_version: "v1",
          workflow_provider: "python_worker",
          attempt_count: 1,
          started_at: "2026-11-23T09:02:00Z",
          completed_at: null,
          error_code: null,
          safe_error_message: null,
          created_at: "2026-11-23T09:02:00Z",
          updated_at: "2026-11-23T09:02:00Z",
        },
      ],
      review_readiness: {
        is_ready_for_approval: true,
        missing_required_fields: [],
        unresolved_conflict_fields: [],
        blocking_issues: [],
        optional_warnings: [],
      },
      latest_artifact: null,
    };

    const fetchMock = vi.fn((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith("/auth/refresh")) {
        return Promise.resolve(
          jsonOk({
            access_token: "tok-poll",
            token_type: "bearer",
            expires_in: 900,
            csrf_token: "csrf-poll",
            user: {
              id: "user-poll",
              email: "poll@example.com",
              display_name: "Poll User",
              email_verified: true,
              status: "active",
              created_at: "2026-11-23T09:00:00Z",
            },
          }),
        );
      }
      if (url.includes("/workspaces?") || url.endsWith("/workspaces")) {
        return Promise.resolve(
          jsonOk({
            items: [
              {
                id: "ws-poll",
                type: "organization",
                name: "Org Poll",
                owner_user_id: "user-poll",
                status: "active",
                my_role: "owner",
                created_at: "2026-11-23T09:00:00Z",
                updated_at: "2026-11-23T09:00:00Z",
              },
            ],
            total: 1,
            page: 1,
            page_size: 20,
          }),
        );
      }
      if (url.includes("/workspaces/ws-poll/documents?")) {
        return Promise.resolve(
          jsonOk({
            items: [
              {
                id: baseDoc.id,
                workspace_id: baseDoc.workspace_id,
                created_by_user_id: baseDoc.created_by_user_id,
                document_type: baseDoc.document_type,
                title: baseDoc.title,
                status: baseDoc.status,
                current_version_id: baseDoc.current_version_id,
                selected_template_version_id: baseDoc.selected_template_version_id,
                approved_version_id: baseDoc.approved_version_id,
                created_at: baseDoc.created_at,
                updated_at: baseDoc.updated_at,
              },
            ],
            total: 1,
            page: 1,
            page_size: 50,
          }),
        );
      }
      if (url.endsWith("/workspaces/ws-poll/templates")) {
        return Promise.resolve(
          jsonOk({
            items: [
              {
                id: "11111111-1111-4111-8111-111111111111",
                workspace_id: null,
                name: "Notulen Rapat Resmi v1",
                document_type: "meeting_minutes",
                description: "Templat bawaan",
                is_builtin: true,
                status: "active",
                created_by_user_id: null,
                created_at: "2026-11-23T00:00:00Z",
                updated_at: "2026-11-23T00:00:00Z",
                latest_version: null,
                published_version: {
                  id: builtinVerId,
                  template_id: "11111111-1111-4111-8111-111111111111",
                  version_number: 1,
                  storage_object_key: "builtin/notulen.docx",
                  content_hash: "a".repeat(64),
                  placeholder_schema: { placeholders: [] },
                  mapping: {},
                  validation_status: "valid",
                  created_at: "2026-11-23T00:00:00Z",
                  published_at: "2026-11-23T00:00:00Z",
                  archived_at: null,
                },
              },
            ],
          }),
        );
      }
      if (url.endsWith("/documents/doc-poll")) {
        pollCount += 1;
        if (pollCount >= 2) {
          return Promise.resolve(
            jsonOk({
              ...baseDoc,
              status: "completed",
              latest_artifact: artifact,
              jobs: [
                {
                  ...baseDoc.jobs[0],
                  status: "completed",
                  completed_at: "2026-11-23T09:05:00Z",
                },
              ],
            }),
          );
        }
        return Promise.resolve(jsonOk(baseDoc));
      }
      if (url.endsWith("/documents/doc-poll/sources")) {
        return Promise.resolve(jsonOk({ items: [], total: 0 }));
      }
      if (url.endsWith("/documents/doc-poll/versions")) {
        return Promise.resolve(jsonOk({ items: [baseDoc.current_version], total: 1 }));
      }
      return Promise.reject(new Error(`Unexpected fetch ${url}`));
    });
    vi.stubGlobal("fetch", fetchMock);

    render(<DocumentsPage />);

    await waitFor(() => {
      expect(screen.getByTestId("docx-export-panel")).toBeInTheDocument();
    });

    const selectEl = screen.getByLabelText("Pilih templat DOCX dokumen") as HTMLSelectElement;
    expect(selectEl.value).toBe(historicalTplVerId);
    expect(screen.getByText(/Historis\/Diarsipkan/i)).toBeInTheDocument();

    const refreshBtn = screen.getByRole("button", { name: "Muat Ulang Status" });
    expect(refreshBtn).toBeEnabled();
    fireEvent.click(refreshBtn);

    await waitFor(() => {
      expect(screen.getByText(/notulen-poll-v1\.docx/i)).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Unduh DOCX" })).toBeEnabled();
    });
  });

  it("displays M9 retry schedule progress and recovery retry action for failed AI jobs", async () => {
    const failedJob = {
      id: "job-ai-fail",
      workspace_id: "ws-m9",
      document_id: "doc-m9",
      job_type: "ai_generation",
      status: "failed",
      source_bundle_id: "bundle-1",
      workflow_key: "meeting_minutes_v1",
      workflow_version: "v1",
      workflow_provider: "python",
      attempt_count: 3,
      max_attempts: 3,
      next_retry_at: null,
      started_at: "2026-11-23T09:00:00Z",
      completed_at: "2026-11-23T09:02:00Z",
      error_code: "AI_PROVIDER_TIMEOUT",
      safe_error_message: "Layanan AI melebihi batas waktu setelah 3 percobaan.",
      created_at: "2026-11-23T09:00:00Z",
      updated_at: "2026-11-23T09:02:00Z",
    };
    const retryingDoc = {
      id: "doc-m9",
      workspace_id: "ws-m9",
      created_by_user_id: "usr-1",
      document_type: "meeting_minutes",
      title: "Notulen M9 Reliability",
      status: "failed",
      current_version_id: null,
      selected_template_version_id: null,
      approved_version_id: null,
      created_at: "2026-11-23T09:00:00Z",
      updated_at: "2026-11-23T09:02:00Z",
      current_version: null,
      sources_count: 1,
      jobs: [failedJob],
      review_readiness: null,
      latest_artifact: null,
    };

    let retried = false;
    const fetchMock = vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.endsWith("/auth/refresh")) {
        return Promise.resolve(
          jsonOk({
            access_token: "tok-m9",
            token_type: "bearer",
            expires_in: 900,
            csrf_token: "csrf-m9",
            user: {
              id: "usr-1",
              email: "m9@example.com",
              display_name: "M9 User",
              email_verified: true,
              status: "active",
              created_at: "2026-11-23T09:00:00Z",
            },
          }),
        );
      }
      if (url.includes("/workspaces?") || url.endsWith("/workspaces")) {
        return Promise.resolve(
          jsonOk({
            items: [{ id: "ws-m9", name: "Workspace M9", type: "personal", my_role: "owner" }],
            total: 1,
            page: 1,
            page_size: 20,
          }),
        );
      }
      if (url.includes("/workspaces/ws-m9/documents")) {
        return Promise.resolve(
          jsonOk({
            items: [{ ...retryingDoc, status: retried ? "processing" : "failed" }],
            total: 1,
            page: 1,
            page_size: 20,
          }),
        );
      }
      if (url.endsWith("/workspaces/ws-m9/templates")) {
        return Promise.resolve(jsonOk({ items: [] }));
      }
      if (url.endsWith("/documents/doc-m9/process") && init?.method === "POST") {
        retried = true;
        return Promise.resolve(
          jsonOk(
            {
              document: { ...retryingDoc, status: "processing" },
              source_bundle_id: "bundle-2",
              jobs: [
                {
                  ...failedJob,
                  id: "job-ai-retry",
                  status: "queued",
                  attempt_count: 1,
                  max_attempts: 3,
                  next_retry_at: "2026-11-23T09:05:00Z",
                  safe_error_message: null,
                },
              ],
              reservation_id: "res-2",
              reserved_credits: 2,
            },
            202,
          ),
        );
      }
      if (url.endsWith("/documents/doc-m9")) {
        return Promise.resolve(
          jsonOk({
            ...retryingDoc,
            status: retried ? "processing" : "failed",
            jobs: retried
              ? [
                  {
                    ...failedJob,
                    id: "job-ai-retry",
                    status: "queued",
                    attempt_count: 1,
                    max_attempts: 3,
                    next_retry_at: "2026-11-23T09:05:00Z",
                    safe_error_message: null,
                  },
                ]
              : [failedJob],
          }),
        );
      }
      if (url.endsWith("/documents/doc-m9/sources")) {
        return Promise.resolve(jsonOk({ items: [], total: 0 }));
      }
      if (url.endsWith("/documents/doc-m9/versions")) {
        return Promise.resolve(jsonOk({ items: [], total: 0 }));
      }
      return Promise.reject(new Error(`Unexpected fetch ${url}`));
    });
    vi.stubGlobal("fetch", fetchMock);

    render(<DocumentsPage />);

    await waitFor(() => {
      expect(screen.getByTestId("processing-job-reliability-panel")).toBeInTheDocument();
    });
    expect(screen.getByText(/Percobaan 3\/3/i)).toBeInTheDocument();
    expect(
      screen.getByText(/Layanan AI melebihi batas waktu setelah 3 percobaan\./i),
    ).toBeInTheDocument();

    const retryBtn = screen.getByRole("button", { name: "Coba Proses Ulang" });
    fireEvent.click(retryBtn);

    await waitFor(() => {
      expect(screen.getByText(/Dijadwalkan ulang/i)).toBeInTheDocument();
      expect(screen.getByText(/Percobaan 1\/3/i)).toBeInTheDocument();
    });
  });
});

