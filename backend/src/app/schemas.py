"""Pydantic request and response models."""

from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    EmailStr,
    Field,
    StringConstraints,
    ValidationInfo,
    field_validator,
)
from pydantic_core import PydanticCustomError

from app.models import ApprovalStatus, TaskStatus

# Bounds the work an anonymous request can ask of the password hasher.
MAX_PASSWORD_LENGTH = 128
MIN_PASSWORD_LENGTH = 8

MAX_PROMPT_LENGTH = 4000
MAX_FEEDBACK_LENGTH = 2000

# EmailStr trims surrounding whitespace; lowercasing makes lookups case-insensitive.
Email = Annotated[EmailStr, AfterValidator(str.lower)]


NewPassword = Annotated[str, Field(min_length=MIN_PASSWORD_LENGTH, max_length=MAX_PASSWORD_LENGTH)]


class RegisterRequest(BaseModel):
    email: Email
    password: NewPassword


class LoginRequest(BaseModel):
    email: Email
    # No minimum: a short wrong password is a failed login, not a validation error.
    password: str = Field(max_length=MAX_PASSWORD_LENGTH)


class ForgotPasswordRequest(BaseModel):
    email: Email


class ResetPasswordRequest(BaseModel):
    token: str  # any text: a malformed one is an invalid link, not a validation error
    new_password: NewPassword


class ChangePasswordRequest(BaseModel):
    current_password: str = Field(max_length=MAX_PASSWORD_LENGTH)
    new_password: NewPassword

    @field_validator("new_password")
    @classmethod
    def require_a_different_password(cls, new_password: str, info: ValidationInfo) -> str:
        if new_password == info.data.get("current_password"):
            raise PydanticCustomError(
                "password_unchanged", "The new password must differ from the current one"
            )
        return new_password


class Detail(BaseModel):
    detail: str


class UserResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    email: str
    created_at: datetime


class TaskCreate(BaseModel):
    prompt: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_PROMPT_LENGTH)
    ]
    # Where the approved email goes. Only this field ever sets the recipient.
    recipient_email: EmailStr


class TaskOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    prompt: str
    recipient_email: str
    status: TaskStatus
    created_at: datetime
    updated_at: datetime


class TaskPage(BaseModel):
    items: list[TaskOut]
    next_cursor: str | None


class ApprovalOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    task_id: UUID
    kind: str
    payload: dict[str, Any]
    status: ApprovalStatus
    feedback: str | None
    decided_by: UUID | None
    decided_at: datetime | None
    created_at: datetime


class ApprovalItem(ApprovalOut):
    """An approval in the inbox, with what the approver needs from its task."""

    task_prompt: str
    recipient_email: str


class ApprovalPage(BaseModel):
    items: list[ApprovalItem]
    next_cursor: str | None


class TaskDetail(TaskOut):
    result: dict[str, Any] | None
    error: str | None
    revision_count: int
    total_input_tokens: int
    total_output_tokens: int
    cost_usd: Decimal
    # Change requests already made, and how many the workflow accepts; one more past
    # the limit ends the task without sending.
    change_request_count: int
    max_change_requests: int
    pending_approval: ApprovalOut | None


class DecisionRequest(BaseModel):
    decision: Literal["approved", "rejected", "changes_requested"]
    feedback: str | None = Field(None, max_length=MAX_FEEDBACK_LENGTH, validate_default=True)

    @field_validator("feedback")
    @classmethod
    def require_feedback_for_changes(cls, feedback: str | None, info: ValidationInfo) -> str | None:
        feedback = (feedback or "").strip() or None
        if feedback is None and info.data.get("decision") == "changes_requested":
            raise ValueError("feedback is required when requesting changes")
        return feedback
