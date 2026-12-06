"""HTTP errors with the application's string detail and a separate machine-readable code."""

from typing import TYPE_CHECKING, Any

from fastapi import HTTPException

if TYPE_CHECKING:
    from collections.abc import Mapping


class CodedHTTPException(HTTPException):
    """`body`: more keys of the answer beside `detail` and `code`, such as the fields a refused write names."""

    def __init__(
        self,
        status_code: int,
        detail: str,
        code: str,
        headers: 'Mapping[str, str] | None' = None,
        body: 'Mapping[str, Any] | None' = None,
    ):
        super().__init__(status_code=status_code, detail=detail, headers=headers)
        self.code = code
        self.body = dict(body or {})
