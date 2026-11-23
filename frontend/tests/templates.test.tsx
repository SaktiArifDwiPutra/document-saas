import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import TemplatesPage from "@/app/templates/page";

function jsonOk(data: unknown, status = 200): Response {
  return new Response(JSON.stringify({ success: true, data }), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

const builtinTemplate = {
  id: "11111111-1111-4111-8111-111111110001",
  workspace_id: null,
  name: "Notulen Rapat Resmi v1",
  document_type: "meeting_minutes",
  description: "Templat resmi bawaan aplikasi",
  is_builtin: true,
  status: "active",
  created_by_user_id: null,
  created_at: "2026-11-19T00:00:00Z",
  updated_at: "2026-11-19T00:00:00Z",
  latest_version: {
    id: "11111111-1111-4111-8111-111111110101",
    template_id: "11111111-1111-4111-8111-111111110001",
    version_number: 1,
    storage_object_key: "builtin/templates/notulen-rapat-resmi-v1/v1.docx",
    content_hash: "a".repeat(64),
    placeholder_schema: {
      placeholders: [
        {
          name: "meeting_title",
          occurrences: [{ part: "word/document.xml", location: "body", table_row_key: null }],
          locations: ["body"],
          required: true,
        },
        {
          name: "action_item_task",
          occurrences: [{ part: "word/document.xml", location: "table", table_row_key: "t0:r1" }],
          locations: ["table"],
          required: false,
        },
      ],
    },
    mapping: { meeting_title: "meeting_title", action_item_task: "action_item_task" },
    validation_status: "valid",
    created_at: "2026-11-19T00:00:00Z",
    published_at: "2026-11-19T00:00:00Z",
    archived_at: null,
  },
  published_version: {
    id: "11111111-1111-4111-8111-111111110101",
    template_id: "11111111-1111-4111-8111-111111110001",
    version_number: 1,
    storage_object_key: "builtin/templates/notulen-rapat-resmi-v1/v1.docx",
    content_hash: "a".repeat(64),
    placeholder_schema: {
      placeholders: [
        {
          name: "meeting_title",
          occurrences: [{ part: "word/document.xml", location: "body", table_row_key: null }],
          locations: ["body"],
          required: true,
        },
        {
          name: "action_item_task",
          occurrences: [{ part: "word/document.xml", location: "table", table_row_key: "t0:r1" }],
          locations: ["table"],
          required: false,
        },
      ],
    },
    mapping: { meeting_title: "meeting_title", action_item_task: "action_item_task" },
    validation_status: "valid",
    created_at: "2026-11-19T00:00:00Z",
    published_at: "2026-11-19T00:00:00Z",
    archived_at: null,
  },
};

const supportedTargets = [
  {
    key: "meeting_title",
    label: "Judul Rapat",
    scope: "scalar_or_block",
    description: "Judul rapat resmi",
  },
  {
    key: "action_item_task",
    label: "Tugas Tindak Lanjut",
    scope: "action_item_row",
    description: "Kolom tugas pada baris berulang",
  },
];

describe("Frontend M8 Templates page", () => {
  it("shows read-only built-in template mode for Personal Workspaces", async () => {
    const fetchMock = vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/auth/refresh")) {
        return Promise.resolve(
          jsonOk({
            access_token: "tok-personal",
            token_type: "bearer",
            expires_in: 900,
            csrf_token: "csrf-1",
            user: {
              id: "u-1",
              email: "user@example.com",
              display_name: "Personal User",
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
                id: "ws-personal",
                name: "Workspace Pribadi",
                type: "personal",
                owner_user_id: "u-1",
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
      if (url.endsWith("/workspaces/ws-personal/templates")) {
        return Promise.resolve(jsonOk({ items: [builtinTemplate] }));
      }
      if (url.endsWith(`/templates/${builtinTemplate.id}`)) {
        return Promise.resolve(
          jsonOk({ ...builtinTemplate, versions: [builtinTemplate.published_version] }),
        );
      }
      if (url.includes(`/templates/${builtinTemplate.id}/placeholders`)) {
        return Promise.resolve(
          jsonOk({
            template_id: builtinTemplate.id,
            template_version_id: builtinTemplate.published_version.id,
            version_number: 1,
            validation_status: "valid",
            published_at: "2026-11-19T00:00:00Z",
            placeholder_schema: builtinTemplate.published_version.placeholder_schema,
            mapping: builtinTemplate.published_version.mapping,
            supported_targets: supportedTargets,
          }),
        );
      }
      if (url.endsWith(`/templates/${builtinTemplate.id}/preview`) && init?.method === "POST") {
        return Promise.resolve(
          jsonOk({
            template_id: builtinTemplate.id,
            template_version_id: builtinTemplate.published_version.id,
            version_number: 1,
            valid: true,
            resolved_placeholders: { meeting_title: "Rapat Evaluasi Tahunan" },
            unmapped_placeholders: [],
            missing_placeholders: ["location"],
            missing_source_fields: ["location"],
            has_action_item_repeating_row: true,
            action_item_rows_preview: [{ action_item_task: "Kirim undangan" }],
            warnings: ["Bidang lokasi belum tersedia."],
          }),
        );
      }
      return Promise.reject(new Error(`Unexpected fetch ${url}`));
    });
    vi.stubGlobal("fetch", fetchMock);

    render(<TemplatesPage />);
    fireEvent.click(screen.getByRole("button", { name: "Muat Sesi & Daftar Templat" }));

    await waitFor(() => {
      expect(screen.getByRole("heading", { name: "Notulen Rapat Resmi v1" })).toBeInTheDocument();
    });
    expect(
      screen.getByText(/Workspace Pribadi hanya dapat menggunakan templat bawaan aplikasi/i),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Buat Templat Kustom" })).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Muat Pratinjau Sampel (0 Kredit)" }));
    await waitFor(() => {
      expect(screen.getByText("Rapat Evaluasi Tahunan")).toBeInTheDocument();
      expect(screen.getByText(/Bidang sumber kosong\/belum diisi: location/i)).toBeInTheDocument();
      expect(screen.getByText("Bidang lokasi belum tersedia.")).toBeInTheDocument();
    });
  });

  it("allows org owner/admin/editor to create template, upload DOCX, map draft, and publish", async () => {
    const customDraftVer = {
      id: "ver-custom-1",
      template_id: "tpl-custom-1",
      version_number: 1,
      storage_object_key: "workspaces/ws-org/templates/custom/kustom.docx",
      content_hash: "b".repeat(64),
      placeholder_schema: {
        placeholders: [
          {
            name: "judul_rapat",
            occurrences: [{ part: "word/document.xml", location: "body", table_row_key: null }],
            locations: ["body"],
            required: false,
          },
        ],
      },
      mapping: { judul_rapat: "meeting_title" } as Record<string, string | null>,
      validation_status: "valid",
      created_at: "2026-11-19T00:00:00Z",
      published_at: null as string | null,
      archived_at: null,
    };
    const customTpl = {
      id: "tpl-custom-1",
      workspace_id: "ws-org",
      name: "Notulen Direksi",
      document_type: "meeting_minutes",
      description: "Kop khusus direksi",
      is_builtin: false,
      status: "draft",
      created_by_user_id: "u-owner",
      created_at: "2026-11-19T00:00:00Z",
      updated_at: "2026-11-19T00:00:00Z",
      latest_version: null as typeof customDraftVer | null,
      published_version: null as typeof customDraftVer | null,
    };

    const fetchMock = vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/auth/refresh")) {
        return Promise.resolve(
          jsonOk({
            access_token: "tok-org",
            token_type: "bearer",
            expires_in: 900,
            csrf_token: "csrf-org",
            user: {
              id: "u-owner",
              email: "owner@example.com",
              display_name: "Org Owner",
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
                id: "ws-org",
                name: "Organisasi M8",
                type: "organization",
                owner_user_id: "u-owner",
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
      if (url.endsWith("/workspaces/ws-org/templates") && (!init?.method || init.method === "GET")) {
        return Promise.resolve(
          jsonOk({
            items: customTpl.latest_version || customTpl.name === "Notulen Direksi"
              ? [builtinTemplate, ...(createdTemplate ? [customTpl] : [])]
              : [builtinTemplate],
          }),
        );
      }
      if (url.endsWith("/workspaces/ws-org/templates") && init?.method === "POST") {
        createdTemplate = true;
        return Promise.resolve(jsonOk(customTpl, 201));
      }
      if (url.endsWith("/templates/upload-intents")) {
        return Promise.resolve(
          jsonOk({
            object_key: customDraftVer.storage_object_key,
            upload_url: "http://localhost:8000/api/v1/storage/presigned-upload?sig=abc",
            method: "PUT",
            required_headers: { "Content-Type": "application/vnd.openxmlformats-officedocument.wordprocessingml.document" },
            expires_at: "2026-11-19T01:00:00Z",
          }),
        );
      }
      if (url.includes("/storage/presigned-upload") && init?.method === "PUT") {
        return Promise.resolve(new Response(null, { status: 200 }));
      }
      if (url.endsWith("/templates/tpl-custom-1/validate") && init?.method === "POST") {
        return Promise.resolve(
          jsonOk({
            valid: true,
            content_hash: customDraftVer.content_hash,
            placeholder_schema: customDraftVer.placeholder_schema,
            suggested_mapping: customDraftVer.mapping,
            normalized_split_runs: 2,
            warnings: ["2 placeholder split dinormalisasi."],
            template_version_id: null,
          }),
        );
      }
      if (url.endsWith("/templates/tpl-custom-1/versions") && init?.method === "POST") {
        customTpl.latest_version = customDraftVer;
        return Promise.resolve(jsonOk(customDraftVer, 201));
      }
      if (url.endsWith("/templates/tpl-custom-1/mapping") && init?.method === "PATCH") {
        const body = JSON.parse(String(init.body)) as { mapping: Record<string, string | null>; publish: boolean };
        customDraftVer.mapping = body.mapping;
        if (body.publish) {
          customDraftVer.published_at = "2026-11-19T00:05:00Z";
          customTpl.status = "active";
          customTpl.published_version = { ...customDraftVer };
        }
        return Promise.resolve(jsonOk(customDraftVer));
      }
      if (url.endsWith("/templates/tpl-custom-1")) {
        return Promise.resolve(
          jsonOk({ ...customTpl, versions: customTpl.latest_version ? [customDraftVer] : [] }),
        );
      }
      if (url.includes("/templates/tpl-custom-1/placeholders")) {
        return Promise.resolve(
          jsonOk({
            template_id: "tpl-custom-1",
            template_version_id: customDraftVer.id,
            version_number: 1,
            validation_status: "valid",
            published_at: customDraftVer.published_at,
            placeholder_schema: customDraftVer.placeholder_schema,
            mapping: customDraftVer.mapping,
            supported_targets: supportedTargets,
          }),
        );
      }
      if (url.endsWith(`/templates/${builtinTemplate.id}`)) {
        return Promise.resolve(
          jsonOk({ ...builtinTemplate, versions: [builtinTemplate.published_version] }),
        );
      }
      if (url.includes(`/templates/${builtinTemplate.id}/placeholders`)) {
        return Promise.resolve(
          jsonOk({
            template_id: builtinTemplate.id,
            template_version_id: builtinTemplate.published_version.id,
            version_number: 1,
            validation_status: "valid",
            published_at: "2026-11-19T00:00:00Z",
            placeholder_schema: builtinTemplate.published_version.placeholder_schema,
            mapping: builtinTemplate.published_version.mapping,
            supported_targets: supportedTargets,
          }),
        );
      }
      return Promise.reject(new Error(`Unexpected fetch ${url}`));
    });
    let createdTemplate = false;
    vi.stubGlobal("fetch", fetchMock);

    const { container } = render(<TemplatesPage />);
    fireEvent.click(screen.getByRole("button", { name: "Muat Sesi & Daftar Templat" }));

    await waitFor(() => {
      expect(screen.getByRole("button", { name: "Buat Templat Kustom" })).toBeInTheDocument();
    });

    fireEvent.change(screen.getByPlaceholderText("Contoh: Notulen Rapat Direksi"), {
      target: { value: "Notulen Direksi" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Buat Templat Kustom" }));

    await waitFor(() => {
      expect(screen.getByRole("heading", { name: "Notulen Direksi" })).toBeInTheDocument();
    });

    const fileInput = container.querySelector('input[type="file"]') as HTMLInputElement;
    const docxFile = new File([new Uint8Array([0x50, 0x4b, 0x03, 0x04])], "direksi.docx", {
      type: "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    });
    fireEvent.change(fileInput, { target: { files: [docxFile] } });
    fireEvent.click(screen.getByRole("button", { name: "Unggah, Validasi & Simpan Versi" }));

    await waitFor(() => {
      expect(screen.getByText(/Split-run dinormalisasi: 2/i)).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Simpan & Publikasikan Versi" })).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole("button", { name: "Simpan & Publikasikan Versi" }));
    await waitFor(() => {
      expect(screen.getByText(/resmi dipublikasikan/i)).toBeInTheDocument();
    });
  });
});
