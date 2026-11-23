"""Strict Jinja2 lexer and AST allowlist enforcement for DOCX validation and rendering."""

import io
import re
from collections.abc import Mapping, MutableMapping
from typing import Any

import docxtpl  # type: ignore[import-untyped]
from jinja2 import StrictUndefined, Template, TemplateSyntaxError, nodes
from jinja2.sandbox import SandboxedEnvironment

from docx_engine.errors import DocxTemplateError

DISALLOWED_JINJA_MARKERS: tuple[str, ...] = (
    "{{",
    "}}",
    "{%",
    "%}",
    "{#",
    "#}",
    "{_{",
    "}_}",
    "{_%",
    "%_}",
)
ENGINE_ROW_PLACEHOLDER_RE = re.compile(r"^__row_[0-9]+_[a-z][a-z0-9_]{0,63}$")

_CORE_PROP_FIELDS: tuple[str, ...] = (
    "author",
    "comments",
    "identifier",
    "language",
    "subject",
    "title",
)
_FOOTNOTES_CONTENT_TYPE = (
    "application/vnd.openxmlformats-officedocument.wordprocessingml.footnotes+xml"
)

# Separate inspection environment prevents infinite recursion when StrictAllowlistedJinjaEnvironment
# inspects sources inside its own _parse() override.
_AST_INSPECT_ENV = SandboxedEnvironment(autoescape=True, undefined=StrictUndefined)


def contains_disallowed_jinja_marker(text: str) -> bool:
    """Return True if text contains any Jinja delimiter or docxtpl escape sequence."""
    return any(marker in text for marker in DISALLOWED_JINJA_MARKERS)


def assert_strict_jinja_ast_tree(
    tree: nodes.Template,
    *,
    allowed_names: frozenset[str],
    part_name: str,
) -> None:
    """Reject any Jinja2 AST construct except static TemplateData and allowlisted Name outputs."""
    if not isinstance(tree, nodes.Template):
        raise DocxTemplateError(
            "TEMPLATE_INVALID",
            "Struktur AST template tidak valid.",
            {
                "part": part_name,
                "node_type": type(tree).__name__,
                "reason_code": "disallowed_jinja_ast_node",
            },
        )

    for stmt in tree.body:
        if not isinstance(stmt, nodes.Output):
            raise DocxTemplateError(
                "TEMPLATE_INVALID",
                "Konstruksi logika atau pernyataan template "
                f"({type(stmt).__name__}) tidak diizinkan.",
                {
                    "part": part_name,
                    "node_type": type(stmt).__name__,
                    "reason_code": "disallowed_jinja_ast_node",
                },
            )

        for child in stmt.nodes:
            if isinstance(child, nodes.TemplateData):
                if contains_disallowed_jinja_marker(child.data):
                    raise DocxTemplateError(
                        "TEMPLATE_INVALID",
                        "Teks template mengandung penanda Jinja yang tidak diizinkan.",
                        {
                            "part": part_name,
                            "reason_code": "disallowed_jinja_syntax",
                        },
                    )
                continue

            if isinstance(child, nodes.Name):
                if child.ctx != "load" or child.name not in allowed_names:
                    raise DocxTemplateError(
                        "TEMPLATE_INVALID",
                        f"Variabel placeholder '{child.name}' tidak diizinkan.",
                        {
                            "part": part_name,
                            "variable": child.name,
                            "reason_code": "unlisted_placeholder_variable",
                        },
                    )
                continue

            raise DocxTemplateError(
                "TEMPLATE_INVALID",
                f"Ekspresi template ({type(child).__name__}) tidak diizinkan. "
                "Hanya {{nama_bidang}} polos yang diperbolehkan.",
                {
                    "part": part_name,
                    "node_type": type(child).__name__,
                    "reason_code": "disallowed_jinja_ast_node",
                },
            )


