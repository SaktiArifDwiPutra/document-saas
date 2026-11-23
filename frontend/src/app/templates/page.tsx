"use client";

import Link from "next/link";
import { FormEvent, useState } from "react";

import { ApiClientError, refreshSession } from "@/lib/auth";
import {
  archiveTemplate,
  createTemplateUploadIntent,
  createTemplateVersion,
  createWorkspaceTemplate,
  DOCX_MIME_TYPE,
  ExtractedPlaceholderItem,
  getTemplate,
  getTemplatePlaceholders,
  listWorkspaceTemplates,
  PlaceholderSchemaData,
  previewTemplate,
  TemplateDetailData,
  TemplatePlaceholdersData,
  TemplatePreviewData,
  TemplateSummaryItem,
  TemplateValidateData,
  TemplateVersionItem,
  updateTemplateMapping,
  uploadTemplateBinary,
  validateTemplate,
} from "@/lib/templates";
import {
  listWorkspaces,
  resolveActiveWorkspace,
  setStoredActiveWorkspaceId,
  WorkspaceItem,
} from "@/lib/workspaces";

function extractPlaceholderList(
  schema: PlaceholderSchemaData | Record<string, unknown>,
): ExtractedPlaceholderItem[] {
  const raw = schema.placeholders;
  if (!Array.isArray(raw)) {
    return [];
  }
  return raw.filter(
    (item): item is ExtractedPlaceholderItem =>
      typeof item === "object" && item !== null && typeof (item as { name?: unknown }).name === "string",
  );
}

