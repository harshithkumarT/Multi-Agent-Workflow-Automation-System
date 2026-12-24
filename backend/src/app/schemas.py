"""Pydantic request and response models."""

from datetime import datetime
from typing import Annotated
from uuid import UUID

from pydantic import AfterValidator, BaseModel, ConfigDict, EmailStr, Field

# Bounds the work an anonymous request can ask of the password hasher.
MAX_PASSWORD_LENGTH = 128
MIN_PASSWORD_LENGTH = 8

# EmailStr trims surrounding whitespace; lowercasing makes lookups case-insensitive.
Email = Annotated[EmailStr, AfterValidator(str.lower)]


class RegisterRequest(BaseModel):
    email: Email
    password: str = Field(min_length=MIN_PASSWORD_LENGTH, max_length=MAX_PASSWORD_LENGTH)


class LoginRequest(BaseModel):
    email: Email
    # No minimum: a short wrong password is a failed login, not a validation error.
    password: str = Field(max_length=MAX_PASSWORD_LENGTH)


class UserResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    email: str
    created_at: datetime
