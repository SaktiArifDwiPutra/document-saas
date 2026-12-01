"use client";

import { useCallback, useEffect, useState } from "react";

import { AppShell } from "@/components/AppShell";
import {
  ConflictResolutionCard,
  ConflictResolutionMode,
} from "@/components/ConflictResolutionCard";
import {
  CreateDocumentPanel,
  DocumentSourcesPanel,
} from "@/components/DocumentCreationAndSources";
import { InspectorTab, ReviewInspectorPanel } from "@/components/ReviewInspectorPanel";
import { ApiClientError } from "@/lib/auth";
import {
  approveDocument,
  computeDraftDirtySignature,
  deleteDocument,
  DocumentDetailData,
  DocumentSourceData,
  DocumentSummaryData,
  DocumentVersionData,
  evaluateClientReviewReadiness,
  generateDocument,
  getDocument,
  getDocumentDownloadUrl,
  listDocumentSources,
  listDocumentVersions,
  listWorkspaceDocuments,
  MeetingMinutesDraftContent,
  normalizeDraftForEditor,
  processDocument,
  ReviewFieldStatus,
  updateDocument,
} from "@/lib/documents";
import { useAppSession } from "@/lib/session-context";
import { listWorkspaceTemplates, TemplateSummaryItem } from "@/lib/templates";
import { WorkspaceItem } from "@/lib/workspaces";

const DOC_STATUS_BADGES: Record<string, { label: string; className: string }> = {
  draft: { label: "Draf", className: "bg-slate-100 text-slate-700" },
  queued: { label: "Antrean", className: "bg-amber-100 text-amber-800" },
  processing: { label: "Sedang Diproses AI", className: "bg-sky-100 text-sky-800" },
  ready_for_review: { label: "Perlu Ditinjau", className: "bg-amber-100 text-amber-800" },
  review_required: { label: "Perlu Ditinjau", className: "bg-amber-100 text-amber-800" },
  approved: { label: "Telah Disetujui", className: "bg-emerald-100 text-emerald-800" },
  rendering: { label: "Merender DOCX", className: "bg-sky-100 text-sky-800" },
  completed: { label: "Selesai", className: "bg-emerald-100 text-emerald-800" },
  failed: { label: "Gagal", className: "bg-red-100 text-red-700" },
  archived: { label: "Diarsipkan", className: "bg-slate-100 text-slate-500" },
};

const FIELD_STATUS_BADGES: Record<ReviewFieldStatus, { label: string; className: string }> = {
  grounded: { label: "Didukung Sumber", className: "bg-sky-50 text-sky-800 border-sky-200" },
  user_provided: {
    label: "Diisi Peninjau",
    className: "bg-indigo-50 text-indigo-800 border-indigo-200",
  },
  missing: { label: "Belum Tersedia", className: "bg-slate-50 text-slate-600 border-slate-200" },
  conflicting: { label: "Konflik", className: "bg-amber-50 text-amber-800 border-amber-300" },
};

function computeCanEditDocument(
  workspace: WorkspaceItem | null,
  doc: DocumentDetailData | null,
  currentUserId: string | null,
): boolean {
  if (!workspace || !doc) {
    return false;
  }
  if (workspace.type === "personal") {
    return (
      workspace.my_role === "owner" &&
      (currentUserId === null || doc.created_by_user_id === currentUserId)
    );
  }
  if (workspace.my_role === "owner" || workspace.my_role === "admin") {
    return true;
  }
  if (workspace.my_role === "editor" || workspace.my_role === "member") {
    return Boolean(currentUserId && doc.created_by_user_id === currentUserId);
  }
  return false;
}

function getScalarFieldValue(draft: MeetingMinutesDraftContent, fieldPath: string): string {
  switch (fieldPath) {
    case "meeting_title":
      return draft.meeting_title ?? "";
    case "meeting_date":
      return draft.meeting_date ?? "";
    case "meeting_time":
      return draft.meeting_time ?? "";
    case "location":
      return draft.location ?? "";
    case "organizer":
      return draft.organizer ?? "";
    case "chairperson":
      return draft.chairperson ?? "";
    case "discussion_summary":
      return draft.discussion_summary ?? "";
    default:
      return "";
  }
}

function setScalarFieldValue(
  draft: MeetingMinutesDraftContent,
  fieldPath: string,
  value: string,
): MeetingMinutesDraftContent {
  const nextVal = value === "" ? null : value;
  switch (fieldPath) {
    case "meeting_title":
      return { ...draft, meeting_title: nextVal };
    case "meeting_date":
      return { ...draft, meeting_date: nextVal };
    case "meeting_time":
      return { ...draft, meeting_time: nextVal };
    case "location":
      return { ...draft, location: nextVal };
    case "organizer":
      return { ...draft, organizer: nextVal };
    case "chairperson":
      return { ...draft, chairperson: nextVal };
    case "discussion_summary":
      return { ...draft, discussion_summary: nextVal };
    default:
      return draft;
  }
}

function moveArrayItem<T>(items: T[], index: number, direction: -1 | 1): T[] {
  const target = index + direction;
  if (target < 0 || target >= items.length) {
    return items;
  }
  const copy = [...items];
  const [removed] = copy.splice(index, 1);
  copy.splice(target, 0, removed);
  return copy;
}

function FieldStatusPill({
  status,
  hasProvenance,
  onInspect,
}: {
  status: ReviewFieldStatus;
  hasProvenance?: boolean;
  onInspect?: () => void;
}) {
  const badge = FIELD_STATUS_BADGES[status];
  return (
    <span className="inline-flex items-center gap-1.5">
      <span className={`rounded border px-1.5 py-0.5 text-[11px] font-medium ${badge.className}`}>
        {badge.label}
      </span>
      {hasProvenance && onInspect ? (
        <button
          type="button"
          onClick={onInspect}
          className="text-[11px] font-medium text-slate-600 underline hover:text-slate-900"
        >
          Lihat Bukti
        </button>
      ) : null}
    </span>
  );
}