export default function TemplatesPage() {
  const [accessToken, setAccessToken] = useState("");
  const [workspaces, setWorkspaces] = useState<WorkspaceItem[]>([]);
  const [activeWorkspace, setActiveWorkspace] = useState<WorkspaceItem | null>(null);

  const [templates, setTemplates] = useState<TemplateSummaryItem[]>([]);
  const [selectedTemplate, setSelectedTemplate] = useState<TemplateDetailData | null>(null);
  const [selectedVersionId, setSelectedVersionId] = useState<string>("");
  const [placeholdersData, setPlaceholdersData] = useState<TemplatePlaceholdersData | null>(null);
  const [mappingDraft, setMappingDraft] = useState<Record<string, string | null>>({});
  const [validationResult, setValidationResult] = useState<TemplateValidateData | null>(null);
  const [previewResult, setPreviewResult] = useState<TemplatePreviewData | null>(null);

  const [newTemplateName, setNewTemplateName] = useState("");
  const [newTemplateDesc, setNewTemplateDesc] = useState("");
  const [selectedFile, setSelectedFile] = useState<File | null>(null);
  const [publishOnUpload, setPublishOnUpload] = useState(true);

  const [loading, setLoading] = useState(false);
  const [statusMessage, setStatusMessage] = useState<string | null>(null);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);

  const canManageTemplates =
    activeWorkspace?.type === "organization" &&
    (activeWorkspace.my_role === "owner" ||
      activeWorkspace.my_role === "admin" ||
      activeWorkspace.my_role === "editor");

  async function loadTemplateDetail(token: string, templateId: string, preferredVersionId?: string) {
    const detail = await getTemplate(token, templateId);
    setSelectedTemplate(detail);
    const chosenVer =
      (preferredVersionId
        ? detail.versions.find((ver) => ver.id === preferredVersionId)
        : undefined) ??
      detail.published_version ??
      detail.latest_version ??
      detail.versions[0] ??
      null;

    if (chosenVer) {
      setSelectedVersionId(chosenVer.id);
      const ph = await getTemplatePlaceholders(token, templateId, chosenVer.id);
      setPlaceholdersData(ph);
      setMappingDraft({ ...ph.mapping });
    } else {
      setSelectedVersionId("");
      setPlaceholdersData(null);
      setMappingDraft({});
    }
    setValidationResult(null);
    setPreviewResult(null);
  }

  async function loadTemplatesForWorkspace(
    token: string,
    workspaceId: string,
    preferredTemplateId?: string,
  ) {
    const data = await listWorkspaceTemplates(token, workspaceId);
    setTemplates(data.items);
    const nextTemplate =
      (preferredTemplateId
        ? data.items.find((item) => item.id === preferredTemplateId)
        : undefined) ??
      data.items[0] ??
      null;
    if (nextTemplate) {
      await loadTemplateDetail(token, nextTemplate.id);
    } else {
      setSelectedTemplate(null);
      setSelectedVersionId("");
      setPlaceholdersData(null);
      setMappingDraft({});
      setValidationResult(null);
      setPreviewResult(null);
    }
  }

  async function handleLoadSession() {
    setErrorMessage(null);
    setStatusMessage(null);
    setLoading(true);
    try {
      const session = await refreshSession();
      const token = session.access_token;
      setAccessToken(token);
      const wsList = await listWorkspaces(token);
      setWorkspaces(wsList.items);
      const resolved = resolveActiveWorkspace(wsList.items);
      setActiveWorkspace(resolved);
      if (resolved) {
        await loadTemplatesForWorkspace(token, resolved.id);
      }
      setStatusMessage("Daftar templat berhasil dimuat dari sesi aktif.");
    } catch (error) {
      setErrorMessage(
        error instanceof ApiClientError ? error.message : "Gagal memuat sesi atau daftar templat.",
      );
    } finally {
      setLoading(false);
    }
  }

  async function handleWorkspaceChange(workspaceId: string) {
    if (!accessToken.trim()) {
      setErrorMessage("Muat sesi atau masukkan token akses terlebih dahulu.");
      return;
    }
    setErrorMessage(null);
    setStatusMessage(null);
    setLoading(true);
    try {
      setStoredActiveWorkspaceId(workspaceId);
      const wsList = await listWorkspaces(accessToken.trim());
      setWorkspaces(wsList.items);
      const resolved = resolveActiveWorkspace(wsList.items, workspaceId);
      setActiveWorkspace(resolved);
      if (resolved) {
        await loadTemplatesForWorkspace(accessToken.trim(), resolved.id);
      }
    } catch (error) {
      setErrorMessage(
        error instanceof ApiClientError ? error.message : "Gagal mengganti workspace aktif.",
      );
    } finally {
      setLoading(false);
    }
  }

  async function handleSelectTemplate(templateId: string) {
    if (!accessToken.trim()) return;
    setErrorMessage(null);
    setStatusMessage(null);
    setLoading(true);
    try {
      await loadTemplateDetail(accessToken.trim(), templateId);
    } catch (error) {
      setErrorMessage(
        error instanceof ApiClientError ? error.message : "Gagal memuat detail templat.",
      );
    } finally {
      setLoading(false);
    }
  }

  async function handleSelectVersion(versionId: string) {
    if (!accessToken.trim() || !selectedTemplate) return;
    setSelectedVersionId(versionId);
    setErrorMessage(null);
    setLoading(true);
    try {
      const ph = await getTemplatePlaceholders(accessToken.trim(), selectedTemplate.id, versionId);
      setPlaceholdersData(ph);
      setMappingDraft({ ...ph.mapping });
      setValidationResult(null);
      setPreviewResult(null);
    } catch (error) {
      setErrorMessage(
        error instanceof ApiClientError ? error.message : "Gagal memuat versi templat.",
      );
    } finally {
      setLoading(false);
    }
  }

  async function handleCreateTemplate(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!accessToken.trim() || !activeWorkspace || !newTemplateName.trim()) {
      return;
    }
    setErrorMessage(null);
    setStatusMessage(null);
    setLoading(true);
    try {
      const created = await createWorkspaceTemplate(accessToken.trim(), activeWorkspace.id, {
        name: newTemplateName.trim(),
        description: newTemplateDesc.trim() || null,
      });
      setNewTemplateName("");
      setNewTemplateDesc("");
      await loadTemplatesForWorkspace(accessToken.trim(), activeWorkspace.id, created.id);
      setStatusMessage(`Templat "${created.name}" dibuat. Unggah file DOCX untuk menambahkan v1.`);
    } catch (error) {
      setErrorMessage(
        error instanceof ApiClientError ? error.message : "Gagal membuat templat baru.",
      );
    } finally {
      setLoading(false);
    }
  }

  async function handleUploadAndValidateVersion(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!accessToken.trim() || !activeWorkspace || !selectedTemplate || !selectedFile) {
      return;
    }
    setErrorMessage(null);
    setStatusMessage(null);
    setLoading(true);
    try {
      const intent = await createTemplateUploadIntent(accessToken.trim(), {
        workspace_id: activeWorkspace.id,
        filename: selectedFile.name,
        content_type: selectedFile.type || DOCX_MIME_TYPE,
        size_bytes: selectedFile.size,
      });
      await uploadTemplateBinary(intent.upload_url, selectedFile, intent.required_headers);
      const val = await validateTemplate(accessToken.trim(), selectedTemplate.id, {
        storage_object_key: intent.object_key,
      });
      setValidationResult(val);
      const version = await createTemplateVersion(accessToken.trim(), selectedTemplate.id, {
        storage_object_key: intent.object_key,
        publish: publishOnUpload,
      });
      setSelectedFile(null);
      await loadTemplatesForWorkspace(accessToken.trim(), activeWorkspace.id, selectedTemplate.id);
      await loadTemplateDetail(accessToken.trim(), selectedTemplate.id, version.id);
      setValidationResult(val);
      setStatusMessage(
        `Versi v${version.version_number} berhasil divalidasi${version.published_at ? " & dipublikasikan" : " sebagai draf"}.`,
      );
    } catch (error) {
      setErrorMessage(
        error instanceof ApiClientError ? error.message : "Gagal mengunggah atau memvalidasi DOCX.",
      );
    } finally {
      setLoading(false);
    }
  }

  async function handleSaveMapping(publish: boolean) {
    if (!accessToken.trim() || !activeWorkspace || !selectedTemplate || !selectedVersionId) {
      return;
    }
    setErrorMessage(null);
    setStatusMessage(null);
    setLoading(true);
    try {
      const updated = await updateTemplateMapping(accessToken.trim(), selectedTemplate.id, {
        template_version_id: selectedVersionId,
        mapping: mappingDraft,
        publish,
      });
      await loadTemplatesForWorkspace(accessToken.trim(), activeWorkspace.id, selectedTemplate.id);
      await loadTemplateDetail(accessToken.trim(), selectedTemplate.id, updated.id);
      setStatusMessage(
        publish
          ? `Pemetaan disimpan dan versi v${updated.version_number} resmi dipublikasikan.`
          : `Pemetaan draf v${updated.version_number} berhasil disimpan.`,
      );
    } catch (error) {
      setErrorMessage(
        error instanceof ApiClientError ? error.message : "Gagal menyimpan pemetaan placeholder.",
      );
    } finally {
      setLoading(false);
    }
  }

  async function handleRunValidateVersion() {
    if (!accessToken.trim() || !selectedTemplate || !selectedVersionId) return;
    setErrorMessage(null);
    setStatusMessage(null);
    setLoading(true);
    try {
      const res = await validateTemplate(accessToken.trim(), selectedTemplate.id, {
        template_version_id: selectedVersionId,
      });
      setValidationResult(res);
      setStatusMessage("Validasi ulang struktur DOCX & pemetaan berhasil.");
    } catch (error) {
      setErrorMessage(
        error instanceof ApiClientError ? error.message : "Validasi templat gagal.",
      );
    } finally {
      setLoading(false);
    }
  }

  async function handleRunPreview() {
    if (!accessToken.trim() || !selectedTemplate || !selectedVersionId) return;
    setErrorMessage(null);
    setStatusMessage(null);
    setLoading(true);
    try {
      const res = await previewTemplate(accessToken.trim(), selectedTemplate.id, {
        template_version_id: selectedVersionId,
        mapping_override: canManageTemplates && !selectedVersion?.published_at ? mappingDraft : null,
      });
      setPreviewResult(res);
      setStatusMessage("Pratinjau resolusi placeholder berhasil dijalankan (0 kredit AI).");
    } catch (error) {
      setErrorMessage(
        error instanceof ApiClientError ? error.message : "Gagal menjalankan pratinjau templat.",
      );
    } finally {
      setLoading(false);
    }
  }

  async function handleArchiveSelectedTemplate() {
    if (!accessToken.trim() || !activeWorkspace || !selectedTemplate) return;
    setErrorMessage(null);
    setStatusMessage(null);
    setLoading(true);
    try {
      await archiveTemplate(accessToken.trim(), selectedTemplate.id);
      await loadTemplatesForWorkspace(accessToken.trim(), activeWorkspace.id);
      setStatusMessage(`Templat "${selectedTemplate.name}" berhasil diarsipkan.`);
    } catch (error) {
      setErrorMessage(
        error instanceof ApiClientError ? error.message : "Gagal mengarsipkan templat.",
      );
    } finally {
      setLoading(false);
    }
  }

  const selectedVersion: TemplateVersionItem | null =
    selectedTemplate?.versions.find((ver) => ver.id === selectedVersionId) ?? null;
  const extractedPlaceholders = placeholdersData
    ? extractPlaceholderList(placeholdersData.placeholder_schema)
    : [];
  const canEditMapping =
    Boolean(canManageTemplates) &&
    selectedTemplate !== null &&
    !selectedTemplate.is_builtin &&
    selectedTemplate.status !== "archived" &&
    selectedVersion !== null &&
    selectedVersion.published_at === null &&
    selectedVersion.archived_at === null;

  return (
    <main className="mx-auto flex min-h-screen max-w-6xl flex-col gap-6 px-6 py-10">
      <section className="rounded-lg border border-slate-200 bg-white p-6 shadow-sm">
        <div className="flex flex-wrap items-center justify-between gap-4">
          <div>
            <p className="text-xs font-semibold uppercase tracking-wider text-slate-500">
              Milestone M8 — Pengelola Templat DOCX
            </p>
            <h1 className="mt-1 text-2xl font-semibold tracking-tight text-slate-900">
              Templat Notulen Rapat &amp; Pemetaan Placeholder
            </h1>
          </div>
          <div className="flex flex-wrap gap-2">
            <Link
              href="/documents"
              className="rounded-md border border-slate-300 px-3 py-1.5 text-sm font-medium text-slate-700 hover:bg-slate-50"
            >
              Tinjau Dokumen
            </Link>
            <Link
              href="/workspaces"
              className="rounded-md border border-slate-300 px-3 py-1.5 text-sm font-medium text-slate-700 hover:bg-slate-50"
            >
              Kelola Workspace
            </Link>
            <Link
              href="/"
              className="rounded-md border border-slate-300 px-3 py-1.5 text-sm font-medium text-slate-700 hover:bg-slate-50"
            >
              Beranda
            </Link>
          </div>
        </div>

        <div className="mt-4 flex flex-wrap items-end gap-3">
          <button
            type="button"
            disabled={loading}
            onClick={() => void handleLoadSession()}
            className="rounded-md bg-slate-900 px-4 py-2 text-sm font-medium text-white hover:bg-slate-800 disabled:opacity-50"
          >
            {loading ? "Memuat..." : "Muat Sesi & Daftar Templat"}
          </button>

          {workspaces.length > 0 && (
            <label className="flex flex-col gap-1 text-xs font-medium text-slate-700">
              Workspace Aktif
              <select
                aria-label="Pilih workspace aktif"
                value={activeWorkspace?.id ?? ""}
                onChange={(event) => void handleWorkspaceChange(event.target.value)}
                className="rounded-md border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900"
              >
                {workspaces.map((ws) => (
                  <option key={ws.id} value={ws.id}>
                    {ws.name} ({ws.type === "personal" ? "Pribadi" : `Org · ${ws.my_role}`})
                  </option>
                ))}
              </select>
            </label>
          )}
        </div>

        {activeWorkspace && !canManageTemplates && (
          <p className="mt-4 rounded-md border border-amber-200 bg-amber-50 px-3 py-2 text-sm text-amber-800">
            {activeWorkspace.type === "personal"
              ? "Workspace Pribadi hanya dapat menggunakan templat bawaan aplikasi (Notulen Rapat Resmi v1) dalam mode baca-saja."
              : "Peran Member hanya memiliki akses baca dan pratinjau templat organisasi."}
          </p>
        )}

        {statusMessage && (
          <p className="mt-4 rounded-md border border-emerald-200 bg-emerald-50 px-3 py-2 text-sm text-emerald-800">
            {statusMessage}
          </p>
        )}
        {errorMessage && (
          <p className="mt-4 rounded-md border border-red-200 bg-red-50 px-3 py-2 text-sm text-red-700">
            {errorMessage}
          </p>
        )}
      </section>

      <div className="grid gap-6 lg:grid-cols-3">
        <aside className="flex flex-col gap-6">
          <section className="rounded-lg border border-slate-200 bg-white p-5 shadow-sm">
            <h2 className="text-base font-semibold text-slate-900">Daftar Templat Workspace</h2>
            {templates.length === 0 ? (
              <p className="mt-3 text-sm text-slate-500">
                Klik &ldquo;Muat Sesi &amp; Daftar Templat&rdquo; untuk menampilkan templat.
              </p>
            ) : (
              <ul className="mt-3 flex flex-col gap-2">
                {templates.map((tpl) => {
                  const active = selectedTemplate?.id === tpl.id;
                  return (
                    <li key={tpl.id}>
                      <button
                        type="button"
                        onClick={() => void handleSelectTemplate(tpl.id)}
                        className={`w-full rounded-md border px-3 py-2.5 text-left transition ${
                          active
                            ? "border-slate-900 bg-slate-50"
                            : "border-slate-200 hover:bg-slate-50"
                        }`}
                      >
                        <div className="flex items-center justify-between gap-2">
                          <span className="text-sm font-medium text-slate-900">{tpl.name}</span>
                          <span className="rounded bg-slate-100 px-2 py-0.5 text-xs font-medium text-slate-700">
                            {tpl.is_builtin ? "Bawaan" : tpl.status}
                          </span>
                        </div>
                        <p className="mt-1 text-xs text-slate-500">
                          {tpl.published_version
                            ? `Terpublikasi v${tpl.published_version.version_number}`
                            : tpl.latest_version
                              ? `Draf v${tpl.latest_version.version_number}`
                              : "Belum ada file DOCX"}
                        </p>
                      </button>
                    </li>
                  );
                })}
              </ul>
            )}
          </section>

          {canManageTemplates && (
            <section className="rounded-lg border border-slate-200 bg-white p-5 shadow-sm">
              <h2 className="text-base font-semibold text-slate-900">Buat Templat Organisasi</h2>
              <form
                onSubmit={(event) => void handleCreateTemplate(event)}
                className="mt-3 flex flex-col gap-3"
              >
                <label className="flex flex-col gap-1 text-xs font-medium text-slate-700">
                  Nama Templat
                  <input
                    type="text"
                    required
                    value={newTemplateName}
                    onChange={(event) => setNewTemplateName(event.target.value)}
                    placeholder="Contoh: Notulen Rapat Direksi"
                    className="rounded-md border border-slate-300 px-3 py-2 text-sm text-slate-900"
                  />
                </label>
                <label className="flex flex-col gap-1 text-xs font-medium text-slate-700">
                  Deskripsi (Opsional)
                  <textarea
                    rows={2}
                    value={newTemplateDesc}
                    onChange={(event) => setNewTemplateDesc(event.target.value)}
                    placeholder="Deskripsi penggunaan templat"
                    className="rounded-md border border-slate-300 px-3 py-2 text-sm text-slate-900"
                  />
                </label>
                <button
                  type="submit"
                  disabled={loading || !newTemplateName.trim()}
                  className="rounded-md bg-slate-900 px-4 py-2 text-sm font-medium text-white hover:bg-slate-800 disabled:opacity-50"
                >
                  Buat Templat Kustom
                </button>
              </form>
            </section>
          )}
        </aside>

        <section className="flex flex-col gap-6 lg:col-span-2">
          {selectedTemplate ? (
            <>
              <div className="rounded-lg border border-slate-200 bg-white p-6 shadow-sm">
                <div className="flex flex-wrap items-start justify-between gap-4">
                  <div>
                    <div className="flex items-center gap-2">
                      <h2 className="text-lg font-semibold text-slate-900">
                        {selectedTemplate.name}
                      </h2>
                      <span className="rounded bg-slate-100 px-2 py-0.5 text-xs font-medium text-slate-700">
                        {selectedTemplate.is_builtin ? "Bawaan Permanen" : selectedTemplate.status}
                      </span>
                    </div>
                    {selectedTemplate.description && (
                      <p className="mt-1 text-sm text-slate-600">{selectedTemplate.description}</p>
                    )}
                  </div>

                  {canManageTemplates &&
                    !selectedTemplate.is_builtin &&
                    selectedTemplate.status !== "archived" && (
                      <button
                        type="button"
                        disabled={loading}
                        onClick={() => void handleArchiveSelectedTemplate()}
                        className="rounded-md border border-red-300 px-3 py-1.5 text-xs font-medium text-red-700 hover:bg-red-50 disabled:opacity-50"
                      >
                        Arsipkan Templat
                      </button>
                    )}
                </div>

                {selectedTemplate.versions.length > 0 && (
                  <div className="mt-4 flex flex-wrap items-end gap-3 border-t border-slate-100 pt-4">
                    <label className="flex flex-col gap-1 text-xs font-medium text-slate-700">
                      Versi Templat
                      <select
                        aria-label="Pilih versi templat"
                        value={selectedVersionId}
                        onChange={(event) => void handleSelectVersion(event.target.value)}
                        className="rounded-md border border-slate-300 bg-white px-3 py-1.5 text-sm text-slate-900"
                      >
                        {selectedTemplate.versions.map((ver) => (
                          <option key={ver.id} value={ver.id}>
                            v{ver.version_number} —{" "}
                            {ver.published_at ? "Terpublikasi (Immutable)" : "Draf"} (
                            {ver.validation_status})
                          </option>
                        ))}
                      </select>
                    </label>
                    <button
                      type="button"
                      disabled={loading}
                      onClick={() => void handleRunValidateVersion()}
                      className="rounded-md border border-slate-300 px-3 py-1.5 text-sm font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-50"
                    >
                      Validasi Ulang DOCX
                    </button>
                    <button
                      type="button"
                      disabled={loading}
                      onClick={() => void handleRunPreview()}
                      className="rounded-md bg-indigo-600 px-3 py-1.5 text-sm font-medium text-white hover:bg-indigo-500 disabled:opacity-50"
                    >
                      Muat Pratinjau Sampel (0 Kredit)
                    </button>
                  </div>
                )}

                {validationResult && (
                  <div className="mt-4 rounded-md border border-slate-200 bg-slate-50 p-3 text-xs text-slate-700">
                    <p className="font-semibold text-slate-900">
                      Status Validasi: {validationResult.valid ? "Valid" : "Tidak Valid"} ·
                      Split-run dinormalisasi: {validationResult.normalized_split_runs}
                    </p>
                    <p className="mt-1 font-mono text-[11px] text-slate-500">
                      SHA-256: {validationResult.content_hash.slice(0, 24)}...
                    </p>
                    {validationResult.warnings.length > 0 && (
                      <ul className="mt-1 list-disc pl-4 text-amber-800">
                        {validationResult.warnings.map((warn) => (
                          <li key={warn}>{warn}</li>
                        ))}
                      </ul>
                    )}
                  </div>
                )}
              </div>

              {canManageTemplates &&
                !selectedTemplate.is_builtin &&
                selectedTemplate.status !== "archived" && (
                  <div className="rounded-lg border border-slate-200 bg-white p-6 shadow-sm">
                    <h3 className="text-base font-semibold text-slate-900">
                      Unggah &amp; Validasi Versi DOCX Baru
                    </h3>
                    <p className="mt-1 text-xs text-slate-600">
                      Hanya mendukung sintaks placeholder {"{{nama_bidang}}"} di isi dokumen Word,
                      header, atau footer.
                    </p>
                    <form
                      onSubmit={(event) => void handleUploadAndValidateVersion(event)}
                      className="mt-3 flex flex-col gap-3"
                    >
                      <input
                        type="file"
                        accept=".docx"
                        onChange={(event) => setSelectedFile(event.target.files?.[0] ?? null)}
                        className="text-sm text-slate-700"
                      />
                      <label className="flex items-center gap-2 text-xs text-slate-700">
                        <input
                          type="checkbox"
                          checked={publishOnUpload}
                          onChange={(event) => setPublishOnUpload(event.target.checked)}
                        />
                        Publikasikan langsung setelah validasi DOCX berhasil
                      </label>
                      <div>
                        <button
                          type="submit"
                          disabled={loading || !selectedFile}
                          className="rounded-md bg-slate-900 px-4 py-2 text-sm font-medium text-white hover:bg-slate-800 disabled:opacity-50"
                        >
                          Unggah, Validasi &amp; Simpan Versi
                        </button>
                      </div>
                    </form>
                  </div>
                )}

              {placeholdersData && (
                <div className="rounded-lg border border-slate-200 bg-white p-6 shadow-sm">
                  <h3 className="text-base font-semibold text-slate-900">
                    Placeholder &amp; Pemetaan Bidang Notulen
                  </h3>
                  {selectedVersion?.published_at && (
                    <p className="mt-1 text-xs text-slate-600">
                      Versi v{selectedVersion.version_number} sudah dipublikasikan dan bersifat
                      permanen (immutable). Unggah versi baru bila ingin mengubah pemetaan.
                    </p>
                  )}

                  {extractedPlaceholders.length === 0 ? (
                    <p className="mt-3 text-sm text-slate-500">
                      Tidak ada placeholder yang terdeteksi pada versi templat ini.
                    </p>
                  ) : (
                    <div className="mt-4 overflow-x-auto">
                      <table className="min-w-full divide-y divide-slate-200 text-sm">
                        <thead>
                          <tr className="text-left text-xs uppercase text-slate-500">
                            <th className="py-2 pr-4">Placeholder DOCX</th>
                            <th className="py-2 pr-4">Lokasi</th>
                            <th className="py-2">Target Bidang Notulen Rapat</th>
                          </tr>
                        </thead>
                        <tbody className="divide-y divide-slate-100">
                          {extractedPlaceholders.map((ph) => (
                            <tr key={ph.name}>
                              <td className="py-2 pr-4 font-mono text-xs text-slate-900">
                                {`{{${ph.name}}}`}
                              </td>
                              <td className="py-2 pr-4 text-xs text-slate-600">
                                {ph.locations.join(", ")}
                              </td>
                              <td className="py-2">
                                <select
                                  aria-label={`Target pemetaan ${ph.name}`}
                                  disabled={!canEditMapping}
                                  value={mappingDraft[ph.name] ?? ""}
                                  onChange={(event) => {
                                    const nextVal = event.target.value || null;
                                    setMappingDraft((prev) => ({
                                      ...prev,
                                      [ph.name]: nextVal,
                                    }));
                                  }}
                                  className="w-full rounded-md border border-slate-300 bg-white px-2 py-1 text-xs text-slate-900 disabled:bg-slate-50"
                                >
                                  <option value="">-- Tidak Dipetakan --</option>
                                  {placeholdersData.supported_targets.map((target) => (
                                    <option key={target.key} value={target.key}>
                                      {target.label} ({target.key}
                                      {target.scope === "action_item_row"
                                        ? " · Baris Tindak Lanjut"
                                        : ""}
                                      )
                                    </option>
                                  ))}
                                </select>
                              </td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  )}

                  {canEditMapping && (
                    <div className="mt-4 flex flex-wrap gap-2">
                      <button
                        type="button"
                        disabled={loading}
                        onClick={() => void handleSaveMapping(false)}
                        className="rounded-md border border-slate-300 px-3 py-1.5 text-sm font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-50"
                      >
                        Simpan Pemetaan Draf
                      </button>
                      <button
                        type="button"
                        disabled={loading}
                        onClick={() => void handleSaveMapping(true)}
                        className="rounded-md bg-slate-900 px-3 py-1.5 text-sm font-medium text-white hover:bg-slate-800 disabled:opacity-50"
                      >
                        Simpan &amp; Publikasikan Versi
                      </button>
                    </div>
                  )}
                </div>
              )}

              {previewResult && (
                <div className="rounded-lg border border-slate-200 bg-white p-6 shadow-sm">
                  <h3 className="text-base font-semibold text-slate-900">
                    Hasil Pratinjau Placeholder (v{previewResult.version_number})
                  </h3>
                  {previewResult.unmapped_placeholders.length > 0 && (
                    <p className="mt-2 text-xs text-amber-700">
                      Placeholder belum dipetakan: {previewResult.unmapped_placeholders.join(", ")}
                    </p>
                  )}
                  {(previewResult.missing_placeholders?.length ?? 0) > 0 && (
                    <p className="mt-2 text-xs text-amber-700">
                      Bidang sumber kosong/belum diisi:{" "}
                      {previewResult.missing_placeholders?.join(", ")}
                    </p>
                  )}
                  {previewResult.warnings.length > 0 && (
                    <ul className="mt-2 list-disc pl-4 text-xs text-amber-800">
                      {previewResult.warnings.map((warn) => (
                        <li key={warn}>{warn}</li>
                      ))}
                    </ul>
                  )}
                  <dl className="mt-3 grid gap-2 sm:grid-cols-2">
                    {Object.entries(previewResult.resolved_placeholders).map(([key, val]) => (
                      <div key={key} className="rounded border border-slate-100 bg-slate-50 p-2">
                        <dt className="font-mono text-xs text-slate-500">{`{{${key}}}`}</dt>
                        <dd className="mt-0.5 whitespace-pre-wrap text-xs text-slate-900">{val}</dd>
                      </div>
                    ))}
                  </dl>
                  {previewResult.has_action_item_repeating_row && (
                    <div className="mt-4">
                      <h4 className="text-xs font-semibold uppercase tracking-wider text-slate-500">
                        Pratinjau Baris Berulang Tindak Lanjut
                      </h4>
                      <ul className="mt-2 flex flex-col gap-1 text-xs text-slate-800">
                        {previewResult.action_item_rows_preview.map((row, idx) => (
                          <li key={idx} className="rounded bg-slate-50 px-2 py-1 font-mono">
                            {JSON.stringify(row)}
                          </li>
                        ))}
                      </ul>
                    </div>
                  )}
                </div>
              )}
            </>
          ) : (
            <div className="rounded-lg border border-slate-200 bg-white p-8 text-sm text-slate-500 shadow-sm">
              Pilih templat pada panel kiri untuk memeriksa versi, placeholder, pemetaan, dan
              pratinjau tanpa biaya kredit.
            </div>
          )}
        </section>
      </div>
    </main>
  );
}
