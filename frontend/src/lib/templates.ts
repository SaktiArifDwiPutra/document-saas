import { ApiClientError, parseApiResponse } from "@/lib/auth";
import { getApiBaseUrl } from "@/lib/config";

export type TemplateStatus = "draft" | "active" | "archived";
export type TemplateValidationStatus = "pending" | "valid" | "invalid";

export interface PlaceholderOccurrenceItem {
  part: string;
  location: string;
  table_row_key: string | null;
}

export interface ExtractedPlaceholderItem {
  name: string;
  occurrences: PlaceholderOccurrenceItem[];
  locations: string[];
  required: boolean;
}

export interface PlaceholderSchemaData {
  placeholders: ExtractedPlaceholderItem[];
  unique_count?: number;
  normalized_split_runs?: number;
}

export interface TemplateVersionItem {
  id: string;
  template_id: string;
  version_number: number;
  storage_object_key: string;
  content_hash: string;
  placeholder_schema: PlaceholderSchemaData | Record<string, unknown>;
  mapping: Record<string, string | null>;
  validation_status: TemplateValidationStatus;
  created_at: string;
  published_at: string | null;
  archived_at: string | null;
}

export interface TemplateSummaryItem {
  id: string;
  workspace_id: string | null;
  name: string;
  document_type: string;
  description: string | null;
  is_builtin: boolean;
  status: TemplateStatus;
  created_by_user_id: string | null;
  created_at: string;
  updated_at: string;
  latest_version: TemplateVersionItem | null;
  published_version: TemplateVersionItem | null;
}

export interface TemplateDetailData extends TemplateSummaryItem {
  versions: TemplateVersionItem[];
}

export interface TemplateListData {
  items: TemplateSummaryItem[];
}

export interface DeleteTemplateData {
  template_id: string;
  status: "archived";
}

export interface TemplateUploadIntentData {
  object_key: string;
  upload_url: string;
  method: "PUT";
  required_headers: Record<string, string>;
  expires_at: string;
}

export interface TemplateValidateData {
  valid: boolean;
  content_hash: string;
  placeholder_schema: PlaceholderSchemaData | Record<string, unknown>;
  suggested_mapping: Record<string, string | null>;
  normalized_split_runs: number;
  warnings: string[];
  template_version_id: string | null;
}

export interface MappingTargetOption {
  key: string;
  label: string;
  scope: "scalar_or_block" | "action_item_row";
  description: string;
}

export interface TemplatePlaceholdersData {
  template_id: string;
  template_version_id: string;
  version_number: number;
  validation_status: TemplateValidationStatus;
  published_at: string | null;
  placeholder_schema: PlaceholderSchemaData | Record<string, unknown>;
  mapping: Record<string, string | null>;
  supported_targets: MappingTargetOption[];
}

export interface TemplatePreviewData {
  template_id: string;
  template_version_id: string;
  version_number: number;
  valid: boolean;
  resolved_placeholders: Record<string, string>;
  unmapped_placeholders: string[];
  missing_placeholders: string[];
  missing_source_fields: string[];
  has_action_item_repeating_row: boolean;
  action_item_rows_preview: Record<string, string>[];
  warnings: string[];
}

export const DOCX_MIME_TYPE =
  "application/vnd.openxmlformats-officedocument.wordprocessingml.document";

export async function listWorkspaceTemplates(
  accessToken: string,
  workspaceId: string,
  includeArchived = false,
): Promise<TemplateListData> {
  const qs = includeArchived ? "?include_archived=true" : "";
  const res = await fetch(
    `${getApiBaseUrl()}/workspaces/${encodeURIComponent(workspaceId)}/templates${qs}`,
    {
      method: "GET",
      headers: { Authorization: `Bearer ${accessToken}` },
    },
  );
  return parseApiResponse<TemplateListData>(res);
}

export async function createWorkspaceTemplate(
  accessToken: string,
  workspaceId: string,
  input: {
    name: string;
    document_type?: "meeting_minutes";
    description?: string | null;
  },
): Promise<TemplateSummaryItem> {
  const res = await fetch(
    `${getApiBaseUrl()}/workspaces/${encodeURIComponent(workspaceId)}/templates`,
    {
      method: "POST",
      headers: {
        Authorization: `Bearer ${accessToken}`,
        "Content-Type": "application/json",
      },
      body: JSON.stringify({
        document_type: "meeting_minutes",
        ...input,
      }),
    },
  );
  return parseApiResponse<TemplateSummaryItem>(res);
}

export async function getTemplate(
  accessToken: string,
  templateId: string,
): Promise<TemplateDetailData> {
  const res = await fetch(`${getApiBaseUrl()}/templates/${encodeURIComponent(templateId)}`, {
    method: "GET",
    headers: { Authorization: `Bearer ${accessToken}` },
  });
  return parseApiResponse<TemplateDetailData>(res);
}

export async function updateTemplate(
  accessToken: string,
  templateId: string,
  input: {
    name?: string;
    description?: string | null;
    status?: TemplateStatus;
  },
): Promise<TemplateSummaryItem> {
  const res = await fetch(`${getApiBaseUrl()}/templates/${encodeURIComponent(templateId)}`, {
    method: "PATCH",
    headers: {
      Authorization: `Bearer ${accessToken}`,
      "Content-Type": "application/json",
    },
    body: JSON.stringify(input),
  });
  return parseApiResponse<TemplateSummaryItem>(res);
}

