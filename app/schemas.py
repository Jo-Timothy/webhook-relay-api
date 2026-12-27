from datetime import datetime
from pydantic import BaseModel, EmailStr, Field


class OrderPayload(BaseModel):
    order_id: str = Field(..., min_length=1, description="ID unik order")
    customer_email: EmailStr
    amount: float = Field(..., gt=0, description="Nominal order harus lebih dari 0")
    currency: str = Field(default="USD", min_length=3, max_length=3)
    created_at: datetime