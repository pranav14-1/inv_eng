from datetime import datetime
from enum import Enum
from typing import Literal

from pydantic import BaseModel, Field


class OrderRequest(BaseModel):
    product_id: int = Field(gt=0)
    quantity: int = Field(default=1, gt=0)
    user_id: str | None = Field(default=None, max_length=128)


class OrderStatus(str, Enum):
    PENDING = "PENDING"
    CONFIRMED = "CONFIRMED"
    REJECTED = "REJECTED"


class OrderAccepted(BaseModel):
    order_id: str
    status: Literal[OrderStatus.PENDING] = OrderStatus.PENDING
    message: str = "Order accepted and is processing."
    replayed: bool = False


class Order(BaseModel):
    order_id: str
    product_id: int | None = None
    user_id: str | None = None
    quantity: int | None = None
    status: OrderStatus
    reason: str | None = None
    accepted_at: datetime | None = None
    processed_at: datetime | None = None


class ErrorBody(BaseModel):
    code: str
    message: str


class StockOut(BaseModel):
    productId: int  # camelCase kept for backward compatibility with the old API
    stock: int


class StockSet(BaseModel):
    stock: int = Field(ge=0)


class ProductCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    stock: int = Field(ge=0)


class Product(BaseModel):
    id: int
    name: str
    stock_db: int
    stock_available: int | None  # live (Redis) value


class ProductStats(BaseModel):
    product_id: int
    stock_db: int
    stock_available: int | None
    confirmed_orders: int
    confirmed_units: int
    rejected_orders: int
    queue: dict[str, int] | None = None