def assert_strict_jinja_source(
    source: str,
    *,
    allowed_names: frozenset[str],
    part_name: str,
) -> None:
    """Enforce both Jinja2 lexer-token allowlist (blocking comments/blocks) and strict AST."""
    try:
        tokens = list(_AST_INSPECT_ENV.lex(source))
    except TemplateSyntaxError as exc:
        raise DocxTemplateError(
            "TEMPLATE_INVALID",
            f"Sintaks template tidak valid pada {part_name}.",
            {"part": part_name, "reason_code": "jinja_syntax_error"},
        ) from exc

    i = 0
    total = len(tokens)
    while i < total:
        _, tok_type, val = tokens[i]
        if tok_type == "data":
            if contains_disallowed_jinja_marker(val):
                raise DocxTemplateError(
                    "TEMPLATE_INVALID",
                    "Penanda kurung kurawal atau escape Jinja tidak diizinkan pada template.",
                    {"part": part_name, "reason_code": "disallowed_jinja_syntax"},
                )
            i += 1
            continue

        if tok_type == "variable_begin":
            if (
                val != "{{"
                or i + 2 >= total
                or tokens[i + 1][1] != "name"
                or tokens[i + 2][1] != "variable_end"
                or tokens[i + 2][2] != "}}"
            ):
                raise DocxTemplateError(
                    "TEMPLATE_INVALID",
                    "Ekspresi template tidak valid. Hanya sintaks {{nama_bidang}} "
                    "tanpa operator, filter, atau pemanggilan metode yang diizinkan.",
                    {"part": part_name, "reason_code": "disallowed_jinja_syntax"},
                )
            var_name = tokens[i + 1][2]
            if var_name not in allowed_names:
                raise DocxTemplateError(
                    "TEMPLATE_INVALID",
                    f"Variabel placeholder '{var_name}' tidak terdaftar dalam skema tervalidasi.",
                    {
                        "part": part_name,
                        "variable": var_name,
                        "reason_code": "unlisted_placeholder_variable",
                    },
                )
            i += 3
            continue

        raise DocxTemplateError(
            "TEMPLATE_INVALID",
            "Blok logika atau komentar Jinja ({% %} / {# #}) tidak diizinkan.",
            {
                "part": part_name,
                "token_type": tok_type,
                "reason_code": "disallowed_jinja_token",
            },
        )

    try:
        tree = _AST_INSPECT_ENV.parse(source)
    except TemplateSyntaxError as exc:
        raise DocxTemplateError(
            "TEMPLATE_INVALID",
            f"Sintaks AST template tidak valid pada {part_name}.",
            {"part": part_name, "reason_code": "jinja_syntax_error"},
        ) from exc

    assert_strict_jinja_ast_tree(tree, allowed_names=allowed_names, part_name=part_name)


def validate_docx_render_parts_jinja_ast(
    docx_bytes: bytes,
    *,
    allowed_names_by_part: Mapping[str, frozenset[str]],
) -> None:
    """Validate every XML/property part processed by docxtpl against the strict AST allowlist."""
    tpl = docxtpl.DocxTemplate(io.BytesIO(docx_bytes))
    tpl.init_docx()

    body_xml = tpl.patch_xml(tpl.get_xml())
    assert_strict_jinja_source(
        body_xml,
        allowed_names=allowed_names_by_part.get("word/document.xml", frozenset()),
        part_name="word/document.xml",
    )

    for uri in (tpl.HEADER_URI, tpl.FOOTER_URI):
        for _, part in tpl.get_headers_footers(uri):
            part_key = str(part.partname).lstrip("/")
            patched_hf = tpl.patch_xml(tpl.get_part_xml(part))
            assert_strict_jinja_source(
                patched_hf,
                allowed_names=allowed_names_by_part.get(part_key, frozenset()),
                part_name=part_key,
            )

    for prop_name in _CORE_PROP_FIELDS:
        prop_val = getattr(tpl.docx.core_properties, prop_name)
        assert_strict_jinja_source(
            str(prop_val or ""),
            allowed_names=frozenset(),
            part_name=f"docProps/core.xml:{prop_name}",
        )

    seen_footnote_parts: set[str] = set()
    for section in tpl.docx.sections:
        for part in section.part.package.parts:
            if part.content_type != _FOOTNOTES_CONTENT_TYPE:
                continue
            part_key = str(part.partname).lstrip("/")
            if part_key in seen_footnote_parts:
                continue
            seen_footnote_parts.add(part_key)
            raw_fn = (
                part.blob.decode("utf-8")
                if isinstance(part.blob, bytes)
                else str(part.blob)
            )
            patched_fn = tpl.patch_xml(raw_fn)
            assert_strict_jinja_source(
                patched_fn,
                allowed_names=frozenset(),
                part_name=part_key,
            )


class StrictAllowlistedJinjaEnvironment(SandboxedEnvironment):
    """SandboxedEnvironment that enforces lexer + AST allowlist prior to every compile."""

    def __init__(self, *, allowed_names: frozenset[str], **kwargs: Any) -> None:
        self._allowed_names = frozenset(allowed_names)
        super().__init__(**kwargs)

    def from_string(
        self,
        source: str | nodes.Template,
        globals: MutableMapping[str, Any] | None = None,
        template_class: type[Template] | None = None,
    ) -> Template:
        if isinstance(source, str):
            assert_strict_jinja_source(
                source,
                allowed_names=self._allowed_names,
                part_name="render_template",
            )
        else:
            assert_strict_jinja_ast_tree(
                source,
                allowed_names=self._allowed_names,
                part_name="render_template",
            )
        return super().from_string(source, globals=globals, template_class=template_class)

    def _parse(
        self,
        source: str,
        name: str | None,
        filename: str | None,
    ) -> nodes.Template:
        assert_strict_jinja_source(
            source,
            allowed_names=self._allowed_names,
            part_name=name or filename or "render_template",
        )
        return super()._parse(source, name, filename)

