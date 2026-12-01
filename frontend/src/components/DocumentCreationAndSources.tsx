"use client";

import { FormEvent, useState } from "react";

import { ApiClientError } from "@/lib/auth";
import {
  createDocumentSourceUploadIntent,
  createWorkspaceDocument,
  processDocument,
  submitDocumentSource,
  type DocumentDetailData,
  type DocumentSourceData,
} from "@/lib/documents";
import type { TemplateSummaryItem } from "@/lib/templates";

interface CreateDocumentPanelProps {
  accessToken: string;
  workspaceId: string;
  templates: TemplateSummaryItem[];
  disabled?: boolean;
  onCreated: (doc: DocumentDetailData) => Promise<void> | void;
  onCancel?: () => void;
}

export function CreateDocumentPanel({
  accessToken,
  workspaceId,
  templates,
  disabled = false,
  onCreated,
  onCancel,
}: CreateDocumentPanelProps) {
  const [title, setTitle] = useState("");
  const [templateVersionId, setTemplateVersionId] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);

  const publishedTemplates = templates.filter((tpl) => tpl.published_version !== null);

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!title.trim() || !accessToken) return;
    setSubmitting(true);
    setErrorMessage(null);
    try {
      const created = await createWorkspaceDocument(accessToken, workspaceId, {
        title: title.trim(),
        document_type: "meeting_minutes",
        selected_template_version_id: templateVersionId || null,
      });
      setTitle("");
      setTemplateVersionId("");
      await onCreated(created);
    } catch (err) {
      setErrorMessage(
        err instanceof ApiClientError ? err.message : "Gagal membuat dokumen notulen baru.",
      );
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <section
      aria-label="Formulir buat dokumen baru"
      className="rounded-xl border border-slate-200 bg-white p-5 shadow-sm"
    >
      <div className="flex items-center justify-between gap-2">
        <div>
          <h2 className="text-base font-semibold text-slate-950">Buat Dokumen Notulen Baru</h2>
          <p className="text-xs text-slate-600">
            Dokumen dimulai sebagai draf agar Anda dapat menambahkan sumber rapat terlebih dahulu.
          </p>
        </div>
        {onCancel && (
          <button
            type="button"
            onClick={onCancel}
            className="rounded-lg border border-slate-300 px-3 py-1 text-xs font-medium text-slate-700 hover:bg-slate-50"
          >
            Tutup
          </button>
        )}
      </div>

      <form onSubmit={(e) => void handleSubmit(e)} className="mt-4 grid gap-4 sm:grid-cols-3">
        <div className="sm:col-span-2">
          <label htmlFor="new-doc-title" className="block text-xs font-medium text-slate-700">
            Judul Dokumen
          </label>
          <input
            id="new-doc-title"
            type="text"
            required
            value={title}
            onChange={(event) => setTitle(event.target.value)}
            placeholder="Contoh: Notulen Rapat Koordinasi Q3"
            className="mt-1 w-full rounded-lg border border-slate-300 px-3 py-2 text-sm text-slate-900"
          />
        </div>

        <div>
          <label htmlFor="new-doc-template" className="block text-xs font-medium text-slate-700">
            Templat DOCX (Opsional)
          </label>
          <select
            id="new-doc-template"
            value={templateVersionId}
            onChange={(event) => setTemplateVersionId(event.target.value)}
            className="mt-1 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900"
          >
            <option value="">Otomatis (Notulen Rapat Resmi)</option>
            {publishedTemplates.map((tpl) => {
              const ver = tpl.published_version;
              if (!ver) return null;
              return (
                <option key={ver.id} value={ver.id}>
                  {tpl.name} (v{ver.version_number})
                </option>
              );
            })}
          </select>
        </div>

        {errorMessage && (
          <p
            role="alert"
            className="rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-800 sm:col-span-3"
          >
            {errorMessage}
          </p>
        )}

        <div className="flex justify-end sm:col-span-3">
          <button
            type="submit"
            disabled={disabled || submitting || !title.trim()}
            className="rounded-lg bg-slate-900 px-4 py-2 text-sm font-medium text-white hover:bg-slate-800 disabled:opacity-50"
          >
            {submitting ? "Membuat..." : "Buat Draf Dokumen"}
          </button>
        </div>
      </form>
    </section>
  );
}

