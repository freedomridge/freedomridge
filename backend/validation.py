"""Shared checks for user-supplied names and tags.

The API stored whatever it was given: an empty or whitespace-only username could be created and
could log in, dataset / version / saved-view / token names could be blank or differ from
an existing one only by case or a trailing space, and tags were
stored verbatim — duplicates, "" and "  " included.

Name errors are HTTPException(400) with a plain-string detail: the frontend shows `detail` as the
error message, and a Pydantic 422's list-shaped detail would render as "[object Object]".
"""

from typing import Any, ClassVar

from fastapi import HTTPException
from pydantic import BaseModel, model_validator

NAME_MAX = 255


class KnownKeys(BaseModel):
    """The body of a write that refuses a key it does not take. A plain model drops one without a word, and the write
    then goes further than was asked: a misspelled `excluded_ids` spares nobody. A 400 with a sentence, as above."""

    called: ClassVar[str] = 'This request'
    undone: ClassVar[str] = 'changed'

    @model_validator(mode='before')
    @classmethod
    def _takes_every_key(cls, sent: Any) -> Any:
        unknown = [repr(key) for key in sent if key not in cls.model_fields] if isinstance(sent, dict) else []
        if unknown:
            named = ', '.join(key if len(key) <= 40 else key[:39] + '…' for key in unknown[:3])
            named += f' and {len(unknown) - 3} more' if len(unknown) > 3 else ''
            raise HTTPException(
                status_code=400,
                detail=f"{cls.called} does not take {named}, so nothing is {cls.undone}. "
                f"It takes {', '.join(cls.model_fields)}",
            )
        return sent


def clean_name(value: str, what: str) -> str:
    """`value` without surrounding whitespace; 400 when that leaves nothing or more than NAME_MAX."""
    name = value.strip()
    if not name:
        raise HTTPException(status_code=400, detail=f"{what} must not be empty")
    if len(name) > NAME_MAX:
        raise HTTPException(status_code=400, detail=f"{what} must be at most {NAME_MAX} characters")
    return name


def clean_tags(tags: list[str]) -> list[str]:
    """Tags without surrounding whitespace, empties dropped, duplicates removed (first one kept)."""
    out: list[str] = []
    for tag in tags:
        tag = tag.strip()
        if tag and tag not in out:
            out.append(tag)
    return out
