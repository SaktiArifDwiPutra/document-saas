"use client";

import Link from "next/link";
import { FormEvent, useCallback, useEffect, useState } from "react";

import { AppShell } from "@/components/AppShell";
import { ApiClientError } from "@/lib/auth";
import { getWorkspaceCredits, type CreditWalletData } from "@/lib/credits";
import { useAppSession } from "@/lib/session-context";
import {
  acceptWorkspaceInvitation,
  cancelWorkspaceInvitation,
  createOrganizationWorkspace,
  createWorkspaceInvitation,
  deleteWorkspace,
  listWorkspaceInvitations,
  listWorkspaceMembers,
  removeWorkspaceMember,
  transferWorkspaceOwnership,
  updateWorkspace,
  updateWorkspaceMemberRole,
  type AssignableMemberRole,
  type InvitationItem,
  type WorkspaceMemberItem,
} from "@/lib/workspaces";

function formatDate(iso: string): string {
  try {
    return new Intl.DateTimeFormat("id-ID", {
      dateStyle: "medium",
    }).format(new Date(iso));
  } catch {
    return iso;
  }
}

export default function WorkspacesPage() {
  const {
    status,
    accessToken,
    user,
    workspaces,
    activeWorkspace,
    switchWorkspace,
    refreshWorkspaces,
  } = useAppSession();

  const [members, setMembers] = useState<WorkspaceMemberItem[]>([]);
  const [invitations, setInvitations] = useState<InvitationItem[]>([]);
  const [creditWallet, setCreditWallet] = useState<CreditWalletData | null>(null);

  const [newOrgName, setNewOrgName] = useState("");
  const [renameValue, setRenameValue] = useState("");
  const [inviteEmail, setInviteEmail] = useState("");
  const [inviteRole, setInviteRole] = useState<AssignableMemberRole>("member");
  const [inviteToken, setInviteToken] = useState("");
  const [transferTargetUserId, setTransferTargetUserId] = useState("");
  const [confirmDeleteOrg, setConfirmDeleteOrg] = useState(false);

  const [loading, setLoading] = useState(false);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);
  const [statusMessage, setStatusMessage] = useState<string | null>(null);

  const isOrganization = activeWorkspace?.type === "organization";
  const myRole = activeWorkspace?.my_role ?? null;
  const isOwner = myRole === "owner";
  const isAdminOrOwner = myRole === "owner" || myRole === "admin";

  const loadActiveWorkspaceDetails = useCallback(async () => {
    if (status !== "authenticated" || !accessToken || !activeWorkspace) {
      setMembers([]);
      setInvitations([]);
      setCreditWallet(null);
      return;
    }

    setLoading(true);
    setErrorMessage(null);
    setRenameValue(activeWorkspace.name);
    setConfirmDeleteOrg(false);

    try {
      const creditPromise = getWorkspaceCredits(accessToken, activeWorkspace.id);
      if (activeWorkspace.type === "organization") {
        const membersPromise = listWorkspaceMembers(accessToken, activeWorkspace.id, 1, 50);
        const invitationsPromise =
          activeWorkspace.my_role === "owner" || activeWorkspace.my_role === "admin"
            ? listWorkspaceInvitations(accessToken, activeWorkspace.id, 1, 50)
            : Promise.resolve(null);

        const [walletData, memberData, invitationData] = await Promise.all([
          creditPromise,
          membersPromise,
          invitationsPromise,
        ]);
        setCreditWallet(walletData);
        setMembers(memberData.items);
        setInvitations(
          invitationData
            ? invitationData.items.filter(
                (item) => item.accepted_at === null && item.cancelled_at === null,
              )
            : [],
        );
      } else {
        const walletData = await creditPromise;
        setCreditWallet(walletData);
        setMembers([]);
        setInvitations([]);
      }
    } catch (err) {
      setErrorMessage(
        err instanceof ApiClientError ? err.message : "Gagal memuat detail workspace.",
      );
    } finally {
      setLoading(false);
    }
  }, [status, accessToken, activeWorkspace]);

  useEffect(() => {
    void loadActiveWorkspaceDetails();
  }, [loadActiveWorkspaceDetails]);

  async function handleCreateOrganization(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!accessToken || !newOrgName.trim()) return;
    setLoading(true);
    setErrorMessage(null);
    setStatusMessage(null);
    try {
      const created = await createOrganizationWorkspace(accessToken, {
        name: newOrgName.trim(),
      });
      setNewOrgName("");
      await refreshWorkspaces(created.id);
      setStatusMessage(`Workspace organisasi '${created.name}' berhasil dibuat.`);
    } catch (err) {
      setErrorMessage(
        err instanceof ApiClientError ? err.message : "Gagal membuat workspace organisasi.",
      );
    } finally {
      setLoading(false);
    }
  }

  async function handleRenameWorkspace(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!accessToken || !activeWorkspace || !renameValue.trim()) return;
    setLoading(true);
    setErrorMessage(null);
    setStatusMessage(null);
    try {
      const updated = await updateWorkspace(accessToken, activeWorkspace.id, renameValue.trim());
      await refreshWorkspaces(updated.id);
      setStatusMessage(`Nama workspace berhasil diperbarui menjadi '${updated.name}'.`);
    } catch (err) {
      setErrorMessage(
        err instanceof ApiClientError ? err.message : "Gagal memperbarui nama workspace.",
      );
    } finally {
      setLoading(false);
    }
  }

  async function handleDeleteOrganization() {
    if (!accessToken || !activeWorkspace || !confirmDeleteOrg) return;
    setLoading(true);
    setErrorMessage(null);
    setStatusMessage(null);
    try {
      const deletedName = activeWorkspace.name;
      await deleteWorkspace(accessToken, activeWorkspace.id);
      setConfirmDeleteOrg(false);
      await refreshWorkspaces();
      setStatusMessage(`Workspace organisasi '${deletedName}' berhasil dihapus.`);
    } catch (err) {
      setErrorMessage(
        err instanceof ApiClientError ? err.message : "Gagal menghapus workspace organisasi.",
      );
    } finally {
      setLoading(false);
    }
  }

  async function handleTransferOwnership(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!accessToken || !activeWorkspace || !transferTargetUserId) return;
    setLoading(true);
    setErrorMessage(null);
    setStatusMessage(null);
    try {
      await transferWorkspaceOwnership(accessToken, activeWorkspace.id, transferTargetUserId);
      setTransferTargetUserId("");
      await refreshWorkspaces(activeWorkspace.id);
      await loadActiveWorkspaceDetails();
      setStatusMessage("Kepemilikan workspace berhasil dipindahkan.");
    } catch (err) {
      setErrorMessage(
        err instanceof ApiClientError ? err.message : "Gagal memindahkan kepemilikan workspace.",
      );
    } finally {
      setLoading(false);
    }
  }

  async function handleInviteMember(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!accessToken || !activeWorkspace || !inviteEmail.trim()) return;
    setLoading(true);
    setErrorMessage(null);
    setStatusMessage(null);
    try {
      const invited = await createWorkspaceInvitation(accessToken, activeWorkspace.id, {
        email: inviteEmail.trim(),
        role: inviteRole,
      });
      setInviteEmail("");
      await loadActiveWorkspaceDetails();
      setStatusMessage(
        `Undangan dikirim ke ${invited.email_normalized} sebagai ${invited.role}.`,
      );
    } catch (err) {
      setErrorMessage(err instanceof ApiClientError ? err.message : "Gagal mengirim undangan.");
    } finally {
      setLoading(false);
    }
  }

  async function handleCancelInvitation(invitationId: string) {
    if (!accessToken || !activeWorkspace) return;
    setLoading(true);
    setErrorMessage(null);
    setStatusMessage(null);
    try {
      await cancelWorkspaceInvitation(accessToken, activeWorkspace.id, invitationId);
      await loadActiveWorkspaceDetails();
      setStatusMessage("Undangan berhasil dibatalkan.");
    } catch (err) {
      setErrorMessage(err instanceof ApiClientError ? err.message : "Gagal membatalkan undangan.");
    } finally {
      setLoading(false);
    }
  }

  async function handleChangeMemberRole(memberUserId: string, role: AssignableMemberRole) {
    if (!accessToken || !activeWorkspace) return;
    setLoading(true);
    setErrorMessage(null);
    setStatusMessage(null);
    try {
      await updateWorkspaceMemberRole(accessToken, activeWorkspace.id, memberUserId, role);
      await loadActiveWorkspaceDetails();
      setStatusMessage("Peran anggota berhasil diperbarui.");
    } catch (err) {
      setErrorMessage(
        err instanceof ApiClientError ? err.message : "Gagal mengubah peran anggota.",
      );
    } finally {
      setLoading(false);
    }
  }

  async function handleRemoveMember(memberUserId: string, displayName: string) {
    if (!accessToken || !activeWorkspace) return;
    setLoading(true);
    setErrorMessage(null);
    setStatusMessage(null);
    try {
      await removeWorkspaceMember(accessToken, activeWorkspace.id, memberUserId);
      await loadActiveWorkspaceDetails();
      setStatusMessage(`Anggota '${displayName}' berhasil dikeluarkan dari workspace.`);
    } catch (err) {
      setErrorMessage(err instanceof ApiClientError ? err.message : "Gagal mengeluarkan anggota.");
    } finally {
      setLoading(false);
    }
  }

  async function handleAcceptInvitation(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!accessToken || !inviteToken.trim()) return;
    setLoading(true);
    setErrorMessage(null);
    setStatusMessage(null);
    try {
      const joined = await acceptWorkspaceInvitation(accessToken, inviteToken.trim());
      setInviteToken("");
      await refreshWorkspaces(joined.id);
      setStatusMessage(`Berhasil bergabung ke workspace '${joined.name}'.`);
    } catch (err) {
      setErrorMessage(err instanceof ApiClientError ? err.message : "Gagal menerima undangan.");
    } finally {
      setLoading(false);
    }
  }

  const eligibleTransferMembers = members.filter(
    (member) => member.role !== "owner" && member.user_id !== user?.id,
  );

  return (
    <AppShell
      title="Workspace & Anggota"
      description="Kelola perpindahan ruang kerja, pengaturan organisasi, peran anggota, dan undangan tim."
    >
      {errorMessage && (
        <div
          role="alert"
          className="mb-6 rounded-xl border border-rose-200 bg-rose-50 px-4 py-3 text-sm text-rose-800"
        >
          {errorMessage}
        </div>
      )}

      {statusMessage && (
        <div
          role="status"
          className="mb-6 rounded-xl border border-emerald-200 bg-emerald-50 px-4 py-3 text-sm text-emerald-800"
        >
          {statusMessage}
        </div>
      )}

      <div className="grid gap-6 lg:grid-cols-12">
        {/* Left Column: Workspace list, credit link, organization members & invitations */}
        <div className="space-y-6 lg:col-span-7">
          <section className="rounded-xl border border-slate-200 bg-white p-6 shadow-sm">
            <h2 className="text-base font-semibold text-slate-950">Daftar Workspace</h2>
            <p className="mt-1 text-xs text-slate-600">
              Pilih workspace aktif. Semua dokumen, templat, dan kredit terisolasi per workspace.
            </p>

            {workspaces.length === 0 ? (
              <p className="mt-4 text-sm text-slate-500">Belum ada workspace tersedia.</p>
            ) : (
              <ul className="mt-4 space-y-2">
                {workspaces.map((ws) => {
                  const isActive = activeWorkspace?.id === ws.id;
                  return (
                    <li key={ws.id}>
                      <button
                        type="button"
                        disabled={loading}
                        onClick={() => switchWorkspace(ws.id)}
                        className={`flex w-full items-center justify-between rounded-lg border px-4 py-2.5 text-left text-sm transition ${
                          isActive
                            ? "border-slate-900 bg-slate-900 text-white"
                            : "border-slate-200 bg-white text-slate-800 hover:bg-slate-50"
                        }`}
                      >
                        <span>
                          <span className="font-medium">{ws.name}</span>
                          <span className="ml-2 text-xs opacity-80">
                            ({ws.type === "personal" ? "Personal" : "Organisasi"} · {ws.my_role})
                          </span>
                        </span>
                        {isActive && <span className="text-xs font-semibold">Aktif</span>}
                      </button>
                    </li>
                  );
                })}
              </ul>
            )}

            {activeWorkspace && creditWallet && (
              <div className="mt-5 flex flex-wrap items-center justify-between gap-3 border-t border-slate-100 pt-4 text-xs">
                <div className="text-slate-600">
                  Kredit tersedia:{" "}
                  <span className="font-semibold text-slate-950">
                    {creditWallet.available_balance.toLocaleString("id-ID")}
                  </span>{" "}
                  (Dicadangkan: {creditWallet.reserved_balance.toLocaleString("id-ID")})
                </div>
                <Link
                  href="/credits"
                  className="font-medium text-slate-800 underline hover:text-slate-950"
                >
                  Detail kredit & penggunaan AI
                </Link>
              </div>
            )}
          </section>

          {activeWorkspace && !isOrganization && (
            <section className="rounded-xl border border-slate-200 bg-white p-6 shadow-sm">
              <h2 className="text-base font-semibold text-slate-950">Personal Workspace</h2>
              <p className="mt-2 text-sm leading-relaxed text-slate-600">
                Personal Workspace hanya digunakan oleh akun Anda sendiri. Pengelolaan anggota dan
                undangan tim tersedia pada workspace bertipe Organisasi.
              </p>
            </section>
          )}

          {activeWorkspace && isOrganization && (
            <>
              <section className="rounded-xl border border-slate-200 bg-white p-6 shadow-sm">
                <div className="flex items-center justify-between">
                  <div>
                    <h2 className="text-base font-semibold text-slate-950">
                      Anggota Organisasi ({activeWorkspace.name})
                    </h2>
                    <p className="mt-1 text-xs text-slate-600">
                      Perubahan peran dan penghapusan anggota dibatasi untuk Owner dan Admin.
                    </p>
                  </div>
                  <span className="text-xs text-slate-500">{members.length} anggota</span>
                </div>

                {members.length === 0 ? (
                  <p className="mt-4 text-sm text-slate-500">Belum ada anggota terdaftar.</p>
                ) : (
                  <ul className="mt-4 divide-y divide-slate-100">
                    {members.map((member) => {
                      const canManageMember =
                        isAdminOrOwner &&
                        member.role !== "owner" &&
                        member.user_id !== user?.id &&
                        (isOwner || member.role !== "admin");
                      return (
                        <li
                          key={member.user_id}
                          className="flex flex-col gap-2 py-3 sm:flex-row sm:items-center sm:justify-between"
                        >
                          <div>
                            <p className="text-sm font-medium text-slate-900">
                              {member.display_name}
                            </p>
                            <p className="text-xs text-slate-500">{member.email}</p>
                          </div>

                          <div className="flex items-center gap-2">
                            {canManageMember ? (
                              <>
                                <select
                                  aria-label={`Ubah peran ${member.display_name}`}
                                  value={member.role}
                                  disabled={loading}
                                  onChange={(event) =>
                                    void handleChangeMemberRole(
                                      member.user_id,
                                      event.target.value as AssignableMemberRole,
                                    )
                                  }
                                  className="rounded-md border border-slate-300 bg-white px-2.5 py-1 text-xs font-medium text-slate-800"
                                >
                                  {isOwner && <option value="admin">Admin</option>}
                                  <option value="editor">Editor</option>
                                  <option value="member">Member</option>
                                </select>
                                <button
                                  type="button"
                                  disabled={loading}
                                  onClick={() =>
                                    void handleRemoveMember(member.user_id, member.display_name)
                                  }
                                  className="rounded-md border border-rose-200 px-2.5 py-1 text-xs font-medium text-rose-700 hover:bg-rose-50 disabled:opacity-60"
                                >
                                  Keluarkan
                                </button>
                              </>
                            ) : (
                              <span className="inline-flex rounded-full bg-slate-100 px-2.5 py-0.5 text-xs font-medium text-slate-700">
                                {member.role}
                              </span>
                            )}
                          </div>
                        </li>
                      );
                    })}
                  </ul>
                )}
              </section>

              {isAdminOrOwner && (
                <section className="rounded-xl border border-slate-200 bg-white p-6 shadow-sm">
                  <h2 className="text-base font-semibold text-slate-950">Undangan Tertunda</h2>
                  <p className="mt-1 text-xs text-slate-600">
                    Daftar undangan aktif yang belum diterima atau dibatalkan.
                  </p>

                  {invitations.length === 0 ? (
                    <p className="mt-4 text-sm text-slate-500">
                      Tidak ada undangan tertunda saat ini.
                    </p>
                  ) : (
                    <ul className="mt-4 divide-y divide-slate-100">
                      {invitations.map((inv) => (
                        <li
                          key={inv.id}
                          className="flex flex-col gap-2 py-3 sm:flex-row sm:items-center sm:justify-between"
                        >
                          <div>
                            <p className="text-sm font-medium text-slate-900">
                              {inv.email_normalized}
                            </p>
                            <p className="text-xs text-slate-500">
                              Peran: {inv.role} • Berlaku hingga {formatDate(inv.expires_at)}
                            </p>
                          </div>
                          <button
                            type="button"
                            disabled={loading}
                            onClick={() => void handleCancelInvitation(inv.id)}
                            className="self-start rounded-md border border-slate-300 px-2.5 py-1 text-xs font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-60"
                          >
                            Batalkan Undangan
                          </button>
                        </li>
                      ))}
                    </ul>
                  )}
                </section>
              )}
            </>
          )}
        </div>

        {/* Right Column: Actions (Create Org, Accept Invite, Invite Member, Org Settings) */}
        <div className="space-y-6 lg:col-span-5">
          {isOrganization && isAdminOrOwner && (
            <form
              onSubmit={(e) => void handleInviteMember(e)}
              className="rounded-xl border border-slate-200 bg-white p-6 shadow-sm"
            >
              <h2 className="text-base font-semibold text-slate-950">Undang Anggota Baru</h2>
              <div className="mt-4 space-y-3">
                <div>
                  <label
                    htmlFor="invite-member-email"
                    className="block text-sm font-medium text-slate-700"
                  >
                    Email Anggota
                  </label>
                  <input
                    id="invite-member-email"
                    type="email"
                    required
                    value={inviteEmail}
                    onChange={(event) => setInviteEmail(event.target.value)}
                    placeholder="rekan@perusahaan.com"
                    className="mt-1 block w-full rounded-lg border border-slate-300 px-3 py-2 text-sm text-slate-900"
                  />
                </div>

                <div>
                  <label
                    htmlFor="invite-member-role"
                    className="block text-sm font-medium text-slate-700"
                  >
                    Peran
                  </label>
                  <select
                    id="invite-member-role"
                    value={inviteRole}
                    onChange={(event) => setInviteRole(event.target.value as AssignableMemberRole)}
                    className="mt-1 block w-full rounded-lg border border-slate-300 px-3 py-2 text-sm text-slate-900"
                  >
                    {isOwner && <option value="admin">Admin</option>}
                    <option value="editor">Editor</option>
                    <option value="member">Member</option>
                  </select>
                </div>

                <button
                  type="submit"
                  disabled={loading}
                  className="w-full rounded-lg bg-slate-900 px-4 py-2 text-sm font-medium text-white hover:bg-slate-800 disabled:opacity-60"
                >
                  Kirim Undangan
                </button>
              </div>
            </form>
          )}

          {isOrganization && isAdminOrOwner && activeWorkspace && (
            <section className="space-y-5 rounded-xl border border-slate-200 bg-white p-6 shadow-sm">
              <h2 className="text-base font-semibold text-slate-950">Pengaturan Organisasi</h2>

              <form onSubmit={(e) => void handleRenameWorkspace(e)} className="space-y-3">
                <label
                  htmlFor="rename-workspace-input"
                  className="block text-sm font-medium text-slate-700"
                >
                  Ubah Nama Organisasi
                </label>
                <input
                  id="rename-workspace-input"
                  type="text"
                  required
                  value={renameValue}
                  onChange={(event) => setRenameValue(event.target.value)}
                  className="block w-full rounded-lg border border-slate-300 px-3 py-2 text-sm text-slate-900"
                />
                <button
                  type="submit"
                  disabled={loading || !renameValue.trim()}
                  className="w-full rounded-lg border border-slate-300 px-4 py-2 text-sm font-medium text-slate-800 hover:bg-slate-50 disabled:opacity-60"
                >
                  Simpan Nama Workspace
                </button>
              </form>

              {isOwner && eligibleTransferMembers.length > 0 && (
                <form
                  onSubmit={(e) => void handleTransferOwnership(e)}
                  className="space-y-3 border-t border-slate-100 pt-4"
                >
                  <label
                    htmlFor="transfer-owner-select"
                    className="block text-sm font-medium text-slate-700"
                  >
                    Pindahkan Kepemilikan (Owner)
                  </label>
                  <select
                    id="transfer-owner-select"
                    value={transferTargetUserId}
                    onChange={(event) => setTransferTargetUserId(event.target.value)}
                    className="block w-full rounded-lg border border-slate-300 px-3 py-2 text-sm text-slate-900"
                  >
                    <option value="">Pilih anggota tujuan</option>
                    {eligibleTransferMembers.map((member) => (
                      <option key={member.user_id} value={member.user_id}>
                        {member.display_name} ({member.role})
                      </option>
                    ))}
                  </select>
                  <button
                    type="submit"
                    disabled={loading || !transferTargetUserId}
                    className="w-full rounded-lg border border-slate-300 px-4 py-2 text-sm font-medium text-slate-800 hover:bg-slate-50 disabled:opacity-60"
                  >
                    Pindahkan Kepemilikan
                  </button>
                </form>
              )}

              {isOwner && (
                <div className="space-y-3 border-t border-slate-100 pt-4">
                  <p className="text-xs font-semibold text-rose-700">Hapus Workspace Organisasi</p>
                  <label className="flex items-start gap-2 text-xs text-slate-600">
                    <input
                      type="checkbox"
                      checked={confirmDeleteOrg}
                      onChange={(event) => setConfirmDeleteOrg(event.target.checked)}
                      className="mt-0.5 rounded border-slate-300"
                    />
                    <span>
                      Saya memahami penghapusan workspace akan mengarsipkan seluruh akses organisasi
                      ini.
                    </span>
                  </label>
                  <button
                    type="button"
                    disabled={loading || !confirmDeleteOrg}
                    onClick={() => void handleDeleteOrganization()}
                    className="w-full rounded-lg border border-rose-300 bg-rose-50 px-4 py-2 text-sm font-medium text-rose-800 hover:bg-rose-100 disabled:opacity-50"
                  >
                    Hapus Organisasi
                  </button>
                </div>
              )}
            </section>
          )}

          <form
            onSubmit={(e) => void handleCreateOrganization(e)}
            className="rounded-xl border border-slate-200 bg-white p-6 shadow-sm"
          >
            <h2 className="text-base font-semibold text-slate-950">Buat Workspace Organisasi</h2>
            <label
              htmlFor="org-workspace-name"
              className="mt-3 block text-sm font-medium text-slate-700"
            >
              Nama Organisasi
            </label>
            <input
              id="org-workspace-name"
              type="text"
              required
              value={newOrgName}
              onChange={(event) => setNewOrgName(event.target.value)}
              placeholder="Divisi Operasional"
              className="mt-1 block w-full rounded-lg border border-slate-300 px-3 py-2 text-sm text-slate-900"
            />
            <button
              type="submit"
              disabled={loading}
              className="mt-4 w-full rounded-lg bg-slate-900 px-4 py-2 text-sm font-medium text-white hover:bg-slate-800 disabled:opacity-60"
            >
              Buat Organisasi
            </button>
          </form>

          <form
            onSubmit={(e) => void handleAcceptInvitation(e)}
            className="rounded-xl border border-slate-200 bg-white p-6 shadow-sm"
          >
            <h2 className="text-base font-semibold text-slate-950">Terima Undangan Workspace</h2>
            <label
              htmlFor="invitation-token"
              className="mt-3 block text-sm font-medium text-slate-700"
            >
              Token Undangan
            </label>
            <input
              id="invitation-token"
              type="text"
              required
              value={inviteToken}
              onChange={(event) => setInviteToken(event.target.value)}
              placeholder="Tempel token undangan"
              className="mt-1 block w-full rounded-lg border border-slate-300 px-3 py-2 text-sm text-slate-900"
            />
            <button
              type="submit"
              disabled={loading}
              className="mt-4 w-full rounded-lg border border-slate-300 px-4 py-2 text-sm font-medium text-slate-800 hover:bg-slate-50 disabled:opacity-60"
            >
              Gabung Workspace
            </button>
          </form>
        </div>
      </div>
    </AppShell>
  );
}
