from typing import Annotated

from pydantic import Field

from .base import Contract, Identifier, Sha256, Text, Version


class SourceRef(Contract):
    source_namespace: Text
    source_id: Annotated[str, Field(pattern=r"^S[0-9]{2,}$")]
    revision: Text
    location: Text


class DocumentRef(Contract):
    document_id: Annotated[str, Field(pattern=r"^TIL-[A-Z0-9]+-[0-9]{3,}$")]
    version: Version

    @property
    def key(self) -> str:
        return f"{self.document_id}@{self.version}"

    def fact(self, number: int) -> str:
        if type(number) is not int or number < 1:
            raise ValueError("사실 번호는 1부터 시작합니다")
        return f"{self.key}#{number}"


class StoredTil(DocumentRef):
    drive_file_id: Identifier
    sha256: Sha256
