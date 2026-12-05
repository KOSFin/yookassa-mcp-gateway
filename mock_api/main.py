"""Local in-memory payment demo. Amounts are integer minor units."""

from typing import Annotated, Literal
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel, Field

Amount = Annotated[int, Field(gt=0)]


class PaymentRequest(BaseModel):
    amount: Amount
    description: str = ""


class Payment(PaymentRequest):
    id: str
    receipt_id: str
    status: Literal["succeeded", "refunded"] = "succeeded"


class Receipt(BaseModel):
    id: str
    payment_id: str
    amount: Amount


class RefundRequest(BaseModel):
    payment_id: str


class Refund(RefundRequest):
    id: str
    amount: Amount
    status: Literal["succeeded"] = "succeeded"


def create_demo_api() -> FastAPI:
    # The demo needs no telemetry. FastAPI 0.165 also uses an older OpenTelemetry logging API.
    app = FastAPI(title="Demo Payments", telemetry={"tracing": False, "metrics": False, "logs": False})
    payments = {"demo-1": Payment(id="demo-1", receipt_id="receipt-1", amount=15000, description="Тестовый заказ")}
    receipts = {"receipt-1": Receipt(id="receipt-1", payment_id="demo-1", amount=15000)}

    @app.post("/payments", operation_id="create_payment", status_code=201)
    async def create_payment(body: PaymentRequest) -> Payment:
        payment = Payment(id=str(uuid4()), receipt_id=str(uuid4()), **body.model_dump())
        payments[payment.id] = payment
        receipts[payment.receipt_id] = Receipt(
            id=payment.receipt_id, payment_id=payment.id, amount=payment.amount
        )
        return payment

    @app.get("/payments", operation_id="list_payments")
    async def list_payments(
        status: Literal["succeeded", "refunded"] | None = None,
        limit: Annotated[int, Query(ge=1, le=100)] = 20,
    ) -> list[Payment]:
        return [payment for payment in payments.values() if status is None or payment.status == status][:limit]

    @app.get("/payments/{payment_id}", operation_id="get_payment")
    async def get_payment(payment_id: str) -> Payment:
        if payment_id not in payments:
            raise HTTPException(404, "Payment not found")
        return payments[payment_id]

    @app.get("/receipts/{receipt_id}", operation_id="get_receipt")
    async def get_receipt(receipt_id: str) -> Receipt:
        if receipt_id not in receipts:
            raise HTTPException(404, "Receipt not found")
        return receipts[receipt_id]

    @app.post("/refunds", operation_id="create_refund", status_code=201)
    async def create_refund(body: RefundRequest) -> Refund:
        payment = await get_payment(body.payment_id)
        if payment.status == "refunded":
            raise HTTPException(409, "Payment already refunded")
        payments[payment.id] = payment.model_copy(update={"status": "refunded"})
        return Refund(id=str(uuid4()), payment_id=payment.id, amount=payment.amount)

    return app


app = create_demo_api()
