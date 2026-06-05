from datetime import datetime
from enum import StrEnum
from uuid import UUID

from sqlalchemy import DateTime
from sqlalchemy import Enum as SqlEnum
from sqlalchemy import String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class UserType(StrEnum):
    ADMIN = "ADMIN"
    END_USER = "END_USER"
    DRONE = "DRONE"


class User(Base):
    id: Mapped[UUID] = mapped_column(primary_key=True, server_default=func.gen_random_uuid())
    name: Mapped[str] = mapped_column(String(128), nullable=False, index=True, unique=True)
    ip_address: Mapped[str] = mapped_column(String(45), nullable=False)
    type: Mapped[UserType] = mapped_column(
        SqlEnum(UserType, name="user_types", create_type=True),
        nullable=False,
        server_default=UserType.END_USER.value,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
    )
