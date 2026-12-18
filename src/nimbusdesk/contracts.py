from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

Text = Annotated[str, Field(strict=True, min_length=1, max_length=256)]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class Principal(Contract):
    user_id: Text
    tenant_id: Text
    role: Literal["user", "operator"]


class SearchQuery(Contract):
    query: Annotated[str, Field(min_length=1, max_length=2048)]

    @field_validator("query")
    @classmethod
    def nonblank(cls, value: str) -> str:
        if not value.strip() or len(value.encode()) > 8192:
            raise ValueError("Provide a non-empty query within the UTF-8 input limit")
        return value


class MemoryText(Contract):
    text: Annotated[str, Field(min_length=1, max_length=2048)]

    @field_validator("text")
    @classmethod
    def bounded_text(cls, value: str) -> str:
        if not value.strip() or len(value.encode()) > 8192:
            raise ValueError("Provide a non-empty fact within the UTF-8 input limit")
        return value


class MemoryVersion(Contract):
    version: Annotated[int, Field(gt=0)]


class MemoryUpdate(MemoryText):
    version: Annotated[int, Field(gt=0)]


class MemoryFact(MemoryVersion):
    memory_id: Text
    text: str | None
    deleted: bool

    @model_validator(mode="after")
    def consistent_deletion(self) -> Self:
        if self.deleted != (self.text is None):
            raise ValueError("Deleted facts must be tombstones without text")
        if self.text is not None:
            MemoryText(text=self.text)
        return self


class KnowledgeDocument(Contract):
    document_id: Text
    version: Annotated[int, Field(gt=0)]
    title: Annotated[str, Field(min_length=1, max_length=512)]
    text: Annotated[str, Field(min_length=1, max_length=1_000_000)]
    scope: Literal["public", "tenant", "operator"]
    tenant_id: Text | None
    status: Literal["current", "obsolete"]
    source_kind: Text

    @field_validator("document_id", "title", "text", "source_kind", "tenant_id")
    @classmethod
    def nonblank(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("Provide a non-empty value")
        return value


class Account(Contract):
    tenant_id: Text
    name: str
    plan: str
    region: str
    storage_used_gib: int | float
    storage_limit_gib: int | float


class ServiceStatus(Contract):
    service_id: Text
    region: str
    status: str
    incident_id: str | None
    description: str


class ServiceCatalog(Contract):
    service_ids: list[Text]


class TicketBody(Contract):
    service_id: Text
    subject: Annotated[str, Field(strict=True, min_length=1, max_length=500)]
    description: Annotated[str, Field(strict=True, min_length=1, max_length=10000)]
    priority: Annotated[str, Field(strict=True, min_length=1, max_length=64)]

    @field_validator("service_id", "subject", "description", "priority")
    @classmethod
    def nonblank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Provide text containing non-whitespace characters")
        return value


class Ticket(TicketBody):
    ticket_id: Text
    user_id: Text
    tenant_id: Text
    status: Text


class Confirmation(Contract):
    version: Annotated[int, Field(strict=True, gt=0)]
    body_hash: Annotated[str, Field(strict=True, pattern=r"^[0-9a-f]{64}$")]


class ProposalUpdate(Confirmation):
    body: TicketBody


class Proposal(Contract):
    proposal_id: Text
    version: Annotated[int, Field(strict=True, gt=0)]
    body: TicketBody
    body_hash: str
    status: Literal["awaiting_confirmation", "confirming", "created", "superseded"]
    ticket: Ticket | None