export async function archiveTemplate(
  accessToken: string,
  templateId: string,
): Promise<DeleteTemplateData> {
  const res = await fetch(`${getApiBaseUrl()}/templates/${encodeURIComponent(templateId)}`, {
    method: "DELETE",
    headers: { Authorization: `Bearer ${accessToken}` },
  });
  return parseApiResponse<DeleteTemplateData>(res);
}

export async function createTemplateUploadIntent(
  accessToken: string,
  input: {
    workspace_id: string;
    filename: string;
    content_type?: string;
    size_bytes: number;
  },
): Promise<TemplateUploadIntentData> {
  const res = await fetch(`${getApiBaseUrl()}/templates/upload-intents`, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${accessToken}`,
      "Content-Type": "application/json",
    },
    body: JSON.stringify({
      content_type: DOCX_MIME_TYPE,
      ...input,
    }),
  });
  return parseApiResponse<TemplateUploadIntentData>(res);
}

export async function uploadTemplateBinary(
  uploadUrl: string,
  file: Blob,
  requiredHeaders: Record<string, string>,
): Promise<void> {
  const res = await fetch(uploadUrl, {
    method: "PUT",
    headers: requiredHeaders,
    body: file,
  });
  if (!res.ok) {
    let code = "UPLOAD_REJECTED";
    let message = "Gagal mengunggah berkas templat DOCX.";
    try {
      const payload = (await res.json()) as {
        error?: { code?: string; message?: string };
      };
      if (payload.error?.code) code = payload.error.code;
      if (payload.error?.message) message = payload.error.message;
    } catch {
      // Ignore non-JSON error body from object storage endpoint
    }
    throw new ApiClientError(code, message);
  }
}

export async function createTemplateVersion(
  accessToken: string,
  templateId: string,
  input: {
    storage_object_key: string;
    mapping?: Record<string, string | null> | null;
    publish?: boolean;
  },
): Promise<TemplateVersionItem> {
  const res = await fetch(
    `${getApiBaseUrl()}/templates/${encodeURIComponent(templateId)}/versions`,
    {
      method: "POST",
      headers: {
        Authorization: `Bearer ${accessToken}`,
        "Content-Type": "application/json",
      },
      body: JSON.stringify(input),
    },
  );
  return parseApiResponse<TemplateVersionItem>(res);
}

export async function listTemplateVersions(
  accessToken: string,
  templateId: string,
): Promise<{ items: TemplateVersionItem[] }> {
  const res = await fetch(
    `${getApiBaseUrl()}/templates/${encodeURIComponent(templateId)}/versions`,
    {
      method: "GET",
      headers: { Authorization: `Bearer ${accessToken}` },
    },
  );
  return parseApiResponse<{ items: TemplateVersionItem[] }>(res);
}

export async function validateTemplate(
  accessToken: string,
  templateId: string,
  input: {
    template_version_id?: string | null;
    storage_object_key?: string | null;
  } = {},
): Promise<TemplateValidateData> {
  const res = await fetch(
    `${getApiBaseUrl()}/templates/${encodeURIComponent(templateId)}/validate`,
    {
      method: "POST",
      headers: {
        Authorization: `Bearer ${accessToken}`,
        "Content-Type": "application/json",
      },
      body: JSON.stringify(input),
    },
  );
  return parseApiResponse<TemplateValidateData>(res);
}

export async function getTemplatePlaceholders(
  accessToken: string,
  templateId: string,
  templateVersionId?: string | null,
): Promise<TemplatePlaceholdersData> {
  const qs = templateVersionId
    ? `?template_version_id=${encodeURIComponent(templateVersionId)}`
    : "";
  const res = await fetch(
    `${getApiBaseUrl()}/templates/${encodeURIComponent(templateId)}/placeholders${qs}`,
    {
      method: "GET",
      headers: { Authorization: `Bearer ${accessToken}` },
    },
  );
  return parseApiResponse<TemplatePlaceholdersData>(res);
}

export async function updateTemplateMapping(
  accessToken: string,
  templateId: string,
  input: {
    template_version_id?: string | null;
    mapping: Record<string, string | null>;
    publish?: boolean;
  },
): Promise<TemplateVersionItem> {
  const res = await fetch(
    `${getApiBaseUrl()}/templates/${encodeURIComponent(templateId)}/mapping`,
    {
      method: "PATCH",
      headers: {
        Authorization: `Bearer ${accessToken}`,
        "Content-Type": "application/json",
      },
      body: JSON.stringify(input),
    },
  );
  return parseApiResponse<TemplateVersionItem>(res);
}

export async function previewTemplate(
  accessToken: string,
  templateId: string,
  input: {
    template_version_id?: string | null;
    mapping_override?: Record<string, string | null> | null;
    sample_content?: Record<string, unknown> | null;
  } = {},
): Promise<TemplatePreviewData> {
  const res = await fetch(
    `${getApiBaseUrl()}/templates/${encodeURIComponent(templateId)}/preview`,
    {
      method: "POST",
      headers: {
        Authorization: `Bearer ${accessToken}`,
        "Content-Type": "application/json",
      },
      body: JSON.stringify(input),
    },
  );
  return parseApiResponse<TemplatePreviewData>(res);
}