export default function DocumentsPage() {
  const { status: sessionStatus, accessToken: sessionAccessToken, user, activeWorkspace } =
    useAppSession();
  const accessToken = sessionAccessToken ?? "";
  const currentUserId = user?.id ?? null;

  const [documents, setDocuments] = useState<DocumentSummaryData[]>([]);
  const [workspaceTemplates, setWorkspaceTemplates] = useState<TemplateSummaryItem[]>([]);
  const [selectedTemplateVersionId, setSelectedTemplateVersionId] = useState<string>("");
  const [selectedDoc, setSelectedDoc] = useState<DocumentDetailData | null>(null);
  const [sources, setSources] = useState<DocumentSourceData[]>([]);
  const [versions, setVersions] = useState<DocumentVersionData[]>([]);
  const [showCreatePanel, setShowCreatePanel] = useState(false);
  const [searchQuery, setSearchQuery] = useState("");
  const [statusFilter, setStatusFilter] = useState("all");
  const [docPage, setDocPage] = useState(1);
  const [renderBusy, setRenderBusy] = useState(false);
  const [downloadBusy, setDownloadBusy] = useState(false);
  const [deleteBusy, setDeleteBusy] = useState(false);
  const [lastDownloadUrl, setLastDownloadUrl] = useState<string | null>(null);

  const [editorTitle, setEditorTitle] = useState("");
  const [editorDraft, setEditorDraft] = useState<MeetingMinutesDraftContent | null>(null);
  const [conflictResolutions, setConflictResolutions] = useState<
    Record<string, ConflictResolutionMode>
  >({});
  const [loadedHistoricalVersionNumber, setLoadedHistoricalVersionNumber] = useState<
    number | null
  >(null);
  const [pendingSwitchDocId, setPendingSwitchDocId] = useState<string | null>(null);

  const [inspectorTab, setInspectorTab] = useState<InspectorTab>("sources");
  const [focusedFieldPath, setFocusedFieldPath] = useState<string | null>(null);
  const [highlightedSourceId, setHighlightedSourceId] = useState<string | null>(null);
  const [confirmApproveOpen, setConfirmApproveOpen] = useState(false);

  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [statusMessage, setStatusMessage] = useState<string | null>(null);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);

  const persistedVersion = selectedDoc?.current_version ?? null;
  const persistedDraft = persistedVersion
    ? normalizeDraftForEditor(persistedVersion.structured_content)
    : null;
  const resolvedConflictFields = Object.keys(conflictResolutions);

  const isDirty = Boolean(
    selectedDoc &&
      editorDraft &&
      computeDraftDirtySignature(editorDraft, resolvedConflictFields, editorTitle) !==
        computeDraftDirtySignature(persistedDraft, [], selectedDoc.title),
  );

  useEffect(() => {
    if (!isDirty) {
      return;
    }
    const handleBeforeUnload = (event: BeforeUnloadEvent) => {
      event.preventDefault();
      event.returnValue = "";
    };
    window.addEventListener("beforeunload", handleBeforeUnload);
    return () => window.removeEventListener("beforeunload", handleBeforeUnload);
  }, [isDirty]);

  const isAsyncDocActive = Boolean(
    accessToken.trim() &&
      selectedDoc &&
      !isDirty &&
      !saving &&
      !renderBusy &&
      (selectedDoc.status === "processing" ||
        selectedDoc.status === "rendering" ||
        selectedDoc.jobs.some(
          (job) => job.status === "queued" || job.status === "running",
        )),
  );

  useEffect(() => {
    if (!isAsyncDocActive || !selectedDoc) {
      return;
    }
    const token = accessToken.trim();
    const docId = selectedDoc.id;
    let cancelled = false;
    const timer = window.setInterval(() => {
      void Promise.all([
        getDocument(token, docId),
        listDocumentSources(token, docId),
        listDocumentVersions(token, docId),
      ])
        .then(([detail, srcRes, verRes]) => {
          if (cancelled) {
            return;
          }
          setSelectedDoc(detail);
          setSources(srcRes.items);
          setVersions(verRes.items);
          setDocuments((prev) =>
            prev.map((item) =>
              item.id === detail.id
                ? {
                    ...item,
                    title: detail.title,
                    status: detail.status,
                    current_version_id: detail.current_version_id,
                    selected_template_version_id: detail.selected_template_version_id,
                    approved_version_id: detail.approved_version_id,
                    updated_at: detail.updated_at,
                  }
                : item,
            ),
          );
        })
        .catch(() => undefined);
    }, 2500);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, [isAsyncDocActive, accessToken, selectedDoc]);

  function applyDocumentState(
    detail: DocumentDetailData,
    srcItems: DocumentSourceData[],
    verItems: DocumentVersionData[],
  ) {
    setSelectedDoc(detail);
    setSources(srcItems);
    setVersions(verItems);
    setEditorTitle(detail.title);
    setEditorDraft(
      detail.current_version
        ? normalizeDraftForEditor(detail.current_version.structured_content)
        : null,
    );
    setConflictResolutions({});
    setLoadedHistoricalVersionNumber(null);
    setConfirmApproveOpen(false);
    setPendingSwitchDocId(null);
    setSelectedTemplateVersionId(detail.selected_template_version_id ?? "");
    setLastDownloadUrl(null);
  }

  const loadDocumentBundle = useCallback(async (token: string, documentId: string) => {
    const [detail, srcRes, verRes] = await Promise.all([
      getDocument(token, documentId),
      listDocumentSources(token, documentId),
      listDocumentVersions(token, documentId),
    ]);
    applyDocumentState(detail, srcRes.items, verRes.items);
    setDocuments((prev) =>
      prev.map((item) =>
        item.id === detail.id
          ? {
              ...item,
              title: detail.title,
              status: detail.status,
              current_version_id: detail.current_version_id,
              selected_template_version_id: detail.selected_template_version_id,
              approved_version_id: detail.approved_version_id,
              updated_at: detail.updated_at,
            }
          : item,
      ),
    );
  }, []);

  async function handleRefreshRenderStatus() {
    if (!accessToken.trim() || !selectedDoc) {
      return;
    }
    setErrorMessage(null);
    setRenderBusy(true);
    try {
      await loadDocumentBundle(accessToken.trim(), selectedDoc.id);
    } catch (error) {
      setErrorMessage(
        error instanceof ApiClientError ? error.message : "Gagal memuat ulang status dokumen.",
      );
    } finally {
      setRenderBusy(false);
    }
  }

  const syncWorkspaceAndDocuments = useCallback(
    async (token: string, workspace: WorkspaceItem | null, preferredDocId?: string | null) => {
      if (!workspace) {
        setDocuments([]);
        setWorkspaceTemplates([]);
        setSelectedDoc(null);
        setEditorDraft(null);
        return;
      }

      const [docsRes, tplRes] = await Promise.all([
        listWorkspaceDocuments(token, workspace.id, 1, 100),
        listWorkspaceTemplates(token, workspace.id).catch(() => ({ items: [] })),
      ]);
      setDocuments(docsRes.items);
      setWorkspaceTemplates(tplRes.items);
      const queryDocId =
        preferredDocId ??
        (typeof window !== "undefined"
          ? new URLSearchParams(window.location.search).get("id")
          : null);
      const targetDocId =
        queryDocId && docsRes.items.some((d) => d.id === queryDocId)
          ? queryDocId
          : docsRes.items[0]?.id ?? null;

      if (targetDocId) {
        await loadDocumentBundle(token, targetDocId);
      } else {
        setSelectedDoc(null);
        setSources([]);
        setVersions([]);
        setEditorDraft(null);
      }
    },
    [loadDocumentBundle],
  );

  useEffect(() => {
    if (sessionStatus !== "authenticated" || !accessToken || !activeWorkspace) {
      return;
    }
    let cancelled = false;
    setLoading(true);
    setErrorMessage(null);
    setDocPage(1);
    void syncWorkspaceAndDocuments(accessToken, activeWorkspace)
      .catch((error) => {
        if (!cancelled) {
          setErrorMessage(
            error instanceof ApiClientError ? error.message : "Gagal memuat dokumen workspace.",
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
  }, [sessionStatus, accessToken, activeWorkspace, syncWorkspaceAndDocuments]);

  async function handleDocumentCreated(created: DocumentDetailData) {
    setShowCreatePanel(false);
    setStatusMessage(`Draf dokumen "${created.title}" berhasil dibuat. Tambahkan sumber lalu jalankan AI.`);
    if (accessToken && activeWorkspace) {
      await syncWorkspaceAndDocuments(accessToken, activeWorkspace, created.id);
    }
  }

  async function handleDeleteSelectedDocument() {
    if (!accessToken || !selectedDoc || !activeWorkspace) return;
    setDeleteBusy(true);
    setErrorMessage(null);
    setStatusMessage(null);
    try {
      const deletedTitle = selectedDoc.title;
      await deleteDocument(accessToken, selectedDoc.id);
      await syncWorkspaceAndDocuments(accessToken, activeWorkspace);
      setStatusMessage(`Dokumen "${deletedTitle}" berhasil diarsipkan/dihapus.`);
    } catch (error) {
      setErrorMessage(
        error instanceof ApiClientError ? error.message : "Gagal menghapus dokumen.",
      );
    } finally {
      setDeleteBusy(false);
    }
  }

  async function handleSelectDocument(documentId: string, force = false) {
    if (!accessToken.trim()) {
      return;
    }
    if (isDirty && !force && selectedDoc?.id !== documentId) {
      setPendingSwitchDocId(documentId);
      return;
    }
    setErrorMessage(null);
    setStatusMessage(null);
    setLoading(true);
    try {
      await loadDocumentBundle(accessToken.trim(), documentId);
    } catch (error) {
      setErrorMessage(
        error instanceof ApiClientError ? error.message : "Gagal memuat detail dokumen.",
      );
    } finally {
      setLoading(false);
    }
  }

  function handleResetChanges() {
    if (!selectedDoc) {
      return;
    }
    setEditorTitle(selectedDoc.title);
    setEditorDraft(
      selectedDoc.current_version
        ? normalizeDraftForEditor(selectedDoc.current_version.structured_content)
        : null,
    );
    setConflictResolutions({});
    setLoadedHistoricalVersionNumber(null);
    setConfirmApproveOpen(false);
    setPendingSwitchDocId(null);
    setStatusMessage("Perubahan lokal dikembalikan ke versi aktif tersimpan.");
  }

  async function handleSaveNewVersion() {
    if (!accessToken.trim() || !selectedDoc || !editorDraft || !persistedVersion) {
      return;
    }
    setErrorMessage(null);
    setStatusMessage(null);
    setSaving(true);
    try {
      const updated = await updateDocument(accessToken.trim(), selectedDoc.id, {
        title: editorTitle.trim() || selectedDoc.title,
        structured_content: editorDraft as unknown as Record<string, unknown>,
        expected_version_id: persistedVersion.id,
        expected_content_hash: persistedVersion.content_hash,
        resolved_conflict_fields: resolvedConflictFields,
      });
      const [srcRes, verRes] = await Promise.all([
        listDocumentSources(accessToken.trim(), selectedDoc.id),
        listDocumentVersions(accessToken.trim(), selectedDoc.id),
      ]);
      applyDocumentState(updated, srcRes.items, verRes.items);
      setDocuments((prev) =>
        prev.map((item) =>
          item.id === updated.id
            ? {
                ...item,
                title: updated.title,
                status: updated.status,
                current_version_id: updated.current_version_id,
                approved_version_id: updated.approved_version_id,
                updated_at: updated.updated_at,
              }
            : item,
        ),
      );
      setStatusMessage(
        `Berhasil menyimpan Versi #${updated.current_version?.version_number ?? "-"}.`,
      );
    } catch (error) {
      setErrorMessage(
        error instanceof ApiClientError ? error.message : "Gagal menyimpan versi baru dokumen.",
      );
    } finally {
      setSaving(false);
    }
  }

  async function handleApproveDocument() {
    if (!accessToken.trim() || !selectedDoc || !persistedVersion) {
      return;
    }
    setErrorMessage(null);
    setStatusMessage(null);
    setSaving(true);
    try {
      const approved = await approveDocument(accessToken.trim(), selectedDoc.id, {
        version_id: persistedVersion.id,
        content_hash: persistedVersion.content_hash,
      });
      const [srcRes, verRes] = await Promise.all([
        listDocumentSources(accessToken.trim(), selectedDoc.id),
        listDocumentVersions(accessToken.trim(), selectedDoc.id),
      ]);
      applyDocumentState(approved, srcRes.items, verRes.items);
      setDocuments((prev) =>
        prev.map((item) =>
          item.id === approved.id
            ? {
                ...item,
                status: approved.status,
                approved_version_id: approved.approved_version_id,
                updated_at: approved.updated_at,
              }
            : item,
        ),
      );
      setStatusMessage(
        `Dokumen Versi #${approved.current_version?.version_number ?? "-"} telah disetujui.`,
      );
    } catch (error) {
      setErrorMessage(
        error instanceof ApiClientError ? error.message : "Gagal menyetujui dokumen.",
      );
    } finally {
      setSaving(false);
    }
  }

  async function handleApplyTemplateSelection() {
    if (!accessToken.trim() || !selectedDoc || !selectedTemplateVersionId) {
      return;
    }
    setErrorMessage(null);
    setStatusMessage(null);
    setSaving(true);
    try {
      const updated = await updateDocument(accessToken.trim(), selectedDoc.id, {
        selected_template_version_id: selectedTemplateVersionId,
      });
      const [srcRes, verRes] = await Promise.all([
        listDocumentSources(accessToken.trim(), selectedDoc.id),
        listDocumentVersions(accessToken.trim(), selectedDoc.id),
      ]);
      applyDocumentState(updated, srcRes.items, verRes.items);
      setDocuments((prev) =>
        prev.map((item) =>
          item.id === updated.id
            ? {
                ...item,
                status: updated.status,
                selected_template_version_id: updated.selected_template_version_id,
                approved_version_id: updated.approved_version_id,
                updated_at: updated.updated_at,
              }
            : item,
        ),
      );
      setStatusMessage(
        updated.status === "approved"
          ? "Templat dokumen diperbarui. Persetujuan konten tetap aktif; klik Generate DOCX untuk merender ulang."
          : "Templat dokumen berhasil dipilih.",
      );
    } catch (error) {
      setErrorMessage(
        error instanceof ApiClientError ? error.message : "Gagal mengubah templat dokumen.",
      );
    } finally {
      setSaving(false);
    }
  }

  async function handleGenerateDocx() {
    if (!accessToken.trim() || !selectedDoc) {
      return;
    }
    setErrorMessage(null);
    setStatusMessage(null);
    setRenderBusy(true);
    try {
      const gen = await generateDocument(accessToken.trim(), selectedDoc.id);
      await loadDocumentBundle(accessToken.trim(), selectedDoc.id);
      setDocuments((prev) =>
        prev.map((item) =>
          item.id === selectedDoc.id ? { ...item, status: gen.document_status } : item,
        ),
      );
      if (gen.document_status === "completed") {
        setStatusMessage("Render DOCX selesai. Berkas siap diunduh tanpa biaya kredit AI tambahan.");
      } else if (gen.document_status === "failed") {
        setErrorMessage(gen.job.safe_error_message ?? "Rendering DOCX gagal.");
      } else {
        setStatusMessage("Permintaan render DOCX dikirim dan sedang diproses.");
      }
    } catch (error) {
      setErrorMessage(
        error instanceof ApiClientError ? error.message : "Gagal memulai render DOCX.",
      );
    } finally {
      setRenderBusy(false);
    }
  }

  async function handleRetryProcessing() {
    if (!accessToken.trim() || !selectedDoc) {
      return;
    }
    setErrorMessage(null);
    setStatusMessage(null);
    setRenderBusy(true);
    try {
      const processed = await processDocument(accessToken.trim(), selectedDoc.id);
      await loadDocumentBundle(accessToken.trim(), selectedDoc.id);
      setDocuments((prev) =>
        prev.map((item) =>
          item.id === selectedDoc.id ? { ...item, status: processed.document.status } : item,
        ),
      );
      setStatusMessage("Pemrosesan ulang AI telah dijadwalkan.");
    } catch (error) {
      setErrorMessage(
        error instanceof ApiClientError ? error.message : "Gagal menjadwalkan proses ulang dokumen.",
      );
    } finally {
      setRenderBusy(false);
    }
  }

  async function handleDownloadDocx() {
    if (!accessToken.trim() || !selectedDoc) {
      return;
    }
    setErrorMessage(null);
    setStatusMessage(null);
    setDownloadBusy(true);
    try {
      const dl = await getDocumentDownloadUrl(accessToken.trim(), selectedDoc.id);
      setLastDownloadUrl(dl.download_url);
      if (typeof document !== "undefined") {
        const anchor = document.createElement("a");
        anchor.href = dl.download_url;
        anchor.download = dl.artifact.filename;
        anchor.rel = "noopener noreferrer";
        document.body.appendChild(anchor);
        anchor.click();
        anchor.remove();
      }
      setStatusMessage(`Tautan unduhan diterbitkan untuk ${dl.artifact.filename}.`);
    } catch (error) {
      setErrorMessage(
        error instanceof ApiClientError ? error.message : "Gagal mengambil tautan unduhan DOCX.",
      );
    } finally {
      setDownloadBusy(false);
    }
  }

  function handleLoadHistoricalVersion(version: DocumentVersionData) {
    setEditorDraft(normalizeDraftForEditor(version.structured_content));
    setConflictResolutions({});
    setLoadedHistoricalVersionNumber(version.version_number);
    setConfirmApproveOpen(false);
    setStatusMessage(
      `Versi #${version.version_number} dimuat ke editor lokal. Klik "Simpan Versi Baru" untuk menyimpannya sebagai versi terbaru.`,
    );
  }

  function handleScalarInput(fieldPath: string, value: string) {
    if (!editorDraft) {
      return;
    }
    const nextDraft = setScalarFieldValue(editorDraft, fieldPath, value);
    setEditorDraft(nextDraft);
    const hasConflict = nextDraft.conflicts.some((c) => c.field_path === fieldPath);
    if (hasConflict) {
      setConflictResolutions((prev) => {
        const next = { ...prev };
        if (value.trim()) {
          next[fieldPath] = "manual";
        } else {
          delete next[fieldPath];
        }
        return next;
      });
    }
  }

  function handleSelectConflictCandidate(fieldPath: string, value: string) {
    if (!editorDraft) {
      return;
    }
    setEditorDraft(setScalarFieldValue(editorDraft, fieldPath, value));
    setConflictResolutions((prev) => ({ ...prev, [fieldPath]: "candidate" }));
  }

  function handleConfirmCurrentConflict(fieldPath: string) {
    setConflictResolutions((prev) => ({ ...prev, [fieldPath]: "confirmed_current" }));
  }

  function handleUndoConflictResolution(fieldPath: string) {
    setConflictResolutions((prev) => {
      const next = { ...prev };
      delete next[fieldPath];
      return next;
    });
  }

  function handleInspectField(fieldPath: string, sourceId?: string | null) {
    setFocusedFieldPath(fieldPath);
    if (sourceId) {
      setHighlightedSourceId(sourceId);
    }
    setInspectorTab("sources");
  }

  const canEditAndApprove = computeCanEditDocument(activeWorkspace, selectedDoc, currentUserId);
  const isDocumentLocked = Boolean(
    selectedDoc &&
      (selectedDoc.status === "processing" ||
        selectedDoc.status === "rendering" ||
        selectedDoc.status === "archived"),
  );
  const readOnly = !canEditAndApprove || isDocumentLocked;

  const liveReadiness =
    isDirty || !selectedDoc?.review_readiness
      ? evaluateClientReviewReadiness(editorDraft, resolvedConflictFields)
      : selectedDoc.review_readiness;

  const canApprove = Boolean(
    canEditAndApprove &&
      selectedDoc &&
      selectedDoc.status === "review_required" &&
      persistedVersion &&
      !isDirty &&
      liveReadiness.is_ready_for_approval &&
      !saving,
  );

  function getDisplayFieldStatus(fieldPath: string): ReviewFieldStatus {
    if (!editorDraft) {
      return "missing";
    }
    if (editorDraft.conflicts.some((c) => c.field_path === fieldPath)) {
      return conflictResolutions[fieldPath] ? "user_provided" : "conflicting";
    }
    const persistedStatus = editorDraft.field_statuses[fieldPath];
    if (persistedDraft) {
      const curVal = getScalarFieldValue(editorDraft, fieldPath).trim();
      const prevVal = getScalarFieldValue(persistedDraft, fieldPath).trim();
      if (curVal !== prevVal) {
        return curVal ? "user_provided" : "missing";
      }
    }
    if (persistedStatus) {
      return persistedStatus;
    }
    return getScalarFieldValue(editorDraft, fieldPath).trim() ? "user_provided" : "missing";
  }

  function getListFieldStatus(
    fieldPath: "attendees" | "absentees" | "agenda_items",
    items: string[],
  ): ReviewFieldStatus {
    if (!editorDraft) {
      return "missing";
    }
    if (items.filter((x) => x.trim()).length === 0) {
      return "missing";
    }
    if (persistedDraft) {
      const prev = persistedDraft[fieldPath];
      if (JSON.stringify(items) !== JSON.stringify(prev)) {
        return "user_provided";
      }
    }
    return editorDraft.field_statuses[fieldPath] ?? "user_provided";
  }

  const docBadge = selectedDoc ? DOC_STATUS_BADGES[selectedDoc.status] : null;
  const selectableTemplates = workspaceTemplates.filter(
    (tpl) => tpl.status !== "archived" && tpl.published_version !== null,
  );
  const hasSelectableSelectedTemplate = Boolean(
    selectedTemplateVersionId &&
      selectableTemplates.some((tpl) => tpl.published_version?.id === selectedTemplateVersionId),
  );
  const historicalSelectedTemplate = selectedTemplateVersionId
    ? workspaceTemplates.find(
        (tpl) =>
          tpl.published_version?.id === selectedTemplateVersionId ||
          tpl.latest_version?.id === selectedTemplateVersionId,
      )
    : undefined;
  const hasIntactApproval = Boolean(
    selectedDoc &&
      selectedDoc.approved_version_id &&
      selectedDoc.approved_version_id === selectedDoc.current_version_id &&
      selectedDoc.current_version?.approval_status === "approved",
  );
  const canGenerateDocx = Boolean(
    canEditAndApprove &&
      selectedDoc &&
      hasIntactApproval &&
      !isDirty &&
      !isDocumentLocked &&
      !saving &&
      !renderBusy,
  );
  const eligibleArtifact = selectedDoc?.latest_artifact ?? null;
  const latestRenderJob = selectedDoc?.jobs.find((job) => job.job_type === "docx_render") ?? null;
  const latestProcessingJob =
    selectedDoc?.jobs.find(
      (job) => job.job_type === "ai_generation" || job.job_type === "normalize",
    ) ?? null;

  const filteredDocuments = documents.filter((doc) => {
    const matchesSearch = doc.title.toLowerCase().includes(searchQuery.trim().toLowerCase());
    if (!matchesSearch) return false;
    if (statusFilter === "all") return true;
    if (statusFilter === "processing") {
      return doc.status === "processing" || doc.status === "rendering";
    }
    if (statusFilter === "review") {
      return doc.status === "review_required";
    }
    return doc.status === statusFilter;
  });
  const docPageSize = 8;
  const docMaxPage = Math.max(1, Math.ceil(filteredDocuments.length / docPageSize));
  const pagedDocuments = filteredDocuments.slice(
    (docPage - 1) * docPageSize,
    docPage * docPageSize,
  );

  return (
    <AppShell
      title="Dokumen Notulen"
      description="Buat draf notulen rapat, tambahkan sumber resmi, tinjau draf, setujui, dan unduh berkas DOCX."
      actions={
        <button
          type="button"
          disabled={!activeWorkspace || loading}
          onClick={() => setShowCreatePanel((prev) => !prev)}
          className="rounded-lg bg-slate-900 px-4 py-2 text-sm font-medium text-white hover:bg-slate-800 disabled:opacity-50"
        >
          {showCreatePanel ? "Tutup Form Buat" : "+ Buat Dokumen Baru"}
        </button>
      }
    >
      <div className="flex flex-col gap-5">
        {errorMessage ? (
          <div
            role="alert"
            className="rounded-xl border border-rose-200 bg-rose-50 px-4 py-3 text-sm text-rose-800"
          >
            {errorMessage}
          </div>
        ) : null}

        {statusMessage ? (
          <div
            role="status"
            className="rounded-xl border border-emerald-200 bg-emerald-50 px-4 py-3 text-sm text-emerald-800"
          >
            {statusMessage}
          </div>
        ) : null}

        {showCreatePanel && activeWorkspace ? (
          <CreateDocumentPanel
            accessToken={accessToken}
            workspaceId={activeWorkspace.id}
            templates={workspaceTemplates}
            disabled={loading}
            onCreated={handleDocumentCreated}
            onCancel={() => setShowCreatePanel(false)}
          />
        ) : null}

        <section className="rounded-xl border border-slate-200 bg-white p-4 shadow-sm">
          <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
            <div>
              <h2 className="text-sm font-semibold text-slate-900">
                Dokumen Workspace ({filteredDocuments.length})
              </h2>
              {activeWorkspace ? (
                <span className="text-xs text-slate-500">
                  Peran Anda: <strong className="font-mono">{activeWorkspace.my_role}</strong>
                </span>
              ) : null}
            </div>
            <div className="flex flex-wrap items-center gap-2">
              <input
                type="search"
                aria-label="Cari dokumen"
                value={searchQuery}
                onChange={(event) => {
                  setSearchQuery(event.target.value);
                  setDocPage(1);
                }}
                placeholder="Cari judul dokumen..."
                className="rounded-lg border border-slate-300 px-3 py-1.5 text-xs text-slate-900"
              />
              <select
                aria-label="Filter status dokumen"
                value={statusFilter}
                onChange={(event) => {
                  setStatusFilter(event.target.value);
                  setDocPage(1);
                }}
                className="rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs text-slate-900"
              >
                <option value="all">Semua Status</option>
                <option value="draft">Draf</option>
                <option value="processing">Dalam Proses</option>
                <option value="review">Perlu Ditinjau</option>
                <option value="approved">Disetujui</option>
                <option value="completed">Selesai</option>
                <option value="failed">Gagal</option>
              </select>
            </div>
          </div>

          {loading && documents.length === 0 ? (
            <p className="mt-3 text-xs text-slate-500">Memuat daftar dokumen...</p>
          ) : pagedDocuments.length === 0 ? (
            <div className="mt-3 flex flex-wrap items-center justify-between gap-2 rounded-lg border border-dashed border-slate-200 px-4 py-3 text-xs text-slate-600">
              <span>Belum ada dokumen yang sesuai pada workspace ini.</span>
              <button
                type="button"
                onClick={() => setShowCreatePanel(true)}
                className="rounded-lg bg-slate-900 px-3 py-1.5 font-medium text-white hover:bg-slate-800"
              >
                Buat Dokumen Pertama
              </button>
            </div>
          ) : (
            <div className="mt-3 flex flex-wrap gap-2">
              {pagedDocuments.map((doc) => {
                const isSelected = selectedDoc?.id === doc.id;
                const badge = DOC_STATUS_BADGES[doc.status] ?? {
                  label: doc.status,
                  className: "bg-slate-100 text-slate-700",
                };
                return (
                  <button
                    key={doc.id}
                    type="button"
                    onClick={() => handleSelectDocument(doc.id)}
                    className={`flex items-center gap-2 rounded-lg border px-3 py-1.5 text-left text-xs ${
                      isSelected
                        ? "border-slate-900 bg-slate-900 text-white"
                        : "border-slate-200 bg-white text-slate-800 hover:bg-slate-50"
                    }`}
                  >
                    <span className="font-medium">{doc.title}</span>
                    <span
                      className={`rounded px-1.5 py-0.5 text-[10px] font-semibold ${
                        isSelected ? "bg-white/20 text-white" : badge.className
                      }`}
                    >
                      {badge.label}
                    </span>
                  </button>
                );
              })}
            </div>
          )}

          {docMaxPage > 1 && (
            <div className="mt-3 flex items-center justify-between border-t border-slate-100 pt-2.5 text-xs text-slate-600">
              <span>
                Halaman {docPage} dari {docMaxPage}
              </span>
              <div className="flex gap-2">
                <button
                  type="button"
                  disabled={docPage <= 1}
                  onClick={() => setDocPage((prev) => Math.max(1, prev - 1))}
                  className="rounded border border-slate-300 px-2.5 py-1 hover:bg-slate-50 disabled:opacity-50"
                >
                  Sebelumnya
                </button>
                <button
                  type="button"
                  disabled={docPage >= docMaxPage}
                  onClick={() => setDocPage((prev) => prev + 1)}
                  className="rounded border border-slate-300 px-2.5 py-1 hover:bg-slate-50 disabled:opacity-50"
                >
                  Berikutnya
                </button>
              </div>
            </div>
          )}

          {pendingSwitchDocId ? (
            <div className="mt-3 flex flex-wrap items-center justify-between gap-2 rounded border border-amber-300 bg-amber-50 px-3 py-2 text-xs text-amber-900">
              <span>
                Anda memiliki perubahan yang belum disimpan. Pindah dokumen akan membuang perubahan
                lokal tersebut.
              </span>
              <div className="flex gap-2">
                <button
                  type="button"
                  onClick={() => setPendingSwitchDocId(null)}
                  className="rounded border border-slate-300 bg-white px-2.5 py-1 font-medium text-slate-700"
                >
                  Tetap di Dokumen Ini
                </button>
                <button
                  type="button"
                  onClick={() => handleSelectDocument(pendingSwitchDocId, true)}
                  className="rounded bg-amber-900 px-2.5 py-1 font-medium text-white"
                >
                  Buang Perubahan &amp; Pindah
                </button>
              </div>
            </div>
          ) : null}
        </section>

      {selectedDoc ? (
        <>
          <section className="rounded-lg border border-slate-200 bg-white p-5 shadow-sm">
            <div className="flex flex-wrap items-start justify-between gap-4">
              <div className="space-y-1">
                <div className="flex flex-wrap items-center gap-2">
                  <h2 className="text-xl font-semibold text-slate-900">{selectedDoc.title}</h2>
                  {docBadge ? (
                    <span
                      data-testid="document-status-badge"
                      className={`rounded px-2 py-0.5 text-xs font-semibold ${docBadge.className}`}
                    >
                      {docBadge.label}
                    </span>
                  ) : null}
                  {persistedVersion ? (
                    <span className="rounded bg-slate-100 px-2 py-0.5 font-mono text-xs text-slate-700">
                      Versi #{persistedVersion.version_number}
                    </span>
                  ) : null}
                  {isDirty ? (
                    <span
                      data-testid="unsaved-indicator"
                      className="rounded border border-amber-300 bg-amber-50 px-2 py-0.5 text-xs font-semibold text-amber-900"
                    >
                      Perubahan belum disimpan
                    </span>
                  ) : null}
                </div>
                {loadedHistoricalVersionNumber !== null ? (
                  <p className="text-xs font-medium text-indigo-800">
                    Memuat pratinjau dari Versi #{loadedHistoricalVersionNumber} ke editor lokal.
                    Klik &quot;Simpan Versi Baru&quot; untuk menjadikannya versi terbaru.
                  </p>
                ) : null}
                {selectedDoc.status === "approved" && persistedVersion?.approved_at ? (
                  <p className="text-xs text-emerald-800">
                    Disetujui pada {new Date(persistedVersion.approved_at).toLocaleString("id-ID")}{" "}
                    (Hash: <span className="font-mono">{persistedVersion.content_hash.slice(0, 12)}…</span>)
                  </p>
                ) : null}
              </div>

              <div className="flex flex-wrap items-center gap-2">
                {!readOnly ? (
                  <>
                    <button
                      type="button"
                      disabled={!isDirty || saving}
                      onClick={handleResetChanges}
                      className="rounded-md border border-slate-300 px-3 py-1.5 text-sm font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-50"
                    >
                      Reset Perubahan
                    </button>
                    <button
                      type="button"
                      disabled={!isDirty || saving || !editorDraft}
                      onClick={handleSaveNewVersion}
                      className="rounded-md bg-slate-900 px-3.5 py-1.5 text-sm font-medium text-white hover:bg-slate-800 disabled:opacity-50"
                    >
                      {saving ? "Menyimpan..." : "Simpan Versi Baru"}
                    </button>
                    <button
                      type="button"
                      disabled={!canApprove}
                      onClick={() => setConfirmApproveOpen(true)}
                      className="rounded-md bg-emerald-700 px-3.5 py-1.5 text-sm font-medium text-white hover:bg-emerald-600 disabled:opacity-50"
                    >
                      Setujui Dokumen
                    </button>
                    {(selectedDoc.status === "draft" || selectedDoc.status === "failed") && (
                      <button
                        type="button"
                        disabled={deleteBusy || saving}
                        onClick={() => void handleDeleteSelectedDocument()}
                        className="rounded-md border border-rose-300 px-3 py-1.5 text-sm font-medium text-rose-700 hover:bg-rose-50 disabled:opacity-50"
                      >
                        {deleteBusy ? "Menghapus..." : "Hapus Dokumen"}
                      </button>
                    )}
                  </>
                ) : null}
              </div>
            </div>

            {selectedDoc ? (
              <div
                data-testid="docx-export-panel"
                className="mt-4 rounded-md border border-slate-200 bg-slate-50 p-4 text-sm"
              >
                <div className="flex flex-wrap items-end justify-between gap-4">
                  <div className="flex flex-wrap items-end gap-2">
                    <label className="flex flex-col gap-1 text-xs font-medium text-slate-700">
                      Templat DOCX Terpilih
                      <select
                        aria-label="Pilih templat DOCX dokumen"
                        disabled={readOnly || saving || selectableTemplates.length === 0}
                        value={selectedTemplateVersionId}
                        onChange={(event) => setSelectedTemplateVersionId(event.target.value)}
                        className="rounded-md border border-slate-300 bg-white px-3 py-1.5 text-sm text-slate-900 disabled:bg-slate-100"
                      >
                        <option value="">-- Bawaan Otomatis (Notulen Rapat Resmi v1) --</option>
                        {selectableTemplates.map((tpl) => {
                          const ver = tpl.published_version;
                          if (!ver) return null;
                          return (
                            <option key={ver.id} value={ver.id}>
                              {tpl.name} (v{ver.version_number}
                              {tpl.is_builtin ? " · Bawaan" : ""})
                            </option>
                          );
                        })}
                        {selectedTemplateVersionId && !hasSelectableSelectedTemplate && (
                          <option value={selectedTemplateVersionId}>
                            {historicalSelectedTemplate
                              ? `${historicalSelectedTemplate.name} (Historis/Diarsipkan)`
                              : `Templat Terpilih (${selectedTemplateVersionId.slice(0, 8)}… · Historis/Diarsipkan)`}
                          </option>
                        )}
                      </select>
                    </label>
                    {canEditAndApprove && (
                      <button
                        type="button"
                        disabled={
                          readOnly ||
                          saving ||
                          !selectedTemplateVersionId ||
                          selectedTemplateVersionId === (selectedDoc.selected_template_version_id ?? "")
                        }
                        onClick={() => void handleApplyTemplateSelection()}
                        className="rounded-md border border-slate-300 bg-white px-3 py-1.5 text-xs font-medium text-slate-800 hover:bg-slate-100 disabled:opacity-50"
                      >
                        Terapkan Templat
                      </button>
                    )}
                  </div>

                  <div className="flex flex-wrap items-center gap-2">
                    <button
                      type="button"
                      disabled={!canGenerateDocx}
                      onClick={() => void handleGenerateDocx()}
                      className="rounded-md bg-indigo-600 px-3.5 py-1.5 text-sm font-medium text-white hover:bg-indigo-500 disabled:opacity-50"
                    >
                      {renderBusy ? "Merender..." : "Generate DOCX"}
                    </button>
                    {(selectedDoc.status === "rendering" ||
                      selectedDoc.status === "processing" ||
                      latestRenderJob?.status === "queued" ||
                      latestRenderJob?.status === "running") && (
                      <button
                        type="button"
                        disabled={renderBusy}
                        onClick={() => void handleRefreshRenderStatus()}
                        className="rounded-md border border-indigo-300 bg-white px-3 py-1.5 text-xs font-medium text-indigo-800 hover:bg-indigo-50 disabled:opacity-50"
                      >
                        Muat Ulang Status
                      </button>
                    )}
                    <button
                      type="button"
                      disabled={eligibleArtifact === null || downloadBusy}
                      onClick={() => void handleDownloadDocx()}
                      className="rounded-md bg-slate-900 px-3.5 py-1.5 text-sm font-medium text-white hover:bg-slate-800 disabled:opacity-50"
                    >
                      {downloadBusy ? "Menyiapkan..." : "Unduh DOCX"}
                    </button>
                  </div>
                </div>

                {selectedDoc.status === "completed" &&
                  selectedTemplateVersionId &&
                  selectedTemplateVersionId !== (selectedDoc.selected_template_version_id ?? "") && (
                    <p className="mt-2 text-xs text-amber-800">
                      Mengubah templat akan mempertahankan persetujuan konten namun menonaktifkan
                      unduhan lama hingga Generate DOCX dijalankan ulang.
                    </p>
                  )}

                {eligibleArtifact ? (
                  <p className="mt-2 text-xs text-emerald-800">
                    Artefak siap diunduh: <strong>{eligibleArtifact.filename}</strong> (
                    {Math.max(1, Math.round(eligibleArtifact.size_bytes / 1024))} KB · SHA-256{" "}
                    <code className="font-mono">{eligibleArtifact.content_hash.slice(0, 12)}</code>)
                  </p>
                ) : (
                  <p className="mt-2 text-xs text-slate-600">
                    {!hasIntactApproval
                      ? "Setujui versi dokumen terlebih dahulu sebelum menjalankan Generate DOCX."
                      : "Belum ada artefak DOCX yang cocok dengan versi disetujui & templat saat ini."}
                  </p>
                )}

                {latestRenderJob && (
                  <p className="mt-1 text-xs text-slate-600" data-testid="render-job-status-line">
                    Status render terakhir: <strong>{latestRenderJob.status}</strong>{" "}
                    <span>
                      (Percobaan {Math.max(1, latestRenderJob.attempt_count)}/
                      {latestRenderJob.max_attempts ?? 3})
                    </span>
                    {latestRenderJob.status === "queued" && latestRenderJob.next_retry_at
                      ? ` · Dijadwalkan ulang pukul ${new Date(
                          latestRenderJob.next_retry_at,
                        ).toLocaleTimeString("id-ID")}`
                      : ""}
                    {latestRenderJob.status === "failed" && latestRenderJob.safe_error_message
                      ? ` — ${latestRenderJob.safe_error_message} (coba ulang tanpa biaya kredit AI tambahan)`
                      : ""}
                  </p>
                )}

                {latestProcessingJob &&
                  (selectedDoc.status === "processing" ||
                    selectedDoc.status === "failed" ||
                    Boolean(latestProcessingJob.next_retry_at)) && (
                    <div
                      data-testid="processing-job-reliability-panel"
                      className="mt-3 flex flex-wrap items-center justify-between gap-2 rounded border border-slate-200 bg-white px-3 py-2 text-xs text-slate-700"
                    >
                      <div>
                        <span>
                          Status pemrosesan AI (<strong>{latestProcessingJob.job_type}</strong>):{" "}
                          <strong>{latestProcessingJob.status}</strong> · Percobaan{" "}
                          {Math.max(1, latestProcessingJob.attempt_count)}/
                          {latestProcessingJob.max_attempts ?? 3}
                        </span>
                        {latestProcessingJob.status === "queued" &&
                        latestProcessingJob.next_retry_at ? (
                          <span className="ml-1 text-amber-800">
                            · Dijadwalkan ulang pukul{" "}
                            {new Date(latestProcessingJob.next_retry_at).toLocaleTimeString(
                              "id-ID",
                            )}
                          </span>
                        ) : null}
                        {latestProcessingJob.safe_error_message ? (
                          <p className="mt-0.5 text-red-700">
                            {latestProcessingJob.safe_error_message}
                          </p>
                        ) : null}
                      </div>
                      {selectedDoc.status === "failed" &&
                      !hasIntactApproval &&
                      canEditAndApprove ? (
                        <button
                          type="button"
                          disabled={renderBusy}
                          onClick={() => void handleRetryProcessing()}
                          className="rounded-md bg-slate-900 px-3 py-1.5 text-xs font-medium text-white hover:bg-slate-800 disabled:opacity-50"
                        >
                          {renderBusy ? "Memproses..." : "Coba Proses Ulang"}
                        </button>
                      ) : null}
                    </div>
                  )}

                {lastDownloadUrl && (
                  <p className="mt-1 text-xs">
                    <a
                      href={lastDownloadUrl}
                      rel="noopener noreferrer"
                      className="font-medium text-indigo-700 underline"
                    >
                      Klik di sini jika unduhan otomatis tidak dimulai
                    </a>
                  </p>
                )}
              </div>
            ) : null}

            {confirmApproveOpen && persistedVersion ? (
              <div
                data-testid="approve-confirmation-panel"
                className="mt-4 rounded-md border border-emerald-300 bg-emerald-50 p-4 text-sm text-emerald-950"
              >
                <p className="font-semibold">Konfirmasi Persetujuan Dokumen</p>
                <p className="mt-1 text-xs">
                  Anda akan menyetujui <strong>Versi #{persistedVersion.version_number}</strong>{" "}
                  (Hash konten:{" "}
                  <code className="font-mono">{persistedVersion.content_hash}</code>). Pastikan
                  seluruh data rapat, peserta, keputusan, dan tindak lanjut telah diperiksa.
                </p>
                <div className="mt-3 flex flex-wrap gap-2">
                  <button
                    type="button"
                    disabled={saving}
                    onClick={handleApproveDocument}
                    className="rounded-md bg-emerald-700 px-3.5 py-1.5 text-xs font-semibold text-white hover:bg-emerald-600 disabled:opacity-60"
                  >
                    Konfirmasi &amp; Setujui Dokumen
                  </button>
                  <button
                    type="button"
                    disabled={saving}
                    onClick={() => setConfirmApproveOpen(false)}
                    className="rounded-md border border-slate-300 bg-white px-3 py-1.5 text-xs font-medium text-slate-700"
                  >
                    Batal
                  </button>
                </div>
              </div>
            ) : null}

            <div className="mt-4 space-y-2">
              <div className="rounded-md border border-slate-200 bg-slate-50 px-3.5 py-2.5 text-xs text-slate-700">
                <strong>Perhatian Peninjau:</strong> Status &quot;Didukung Sumber&quot; hanya
                menandakan adanya kutipan teks pada dokumen sumber, bukan jaminan kebenaran faktual.
                Anda wajib memeriksa dan memvalidasi seluruh isi sebelum menyetujui dokumen.
              </div>

              {!canEditAndApprove ? (
                <div
                  data-testid="readonly-banner"
                  className="rounded-md border border-amber-200 bg-amber-50 px-3.5 py-2.5 text-xs text-amber-900"
                >
                  <strong>Mode Baca-Saja:</strong> Anda tidak memiliki izin menyunting atau
                  menyetujui dokumen milik anggota lain ini. Anda tetap dapat meninjau isi draf,
                  kutipan sumber, dan riwayat versi.
                </div>
              ) : null}

              {canEditAndApprove &&
              (selectedDoc.status === "approved" || selectedDoc.status === "completed") ? (
                <div className="rounded-md border border-indigo-200 bg-indigo-50 px-3.5 py-2.5 text-xs text-indigo-900">
                  Dokumen ini sudah berstatus{" "}
                  <strong>{selectedDoc.status === "completed" ? "Selesai" : "Disetujui"}</strong>{" "}
                  (Versi #{persistedVersion?.version_number ?? "-"}). Menyimpan perubahan baru akan
                  menggantikan persetujuan sebelumnya dan mengembalikan dokumen ke status{" "}
                  <strong>Perlu Ditinjau</strong>.
                </div>
              ) : null}

              {liveReadiness.blocking_issues.length > 0 ? (
                <div
                  data-testid="blocking-issues-box"
                  className="rounded-md border border-red-200 bg-red-50 px-3.5 py-2.5 text-xs text-red-800"
                >
                  <p className="font-semibold">
                    Prasyarat Persetujuan Belum Terpenuhi ({liveReadiness.blocking_issues.length}):
                  </p>
                  <ul className="mt-1 list-disc pl-4">
                    {liveReadiness.blocking_issues.map((issue, idx) => (
                      <li key={idx}>{issue}</li>
                    ))}
                  </ul>
                </div>
              ) : (
                <div className="rounded-md border border-emerald-200 bg-emerald-50 px-3.5 py-2 text-xs text-emerald-800">
                  Seluruh prasyarat wajib persetujuan telah terpenuhi.
                  {isDirty ? ' Klik "Simpan Versi Baru" terlebih dahulu sebelum menyetujui.' : ""}
                </div>
              )}

              {liveReadiness.optional_warnings.length > 0 ? (
                <div className="rounded-md border border-slate-200 bg-slate-50 px-3.5 py-2 text-xs text-slate-600">
                  <p className="font-medium text-slate-800">Catatan &amp; Bidang Opsional:</p>
                  <ul className="mt-1 list-disc pl-4">
                    {liveReadiness.optional_warnings.map((warning, idx) => (
                      <li key={idx}>{warning}</li>
                    ))}
                  </ul>
                </div>
              ) : null}
            </div>
          </section>

          {activeWorkspace &&
          (selectedDoc.status === "draft" ||
            selectedDoc.status === "failed" ||
            selectedDoc.status === "processing") ? (
            <DocumentSourcesPanel
              accessToken={accessToken}
              workspaceId={activeWorkspace.id}
              document={selectedDoc}
              sources={sources}
              readOnly={readOnly}
              onUpdated={() => loadDocumentBundle(accessToken, selectedDoc.id)}
              onStatusMessage={(msg) => setStatusMessage(msg || null)}
              onErrorMessage={(msg) => setErrorMessage(msg || null)}
            />
          ) : null}

          {editorDraft ? (
            <div className="grid gap-6 lg:grid-cols-12">
              <div className="space-y-6 lg:col-span-7">
                <section className="rounded-lg border border-slate-200 bg-white p-5 shadow-sm">
                  <h3 className="text-base font-semibold text-slate-900">1. Informasi Rapat</h3>
                  <div className="mt-4 space-y-4">
                    <div>
                      <label htmlFor="doc-container-title" className="block text-xs font-medium text-slate-700">
                        Judul Kontainer Dokumen
                      </label>
                      <input
                        id="doc-container-title"
                        type="text"
                        disabled={readOnly}
                        value={editorTitle}
                        onChange={(event) => setEditorTitle(event.target.value)}
                        className="mt-1 block w-full rounded-md border border-slate-300 px-3 py-1.5 text-sm text-slate-900 disabled:bg-slate-50"
                      />
                    </div>

                    {(
                      [
                        { key: "meeting_title", label: "Judul Rapat", required: true },
                        { key: "meeting_date", label: "Tanggal Rapat", required: true },
                        { key: "meeting_time", label: "Waktu Rapat", required: false },
                        { key: "location", label: "Lokasi", required: false },
                        { key: "organizer", label: "Penyelenggara", required: false },
                        { key: "chairperson", label: "Pimpinan Rapat", required: false },
                      ] as const
                    ).map(({ key, label, required }) => {
                      const val = getScalarFieldValue(editorDraft, key);
                      const status = getDisplayFieldStatus(key);
                      const conflict = editorDraft.conflicts.find((c) => c.field_path === key);
                      const hasProv = editorDraft.provenance.some((p) => p.field_path === key);
                      return (
                        <div key={key}>
                          <div className="flex flex-wrap items-center justify-between gap-2">
                            <label
                              htmlFor={`field-${key}`}
                              className="text-xs font-medium text-slate-700"
                            >
                              {label}{" "}
                              <span className="text-slate-400">
                                ({required ? "Wajib" : "Opsional"})
                              </span>
                            </label>
                            <FieldStatusPill
                              status={status}
                              hasProvenance={hasProv}
                              onInspect={() => handleInspectField(key)}
                            />
                          </div>
                          <input
                            id={`field-${key}`}
                            type="text"
                            disabled={readOnly}
                            value={val}
                            onChange={(event) => handleScalarInput(key, event.target.value)}
                            className="mt-1 block w-full rounded-md border border-slate-300 px-3 py-1.5 text-sm text-slate-900 disabled:bg-slate-50"
                          />
                          {conflict ? (
                            <ConflictResolutionCard
                              conflict={conflict}
                              currentValue={val}
                              provenance={editorDraft.provenance}
                              sources={sources}
                              resolutionMode={conflictResolutions[key]}
                              readOnly={readOnly}
                              onSelectCandidate={handleSelectConflictCandidate}
                              onConfirmCurrent={handleConfirmCurrentConflict}
                              onUndoResolution={handleUndoConflictResolution}
                              onInspectSource={(sourceId, fp) => handleInspectField(fp, sourceId)}
                            />
                          ) : null}
                        </div>
                      );
                    })}
                  </div>
                </section>

                <section className="rounded-lg border border-slate-200 bg-white p-5 shadow-sm">
                  <h3 className="text-base font-semibold text-slate-900">
                    2. Kehadiran &amp; Agenda Rapat
                  </h3>
                  <div className="mt-4 space-y-5">
                    {(
                      [
                        { key: "attendees", label: "Daftar Hadir", required: true },
                        { key: "absentees", label: "Tidak Hadir", required: false },
                        { key: "agenda_items", label: "Agenda Rapat", required: true },
                      ] as const
                    ).map(({ key, label, required }) => {
                      const list = editorDraft[key];
                      const status = getListFieldStatus(key, list);
                      const hasProv = editorDraft.provenance.some((p) => p.field_path === key);
                      return (
                        <div key={key} className="border-b border-slate-100 pb-4 last:border-b-0">
                          <div className="flex flex-wrap items-center justify-between gap-2">
                            <span className="text-xs font-medium text-slate-700">
                              {label}{" "}
                              <span className="text-slate-400">
                                ({required ? "Wajib min. 1" : "Opsional"})
                              </span>
                            </span>
                            <FieldStatusPill
                              status={status}
                              hasProvenance={hasProv}
                              onInspect={() => handleInspectField(key)}
                            />
                          </div>
                          <ul className="mt-2 space-y-2">
                            {list.map((entry, idx) => (
                              <li key={`${key}-${idx}`} className="flex items-center gap-2">
                                <input
                                  type="text"
                                  aria-label={`${label} ${idx + 1}`}
                                  disabled={readOnly}
                                  value={entry}
                                  onChange={(event) => {
                                    const updated = [...list];
                                    updated[idx] = event.target.value;
                                    setEditorDraft({ ...editorDraft, [key]: updated });
                                  }}
                                  className="block w-full rounded-md border border-slate-300 px-3 py-1.5 text-sm text-slate-900 disabled:bg-slate-50"
                                />
                                {!readOnly ? (
                                  <button
                                    type="button"
                                    onClick={() => {
                                      const updated = list.filter((_, i) => i !== idx);
                                      setEditorDraft({ ...editorDraft, [key]: updated });
                                    }}
                                    className="rounded border border-slate-300 px-2 py-1 text-xs text-slate-600 hover:bg-slate-50"
                                  >
                                    Hapus
                                  </button>
                                ) : null}
                              </li>
                            ))}
                          </ul>
                          {!readOnly ? (
                            <button
                              type="button"
                              onClick={() =>
                                setEditorDraft({ ...editorDraft, [key]: [...list, ""] })
                              }
                              className="mt-2 rounded border border-slate-300 px-2.5 py-1 text-xs font-medium text-slate-700 hover:bg-slate-50"
                            >
                              + Tambah {label}
                            </button>
                          ) : null}
                        </div>
                      );
                    })}
                  </div>
                </section>

                <section className="rounded-lg border border-slate-200 bg-white p-5 shadow-sm">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <h3 className="text-base font-semibold text-slate-900">
                      3. Ringkasan Pembahasan
                    </h3>
                    <FieldStatusPill
                      status={getDisplayFieldStatus("discussion_summary")}
                      hasProvenance={editorDraft.provenance.some(
                        (p) => p.field_path === "discussion_summary",
                      )}
                      onInspect={() => handleInspectField("discussion_summary")}
                    />
                  </div>
                  <textarea
                    aria-label="Ringkasan Pembahasan"
                    rows={4}
                    disabled={readOnly}
                    value={editorDraft.discussion_summary ?? ""}
                    onChange={(event) =>
                      handleScalarInput("discussion_summary", event.target.value)
                    }
                    className="mt-3 block w-full rounded-md border border-slate-300 px-3 py-2 text-sm text-slate-900 disabled:bg-slate-50"
                  />
                </section>

                <section className="rounded-lg border border-slate-200 bg-white p-5 shadow-sm">
                  <h3 className="text-base font-semibold text-slate-900">
                    4. Pemisahan Keputusan, Usulan, dan Opini
                  </h3>
                  <p className="mt-1 text-xs text-slate-500">
                    Keputusan resmi dipisahkan secara tegas dari usulan maupun opini peserta rapat.
                  </p>

                  {/* Decisions */}
                  <div className="mt-4 border-t border-slate-100 pt-4">
                    <div className="flex items-center justify-between">
                      <h4 className="text-sm font-semibold text-slate-900">
                        Keputusan Rapat (Opsional jika tidak ada ketetapan formal)
                      </h4>
                      {!readOnly ? (
                        <button
                          type="button"
                          onClick={() =>
                            setEditorDraft({
                              ...editorDraft,
                              decisions: [
                                ...editorDraft.decisions,
                                {
                                  decision: "",
                                  origin: "user_provided",
                                  source_id: null,
                                  excerpt: null,
                                },
                              ],
                            })
                          }
                          className="rounded border border-slate-300 px-2.5 py-1 text-xs font-medium text-slate-700 hover:bg-slate-50"
                        >
                          + Tambah Keputusan
                        </button>
                      ) : null}
                    </div>
                    <ul className="mt-2 space-y-2.5">
                      {editorDraft.decisions.map((item, idx) => (
                        <li
                          key={`dec-${idx}`}
                          className="rounded-md border border-slate-200 bg-slate-50/50 p-3"
                        >
                          <div className="flex flex-wrap items-center justify-between gap-2">
                            <FieldStatusPill
                              status={item.origin === "grounded" ? "grounded" : "user_provided"}
                              hasProvenance={Boolean(item.source_id && item.excerpt)}
                              onInspect={() => handleInspectField("decisions", item.source_id)}
                            />
                            {!readOnly ? (
                              <div className="flex gap-1">
                                <button
                                  type="button"
                                  disabled={idx === 0}
                                  onClick={() =>
                                    setEditorDraft({
                                      ...editorDraft,
                                      decisions: moveArrayItem(editorDraft.decisions, idx, -1),
                                    })
                                  }
                                  className="rounded border border-slate-300 bg-white px-2 py-0.5 text-[11px] disabled:opacity-40"
                                >
                                  Naik
                                </button>
                                <button
                                  type="button"
                                  disabled={idx === editorDraft.decisions.length - 1}
                                  onClick={() =>
                                    setEditorDraft({
                                      ...editorDraft,
                                      decisions: moveArrayItem(editorDraft.decisions, idx, 1),
                                    })
                                  }
                                  className="rounded border border-slate-300 bg-white px-2 py-0.5 text-[11px] disabled:opacity-40"
                                >
                                  Turun
                                </button>
                                <button
                                  type="button"
                                  onClick={() =>
                                    setEditorDraft({
                                      ...editorDraft,
                                      decisions: editorDraft.decisions.filter((_, i) => i !== idx),
                                    })
                                  }
                                  className="rounded border border-slate-300 bg-white px-2 py-0.5 text-[11px] text-red-700"
                                >
                                  Hapus
                                </button>
                              </div>
                            ) : null}
                          </div>
                          <input
                            type="text"
                            aria-label={`Keputusan ${idx + 1}`}
                            disabled={readOnly}
                            value={item.decision}
                            onChange={(event) => {
                              const next = [...editorDraft.decisions];
                              next[idx] = {
                                decision: event.target.value,
                                origin: "user_provided",
                                source_id: null,
                                excerpt: null,
                              };
                              setEditorDraft({ ...editorDraft, decisions: next });
                            }}
                            className="mt-2 block w-full rounded border border-slate-300 bg-white px-2.5 py-1.5 text-sm text-slate-900 disabled:bg-slate-50"
                          />
                          {item.excerpt ? (
                            <p className="mt-1.5 text-[11px] text-slate-500">
                              Kutipan: &quot;{item.excerpt}&quot;
                            </p>
                          ) : null}
                        </li>
                      ))}
                    </ul>
                  </div>

                  {/* Proposals */}
                  <div className="mt-4 border-t border-slate-100 pt-4">
                    <div className="flex items-center justify-between">
                      <h4 className="text-sm font-semibold text-slate-900">Usulan / Opsi</h4>
                      {!readOnly ? (
                        <button
                          type="button"
                          onClick={() =>
                            setEditorDraft({
                              ...editorDraft,
                              proposals: [
                                ...editorDraft.proposals,
                                {
                                  proposal: "",
                                  proposer: null,
                                  status: "proposed",
                                  origin: "user_provided",
                                  source_id: null,
                                  excerpt: null,
                                },
                              ],
                            })
                          }
                          className="rounded border border-slate-300 px-2.5 py-1 text-xs font-medium text-slate-700 hover:bg-slate-50"
                        >
                          + Tambah Usulan
                        </button>
                      ) : null}
                    </div>
                    <ul className="mt-2 space-y-2.5">
                      {editorDraft.proposals.map((item, idx) => (
                        <li
                          key={`prop-${idx}`}
                          className="rounded-md border border-slate-200 bg-slate-50/50 p-3"
                        >
                          <div className="flex flex-wrap items-center justify-between gap-2">
                            <FieldStatusPill
                              status={item.origin === "grounded" ? "grounded" : "user_provided"}
                              hasProvenance={Boolean(item.source_id && item.excerpt)}
                              onInspect={() => handleInspectField("proposals", item.source_id)}
                            />
                            {!readOnly ? (
                              <button
                                type="button"
                                onClick={() =>
                                  setEditorDraft({
                                    ...editorDraft,
                                    proposals: editorDraft.proposals.filter((_, i) => i !== idx),
                                  })
                                }
                                className="rounded border border-slate-300 bg-white px-2 py-0.5 text-[11px] text-red-700"
                              >
                                Hapus
                              </button>
                            ) : null}
                          </div>
                          <div className="mt-2 grid gap-2 sm:grid-cols-3">
                            <input
                              type="text"
                              aria-label={`Usulan ${idx + 1}`}
                              disabled={readOnly}
                              value={item.proposal}
                              onChange={(event) => {
                                const next = [...editorDraft.proposals];
                                next[idx] = {
                                  ...item,
                                  proposal: event.target.value,
                                  origin: "user_provided",
                                  source_id: null,
                                  excerpt: null,
                                };
                                setEditorDraft({ ...editorDraft, proposals: next });
                              }}
                              className="rounded border border-slate-300 bg-white px-2.5 py-1.5 text-sm sm:col-span-2 disabled:bg-slate-50"
                            />
                            <div className="flex gap-2">
                              <input
                                type="text"
                                aria-label={`Pengusul ${idx + 1}`}
                                placeholder="Pengusul"
                                disabled={readOnly}
                                value={item.proposer ?? ""}
                                onChange={(event) => {
                                  const next = [...editorDraft.proposals];
                                  next[idx] = {
                                    ...item,
                                    proposer: event.target.value || null,
                                    origin: "user_provided",
                                    source_id: null,
                                    excerpt: null,
                                  };
                                  setEditorDraft({ ...editorDraft, proposals: next });
                                }}
                                className="w-full rounded border border-slate-300 bg-white px-2 py-1.5 text-xs disabled:bg-slate-50"
                              />
                              <select
                                aria-label={`Status Usulan ${idx + 1}`}
                                disabled={readOnly}
                                value={item.status}
                                onChange={(event) => {
                                  const next = [...editorDraft.proposals];
                                  next[idx] = {
                                    ...item,
                                    status:
                                      event.target.value === "deferred" ? "deferred" : "proposed",
                                    origin: "user_provided",
                                    source_id: null,
                                    excerpt: null,
                                  };
                                  setEditorDraft({ ...editorDraft, proposals: next });
                                }}
                                className="rounded border border-slate-300 bg-white px-2 py-1.5 text-xs disabled:bg-slate-50"
                              >
                                <option value="proposed">Diusulkan</option>
                                <option value="deferred">Ditunda</option>
                              </select>
                            </div>
                          </div>
                        </li>
                      ))}
                    </ul>
                  </div>

                  {/* Opinions */}
                  <div className="mt-4 border-t border-slate-100 pt-4">
                    <div className="flex items-center justify-between">
                      <h4 className="text-sm font-semibold text-slate-900">Opini / Pandangan</h4>
                      {!readOnly ? (
                        <button
                          type="button"
                          onClick={() =>
                            setEditorDraft({
                              ...editorDraft,
                              opinions: [
                                ...editorDraft.opinions,
                                {
                                  statement: "",
                                  speaker: null,
                                  origin: "user_provided",
                                  source_id: null,
                                  excerpt: null,
                                },
                              ],
                            })
                          }
                          className="rounded border border-slate-300 px-2.5 py-1 text-xs font-medium text-slate-700 hover:bg-slate-50"
                        >
                          + Tambah Opini
                        </button>
                      ) : null}
                    </div>
                    <ul className="mt-2 space-y-2.5">
                      {editorDraft.opinions.map((item, idx) => (
                        <li
                          key={`op-${idx}`}
                          className="rounded-md border border-slate-200 bg-slate-50/50 p-3"
                        >
                          <div className="flex flex-wrap items-center justify-between gap-2">
                            <FieldStatusPill
                              status={item.origin === "grounded" ? "grounded" : "user_provided"}
                              hasProvenance={Boolean(item.source_id && item.excerpt)}
                              onInspect={() => handleInspectField("opinions", item.source_id)}
                            />
                            {!readOnly ? (
                              <button
                                type="button"
                                onClick={() =>
                                  setEditorDraft({
                                    ...editorDraft,
                                    opinions: editorDraft.opinions.filter((_, i) => i !== idx),
                                  })
                                }
                                className="rounded border border-slate-300 bg-white px-2 py-0.5 text-[11px] text-red-700"
                              >
                                Hapus
                              </button>
                            ) : null}
                          </div>
                          <div className="mt-2 grid gap-2 sm:grid-cols-3">
                            <input
                              type="text"
                              aria-label={`Opini ${idx + 1}`}
                              disabled={readOnly}
                              value={item.statement}
                              onChange={(event) => {
                                const next = [...editorDraft.opinions];
                                next[idx] = {
                                  ...item,
                                  statement: event.target.value,
                                  origin: "user_provided",
                                  source_id: null,
                                  excerpt: null,
                                };
                                setEditorDraft({ ...editorDraft, opinions: next });
                              }}
                              className="rounded border border-slate-300 bg-white px-2.5 py-1.5 text-sm sm:col-span-2 disabled:bg-slate-50"
                            />
                            <input
                              type="text"
                              aria-label={`Pembicara Opini ${idx + 1}`}
                              placeholder="Pembicara"
                              disabled={readOnly}
                              value={item.speaker ?? ""}
                              onChange={(event) => {
                                const next = [...editorDraft.opinions];
                                next[idx] = {
                                  ...item,
                                  speaker: event.target.value || null,
                                  origin: "user_provided",
                                  source_id: null,
                                  excerpt: null,
                                };
                                setEditorDraft({ ...editorDraft, opinions: next });
                              }}
                              className="rounded border border-slate-300 bg-white px-2 py-1.5 text-xs disabled:bg-slate-50"
                            />
                          </div>
                        </li>
                      ))}
                    </ul>
                  </div>
                </section>

                <section className="rounded-lg border border-slate-200 bg-white p-5 shadow-sm">
                  <div className="flex items-center justify-between">
                    <h3 className="text-base font-semibold text-slate-900">5. Tindak Lanjut</h3>
                    {!readOnly ? (
                      <button
                        type="button"
                        onClick={() =>
                          setEditorDraft({
                            ...editorDraft,
                            action_items: [
                              ...editorDraft.action_items,
                              {
                                task: "",
                                assignee: null,
                                due_date: null,
                                origin: "user_provided",
                                source_id: null,
                                excerpt: null,
                              },
                            ],
                          })
                        }
                        className="rounded border border-slate-300 px-2.5 py-1 text-xs font-medium text-slate-700 hover:bg-slate-50"
                      >
                        + Tambah Tindak Lanjut
                      </button>
                    ) : null}
                  </div>
                  <ul className="mt-3 space-y-2.5">
                    {editorDraft.action_items.map((item, idx) => (
                      <li
                        key={`act-${idx}`}
                        className="rounded-md border border-slate-200 bg-slate-50/50 p-3"
                      >
                        <div className="flex flex-wrap items-center justify-between gap-2">
                          <FieldStatusPill
                            status={item.origin === "grounded" ? "grounded" : "user_provided"}
                            hasProvenance={Boolean(item.source_id && item.excerpt)}
                            onInspect={() => handleInspectField("action_items", item.source_id)}
                          />
                          {!readOnly ? (
                            <button
                              type="button"
                              onClick={() =>
                                setEditorDraft({
                                  ...editorDraft,
                                  action_items: editorDraft.action_items.filter((_, i) => i !== idx),
                                })
                              }
                              className="rounded border border-slate-300 bg-white px-2 py-0.5 text-[11px] text-red-700"
                            >
                              Hapus
                            </button>
                          ) : null}
                        </div>
                        <div className="mt-2 grid gap-2 sm:grid-cols-4">
                          <input
                            type="text"
                            aria-label={`Tugas Tindak Lanjut ${idx + 1}`}
                            disabled={readOnly}
                            value={item.task}
                            onChange={(event) => {
                              const next = [...editorDraft.action_items];
                              next[idx] = {
                                ...item,
                                task: event.target.value,
                                origin: "user_provided",
                                source_id: null,
                                excerpt: null,
                              };
                              setEditorDraft({ ...editorDraft, action_items: next });
                            }}
                            className="rounded border border-slate-300 bg-white px-2.5 py-1.5 text-sm sm:col-span-2 disabled:bg-slate-50"
                          />
                          <input
                            type="text"
                            aria-label={`PIC Tindak Lanjut ${idx + 1}`}
                            placeholder="PIC (opsional)"
                            disabled={readOnly}
                            value={item.assignee ?? ""}
                            onChange={(event) => {
                              const next = [...editorDraft.action_items];
                              next[idx] = {
                                ...item,
                                assignee: event.target.value || null,
                                origin: "user_provided",
                                source_id: null,
                                excerpt: null,
                              };
                              setEditorDraft({ ...editorDraft, action_items: next });
                            }}
                            className="rounded border border-slate-300 bg-white px-2 py-1.5 text-xs disabled:bg-slate-50"
                          />
                          <input
                            type="text"
                            aria-label={`Tenggat Tindak Lanjut ${idx + 1}`}
                            placeholder="Tenggat (opsional)"
                            disabled={readOnly}
                            value={item.due_date ?? ""}
                            onChange={(event) => {
                              const next = [...editorDraft.action_items];
                              next[idx] = {
                                ...item,
                                due_date: event.target.value || null,
                                origin: "user_provided",
                                source_id: null,
                                excerpt: null,
                              };
                              setEditorDraft({ ...editorDraft, action_items: next });
                            }}
                            className="rounded border border-slate-300 bg-white px-2 py-1.5 text-xs disabled:bg-slate-50"
                          />
                        </div>
                      </li>
                    ))}
                  </ul>
                </section>
              </div>

              <div className="lg:col-span-5">
                <ReviewInspectorPanel
                  activeTab={inspectorTab}
                  onChangeTab={setInspectorTab}
                  draft={editorDraft}
                  sources={sources}
                  versions={versions}
                  currentVersionId={selectedDoc.current_version_id}
                  approvedVersionId={selectedDoc.approved_version_id}
                  focusedFieldPath={focusedFieldPath}
                  highlightedSourceId={highlightedSourceId}
                  readOnly={!canEditAndApprove}
                  isDocumentLocked={isDocumentLocked}
                  onClearFieldFilter={() => {
                    setFocusedFieldPath(null);
                    setHighlightedSourceId(null);
                  }}
                  onLoadHistoricalVersion={handleLoadHistoricalVersion}
                />
              </div>
            </div>
          ) : (
            <section className="rounded-lg border border-slate-200 bg-white p-6 text-sm text-slate-600 shadow-sm">
              Dokumen ini belum memiliki versi draf terstruktur. Jalankan pemrosesan AI terlebih
              dahulu agar draf Notulen Rapat siap ditinjau.
            </section>
          )}
        </>
      ) : (
        <section className="rounded-xl border border-slate-200 bg-white p-8 text-center text-sm text-slate-600 shadow-sm">
          Pilih atau buat dokumen notulen pada panel di atas untuk mulai menyusun dan meninjau.
        </section>
      )}
      </div>
    </AppShell>
  );
}
