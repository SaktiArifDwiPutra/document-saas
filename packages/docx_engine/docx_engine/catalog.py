"""Approved meeting_minutes template mapping target catalog (Milestone M8)."""

from dataclasses import dataclass
from typing import Literal

TargetScope = Literal["scalar_or_block", "action_item_row"]


@dataclass(frozen=True, slots=True)
class MappingTargetDefinition:
    """Metadata describing an allowlisted meeting_minutes mapping target."""

    key: str
    label: str
    scope: TargetScope
    description: str


SCALAR_AND_BLOCK_TARGET_DEFS: tuple[MappingTargetDefinition, ...] = (
    MappingTargetDefinition(
        key="meeting_title",
        label="Judul Rapat",
        scope="scalar_or_block",
        description="Judul resmi rapat yang telah disetujui.",
    ),
    MappingTargetDefinition(
        key="meeting_date",
        label="Tanggal Rapat",
        scope="scalar_or_block",
        description="Tanggal pelaksanaan rapat.",
    ),
    MappingTargetDefinition(
        key="meeting_time",
        label="Waktu Rapat",
        scope="scalar_or_block",
        description="Waktu pelaksanaan rapat (kosong/strip jika tidak tersedia).",
    ),
    MappingTargetDefinition(
        key="location",
        label="Lokasi Rapat",
        scope="scalar_or_block",
        description="Lokasi atau tautan rapat.",
    ),
    MappingTargetDefinition(
        key="organizer",
        label="Penyelenggara",
        scope="scalar_or_block",
        description="Instansi, unit, atau panitia penyelenggara rapat.",
    ),
    MappingTargetDefinition(
        key="chairperson",
        label="Pimpinan Rapat",
        scope="scalar_or_block",
        description="Nama pimpinan rapat.",
    ),
    MappingTargetDefinition(
        key="discussion_summary",
        label="Ringkasan Pembahasan",
        scope="scalar_or_block",
        description="Ringkasan pembahasan rapat.",
    ),
    MappingTargetDefinition(
        key="attendees",
        label="Daftar Hadir (Baris)",
        scope="scalar_or_block",
        description="Daftar peserta hadir dipisahkan per baris bernomor.",
    ),
    MappingTargetDefinition(
        key="attendees_inline",
        label="Daftar Hadir (Sebaris)",
        scope="scalar_or_block",
        description="Daftar peserta hadir dipisahkan koma dalam satu baris.",
    ),
    MappingTargetDefinition(
        key="absentees",
        label="Peserta Tidak Hadir",
        scope="scalar_or_block",
        description="Daftar peserta tidak hadir.",
    ),
    MappingTargetDefinition(
        key="agenda_items",
        label="Agenda Rapat",
        scope="scalar_or_block",
        description="Daftar topik agenda rapat bernomor.",
    ),
    MappingTargetDefinition(
        key="opinions",
        label="Opini / Pandangan",
        scope="scalar_or_block",
        description="Daftar pandangan/opini peserta terpisah dari keputusan resmi.",
    ),
    MappingTargetDefinition(
        key="proposals",
        label="Usulan / Opsi",
        scope="scalar_or_block",
        description="Daftar usulan rapat beserta statusnya, terpisah dari keputusan resmi.",
    ),
    MappingTargetDefinition(
        key="decisions",
        label="Keputusan Resmi Rapat",
        scope="scalar_or_block",
        description="Daftar keputusan final rapat yang disetujui.",
    ),
    MappingTargetDefinition(
        key="action_items",
        label="Ringkasan Tindak Lanjut (Teks)",
        scope="scalar_or_block",
        description="Daftar ringkas tindak lanjut non-tabel (terpisah dari ekspansi baris tabel).",
    ),
    MappingTargetDefinition(
        key="document_title",
        label="Judul Dokumen",
        scope="scalar_or_block",
        description="Judul kontainer dokumen pada workspace.",
    ),
    MappingTargetDefinition(
        key="version_number",
        label="Nomor Versi Disetujui",
        scope="scalar_or_block",
        description="Nomor versi dokumen yang telah disetujui secara eksplisit.",
    ),
    MappingTargetDefinition(
        key="approved_at",
        label="Waktu Persetujuan",
        scope="scalar_or_block",
        description="Tanggal/waktu persetujuan versi dokumen.",
    ),
)

ACTION_ITEM_ROW_TARGET_DEFS: tuple[MappingTargetDefinition, ...] = (
    MappingTargetDefinition(
        key="action_item_no",
        label="No. Baris Tindak Lanjut",
        scope="action_item_row",
        description="Nomor urut otomatis baris tabel tindak lanjut (khusus baris berulang).",
    ),
    MappingTargetDefinition(
        key="action_item_task",
        label="Tugas Tindak Lanjut",
        scope="action_item_row",
        description="Uraian tugas tindak lanjut (wajib ada pada baris berulang).",
    ),
    MappingTargetDefinition(
        key="action_item_assignee",
        label="PIC Tindak Lanjut",
        scope="action_item_row",
        description="Penanggung jawab tindak lanjut pada baris tabel berulang.",
    ),
    MappingTargetDefinition(
        key="action_item_due_date",
        label="Tenggat Tindak Lanjut",
        scope="action_item_row",
        description="Batas waktu tindak lanjut pada baris tabel berulang.",
    ),
)

SCALAR_AND_BLOCK_TARGETS: frozenset[str] = frozenset(d.key for d in SCALAR_AND_BLOCK_TARGET_DEFS)
ACTION_ITEM_ROW_TARGETS: frozenset[str] = frozenset(d.key for d in ACTION_ITEM_ROW_TARGET_DEFS)
ALL_MEETING_MINUTES_TARGETS: frozenset[str] = SCALAR_AND_BLOCK_TARGETS | ACTION_ITEM_ROW_TARGETS
TARGET_SCOPE_BY_KEY: dict[str, TargetScope] = {
    **{d.key: "scalar_or_block" for d in SCALAR_AND_BLOCK_TARGET_DEFS},
    **{d.key: "action_item_row" for d in ACTION_ITEM_ROW_TARGET_DEFS},
}

