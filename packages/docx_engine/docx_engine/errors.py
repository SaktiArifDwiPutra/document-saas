"""Error types for shared DOCX template validation and rendering."""


class DocxTemplateError(Exception):
    """Structured domain error raised by template validation or DOCX rendering."""

    def __init__(
        self,
        code: str,
        message: str,
        details: dict[str, object] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}