interface DocumentSourcesPanelProps {
  accessToken: string;
  workspaceId: string;
  document: DocumentDetailData;
  sources: DocumentSourceData[];
  readOnly: boolean;
  onUpdated: () => Promise<void> | void;
  onStatusMessage: (msg: string) => void;
  onErrorMessage: (msg: string) => void;
}

export function DocumentSourcesPanel({
  accessToken,
  workspaceId,
  document,
  sources,
  readOnly,
  onUpdated,
  onStatusMessage,
  onErrorMessage,
}: DocumentSourcesPanelProps) {
  const [sourceTab, setSourceTab] = useState<"text" | "form" | "upload">("text");
  const [sourceName, setSourceName] = useState("");
  const [rawText, setRawText] = useState("");

  const [meetingTitle, setMeetingTitle] = useState(document.title);
  const [meetingDate, setMeetingDate] = useState("");
  const [meetingLocation, setMeetingLocation] = useState("");
  const [attendeesText, setAttendeesText] = useState("");
  const [notesText, setNotesText] = useState("");

  const [uploadFile, setUploadFile] = useState<File | null>(null);
  const [busy, setBusy] = useState(false);

  const canModifySources =
    !readOnly && (document.status === "draft" || document.status === "failed");
  const canProcessAi =
    canModifySources && sources.some((src) => src.validation_status !== "rejected");

  async function handleSubmitTextSource(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!rawText.trim() || !accessToken) return;
    setBusy(true);
    onErrorMessage("");
    try {
      await submitDocumentSource(accessToken, workspaceId, document.id, {
        source_type: "text",
        source_name: sourceName.trim() || "Catatan Rapat",
        raw_text: rawText.trim(),
      });
      setSourceName("");
      setRawText("");
      await onUpdated();
      onStatusMessage("Sumber teks berhasil ditambahkan ke dokumen.");
    } catch (err) {
      onErrorMessage(err instanceof ApiClientError ? err.message : "Gagal menyimpan sumber teks.");
    } finally {
      setBusy(false);
    }
  }

  async function handleSubmitFormSource(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!meetingTitle.trim() || !accessToken) return;
    setBusy(true);
    onErrorMessage("");
    try {
      const attendees = attendeesText
        .split(/[\n,]+/)
        .map((item) => item.trim())
        .filter(Boolean);
      await submitDocumentSource(accessToken, workspaceId, document.id, {
        source_type: "form",
        source_name: sourceName.trim() || "Formulir Rapat",
        form_data: {
          meeting_title: meetingTitle.trim(),
          meeting_date: meetingDate.trim() || null,
          location: meetingLocation.trim() || null,
          attendees,
          notes: notesText.trim() || null,
        },
      });
      setSourceName("");
      setNotesText("");
      await onUpdated();
      onStatusMessage("Sumber formulir terstruktur berhasil ditambahkan.");
    } catch (err) {
      onErrorMessage(
        err instanceof ApiClientError ? err.message : "Gagal menyimpan sumber formulir.",
      );
    } finally {
      setBusy(false);
    }
  }

  async function handleSubmitUploadSource(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!uploadFile || !accessToken) return;
    setBusy(true);
    onErrorMessage("");
    try {
      const contentType = uploadFile.type || "text/plain";
      const intent = await createDocumentSourceUploadIntent(
        accessToken,
        workspaceId,
        document.id,
        {
          filename: uploadFile.name,
          content_type: contentType,
          size_bytes: uploadFile.size,
        },
      );
      const putRes = await fetch(intent.upload_url, {
        method: intent.method,
        headers: intent.required_headers,
        body: uploadFile,
      });
      if (!putRes.ok) {
        throw new ApiClientError("STORAGE_ERROR", "Gagal mengunggah berkas ke penyimpanan.");
      }
      await submitDocumentSource(accessToken, workspaceId, document.id, {
        source_type: "upload",
        source_name: sourceName.trim() || uploadFile.name,
        object_key: intent.object_key,
        filename: uploadFile.name,
        content_type: contentType,
      });
      setUploadFile(null);
      setSourceName("");
      await onUpdated();
      onStatusMessage(`Berkas '${uploadFile.name}' berhasil diunggah sebagai sumber dokumen.`);
    } catch (err) {
      onErrorMessage(err instanceof ApiClientError ? err.message : "Gagal mengunggah sumber.");
    } finally {
      setBusy(false);
    }
  }

  async function handleTriggerProcess() {
    if (!accessToken) return;
    setBusy(true);
    onErrorMessage("");
    try {
      await processDocument(accessToken, document.id);
      await onUpdated();
      onStatusMessage("Pemrosesan AI telah dimasukkan ke antrean.");
    } catch (err) {
      onErrorMessage(err instanceof ApiClientError ? err.message : "Gagal memulai pemrosesan AI.");
    } finally {
      setBusy(false);
    }
  }

  return (
    <section
      aria-label="Sumber Dokumen dan Pemrosesan"
      className="rounded-xl border border-slate-200 bg-white p-5 shadow-sm"
    >
      <div className="flex flex-col gap-3 border-b border-slate-100 pb-4 sm:flex-row sm:items-center sm:justify-between">
        <div>
          <h3 className="text-base font-semibold text-slate-950">
            Sumber Dokumen ({sources.length})
          </h3>
          <p className="text-xs text-slate-600">
            Tambahkan transkrip teks, formulir rapat, atau berkas sumber sebelum menjalankan
            penyusunan AI.
          </p>
        </div>
        {canModifySources && (
          <button
            type="button"
            disabled={!canProcessAi || busy}
            onClick={() => void handleTriggerProcess()}
            className="rounded-lg bg-slate-900 px-4 py-2 text-xs font-medium text-white hover:bg-slate-800 disabled:opacity-50"
          >
            {busy ? "Memproses..." : "Proses Dokumen (AI)"}
          </button>
        )}
      </div>

      {sources.length > 0 ? (
        <ul className="mt-3 divide-y divide-slate-100 text-xs">
          {sources.map((src) => (
            <li key={src.id} className="flex items-center justify-between gap-3 py-2">
              <div>
                <span className="font-medium text-slate-900">
                  {src.source_name || src.source_type}
                </span>
                <span className="ml-2 text-slate-500">({src.source_type})</span>
              </div>
              <span
                className={`rounded-full px-2 py-0.5 font-medium ${
                  src.validation_status === "valid"
                    ? "bg-emerald-100 text-emerald-800"
                    : src.validation_status === "rejected"
                      ? "bg-rose-100 text-rose-800"
                      : "bg-amber-100 text-amber-800"
                }`}
              >
                {src.validation_status}
              </span>
            </li>
          ))}
        </ul>
      ) : (
        <p className="mt-3 text-xs text-slate-500">Belum ada sumber ditambahkan untuk dokumen ini.</p>
      )}

      {canModifySources && (
        <div className="mt-4 border-t border-slate-100 pt-4">
          <div className="flex flex-wrap gap-2">
            {(
              [
                ["text", "Teks / Transkrip"],
                ["form", "Formulir Rapat"],
                ["upload", "Unggah Berkas"],
              ] as const
            ).map(([key, label]) => (
              <button
                key={key}
                type="button"
                onClick={() => setSourceTab(key)}
                className={`rounded-lg px-3 py-1.5 text-xs font-medium ${
                  sourceTab === key
                    ? "bg-slate-900 text-white"
                    : "border border-slate-300 bg-white text-slate-700 hover:bg-slate-50"
                }`}
              >
                {label}
              </button>
            ))}
          </div>

          {sourceTab === "text" && (
            <form onSubmit={(e) => void handleSubmitTextSource(e)} className="mt-3 space-y-3">
              <input
                type="text"
                value={sourceName}
                onChange={(event) => setSourceName(event.target.value)}
                placeholder="Nama sumber (mis. Transkrip Zoom Rapat)"
                className="w-full rounded-lg border border-slate-300 px-3 py-2 text-xs text-slate-900"
              />
              <textarea
                rows={4}
                required
                value={rawText}
                onChange={(event) => setRawText(event.target.value)}
                placeholder="Tempel catatan atau transkrip rapat di sini..."
                className="w-full rounded-lg border border-slate-300 px-3 py-2 text-xs text-slate-900"
              />
              <button
                type="submit"
                disabled={busy || !rawText.trim()}
                className="rounded-lg border border-slate-300 bg-white px-3.5 py-1.5 text-xs font-medium text-slate-800 hover:bg-slate-50 disabled:opacity-50"
              >
                Tambah Sumber Teks
              </button>
            </form>
          )}

          {sourceTab === "form" && (
            <form onSubmit={(e) => void handleSubmitFormSource(e)} className="mt-3 grid gap-3 sm:grid-cols-2">
              <input
                type="text"
                required
                value={meetingTitle}
                onChange={(event) => setMeetingTitle(event.target.value)}
                placeholder="Judul Rapat"
                className="rounded-lg border border-slate-300 px-3 py-2 text-xs text-slate-900 sm:col-span-2"
              />
              <input
                type="text"
                value={meetingDate}
                onChange={(event) => setMeetingDate(event.target.value)}
                placeholder="Tanggal Rapat (mis. 2026-04-20)"
                className="rounded-lg border border-slate-300 px-3 py-2 text-xs text-slate-900"
              />
              <input
                type="text"
                value={meetingLocation}
                onChange={(event) => setMeetingLocation(event.target.value)}
                placeholder="Lokasi / Tautan"
                className="rounded-lg border border-slate-300 px-3 py-2 text-xs text-slate-900"
              />
              <input
                type="text"
                value={attendeesText}
                onChange={(event) => setAttendeesText(event.target.value)}
                placeholder="Peserta (pisahkan dengan koma)"
                className="rounded-lg border border-slate-300 px-3 py-2 text-xs text-slate-900 sm:col-span-2"
              />
              <textarea
                rows={3}
                value={notesText}
                onChange={(event) => setNotesText(event.target.value)}
                placeholder="Ringkasan pembahasan & keputusan"
                className="rounded-lg border border-slate-300 px-3 py-2 text-xs text-slate-900 sm:col-span-2"
              />
              <div className="sm:col-span-2">
                <button
                  type="submit"
                  disabled={busy || !meetingTitle.trim()}
                  className="rounded-lg border border-slate-300 bg-white px-3.5 py-1.5 text-xs font-medium text-slate-800 hover:bg-slate-50 disabled:opacity-50"
                >
                  Simpan Sumber Formulir
                </button>
              </div>
            </form>
          )}

          {sourceTab === "upload" && (
            <form onSubmit={(e) => void handleSubmitUploadSource(e)} className="mt-3 space-y-3">
              <input
                type="text"
                value={sourceName}
                onChange={(event) => setSourceName(event.target.value)}
                placeholder="Nama tampilan sumber (opsional)"
                className="w-full rounded-lg border border-slate-300 px-3 py-2 text-xs text-slate-900"
              />
              <input
                type="file"
                accept=".txt,.md,.pdf,.docx,.vtt,.srt"
                onChange={(event) => setUploadFile(event.target.files?.[0] ?? null)}
                className="block text-xs text-slate-700"
              />
              <button
                type="submit"
                disabled={busy || !uploadFile}
                className="rounded-lg border border-slate-300 bg-white px-3.5 py-1.5 text-xs font-medium text-slate-800 hover:bg-slate-50 disabled:opacity-50"
              >
                Unggah &amp; Lampirkan Sumber
              </button>
            </form>
          )}
        </div>
      )}
    </section>
  );
}
