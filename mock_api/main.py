"""Local in-memory payment demo API. Amounts are integer minor units (kopecks)."""

from typing import Annotated, Any, Literal
from uuid import uuid4

from fastapi import FastAPI, Header, HTTPException, Query
from pydantic import BaseModel, Field

Amount = Annotated[int, Field(gt=0)]
PaymentStatus = Literal["succeeded", "pending", "refunded"]


class PaymentRequest(BaseModel):
    amount: Amount
    description: str = ""


class Payment(PaymentRequest):
    id: str
    receipt_id: str
    status: PaymentStatus = "succeeded"


class Receipt(BaseModel):
    id: str
    payment_id: str
    amount: Amount


class RefundRequest(BaseModel):
    payment_id: str
    reason: str = ""


class Refund(RefundRequest):
    id: str
    amount: Amount
    status: Literal["succeeded"] = "succeeded"


class CustomRouteSpec(BaseModel):
    path: str
    operation_id: str
    summary: str = ""
    tag: str = "Dynamic"
    sample_response: dict[str, Any] | list[Any] = Field(default_factory=lambda: {"ok": True})


def create_demo_api() -> FastAPI:
    # The demo needs no telemetry. FastAPI 0.165 also uses an older OpenTelemetry logging API.
    app = FastAPI(
        title="Demo Payments API",
        version="0.2.0",
        telemetry={"tracing": False, "metrics": False, "logs": False},
    )

    payments: dict[str, Payment] = {}
    receipts: dict[str, Receipt] = {}
    refunds: dict[str, Refund] = {}
    idempotency_cache: dict[str, Payment] = {}
    extra_routes_enabled = False

    def seed() -> None:
        payments.clear()
        receipts.clear()
        refunds.clear()
        idempotency_cache.clear()
        payments.update(
            {
                "demo-1": Payment(
                    id="demo-1",
                    receipt_id="receipt-1",
                    amount=15000,
                    description="Подписка Pro",
                    status="succeeded",
                ),
                "demo-2": Payment(
                    id="demo-2",
                    receipt_id="receipt-2",
                    amount=4900,
                    description="Доставка заказа #42",
                    status="succeeded",
                ),
                "demo-3": Payment(
                    id="demo-3",
                    receipt_id="receipt-3",
                    amount=9900,
                    description="Ожидание оплаты",
                    status="pending",
                ),
            }
        )
        receipts.update(
            {
                "receipt-1": Receipt(id="receipt-1", payment_id="demo-1", amount=15000),
                "receipt-2": Receipt(id="receipt-2", payment_id="demo-2", amount=4900),
                "receipt-3": Receipt(id="receipt-3", payment_id="demo-3", amount=9900),
            }
        )

    seed()

    @app.post("/payments", operation_id="create_payment", tags=["Payments"], status_code=201)
    async def create_payment(
        body: PaymentRequest,
        idempotence_key: str | None = Header(default=None, alias="Idempotence-Key"),
    ) -> Payment:
        """Create a new test payment and associated receipt."""
        if idempotence_key and idempotence_key in idempotency_cache:
            return idempotency_cache[idempotence_key]
        payment = Payment(id=str(uuid4()), receipt_id=str(uuid4()), **body.model_dump())
        payments[payment.id] = payment
        receipts[payment.receipt_id] = Receipt(
            id=payment.receipt_id, payment_id=payment.id, amount=payment.amount
        )
        if idempotence_key:
            idempotency_cache[idempotence_key] = payment
        return payment

    @app.get("/payments", operation_id="list_payments", tags=["Payments"])
    async def list_payments(
        status: PaymentStatus | None = None,
        limit: Annotated[int, Query(ge=1, le=100)] = 20,
    ) -> list[Payment]:
        """List payments optionally filtered by status."""
        return [payment for payment in payments.values() if status is None or payment.status == status][:limit]

    @app.get("/payments/{payment_id}", operation_id="get_payment", tags=["Payments"])
    async def get_payment(payment_id: str) -> Payment:
        """Get payment details by ID."""
        if payment_id not in payments:
            raise HTTPException(404, "Payment not found")
        return payments[payment_id]

    @app.post("/payments/{payment_id}/capture", operation_id="capture_payment", tags=["Payments"])
    async def capture_payment(payment_id: str) -> Payment:
        """Capture a pending payment and mark it succeeded."""
        payment = await get_payment(payment_id)
        if payment.status != "pending":
            raise HTTPException(409, f"Cannot capture payment in status {payment.status}")
        updated = payment.model_copy(update={"status": "succeeded"})
        payments[payment.id] = updated
        return updated

    @app.get("/receipts/{receipt_id}", operation_id="get_receipt", tags=["Receipts"])
    async def get_receipt(receipt_id: str) -> Receipt:
        """Get fiscal receipt by ID."""
        if receipt_id not in receipts:
            raise HTTPException(404, "Receipt not found")
        return receipts[receipt_id]

    @app.post("/refunds", operation_id="create_refund", tags=["Refunds"], status_code=201)
    async def create_refund(body: RefundRequest) -> Refund:
        """Refund a succeeded payment."""
        payment = await get_payment(body.payment_id)
        if payment.status != "succeeded":
            raise HTTPException(409, f"Cannot refund payment in status {payment.status}")
        payments[payment.id] = payment.model_copy(update={"status": "refunded"})
        refund = Refund(
            id=str(uuid4()),
            payment_id=payment.id,
            amount=payment.amount,
            reason=body.reason,
        )
        refunds[refund.id] = refund
        return refund

    @app.get("/refunds", operation_id="list_refunds", tags=["Refunds"])
    async def list_refunds(payment_id: str | None = None) -> list[Refund]:
        """List created refunds optionally filtered by payment_id."""
        return [r for r in refunds.values() if payment_id is None or r.payment_id == payment_id]

    @app.post("/_demo/enable-extra-routes", include_in_schema=False)
    async def enable_extra_routes() -> dict[str, object]:
        nonlocal extra_routes_enabled
        if not extra_routes_enabled:
            @app.get("/currencies", operation_id="list_currencies", tags=["Reference"])
            async def list_currencies() -> list[str]:
                """List supported settlement currencies."""
                return ["RUB", "USD", "EUR"]

            @app.get("/stats/summary", operation_id="get_payment_summary", tags=["Analytics"])
            async def get_payment_summary() -> dict[str, int]:
                """Get aggregated payment counts and total succeeded amount."""
                succeeded = [p for p in payments.values() if p.status == "succeeded"]
                return {
                    "total_payments": len(payments),
                    "succeeded_count": len(succeeded),
                    "succeeded_amount": sum(p.amount for p in succeeded),
                    "refunds_count": len(refunds),
                }

            app.openapi_schema = None
            extra_routes_enabled = True
        return {"enabled": True, "added_operations": ["list_currencies", "get_payment_summary"]}

    @app.post("/_demo/add-custom-route", include_in_schema=False)
    async def add_custom_route(spec: CustomRouteSpec) -> dict[str, Any]:
        if not spec.path.startswith("/") or "?" in spec.path or "#" in spec.path:
            raise HTTPException(400, "Invalid route path")
        existing_paths = {getattr(r, "path", None) for r in app.routes}
        existing_ops = {getattr(r, "operation_id", None) for r in app.routes}
        if spec.path in existing_paths:
            raise HTTPException(409, f"Route already exists: {spec.path}")
        if spec.operation_id in existing_ops:
            raise HTTPException(409, f"Operation ID already exists: {spec.operation_id}")

        payload = spec.sample_response
        desc = spec.summary or f"Dynamic endpoint {spec.path}"

        @app.get(spec.path, operation_id=spec.operation_id, tags=[spec.tag], summary=desc)
        async def _dynamic_route() -> dict[str, Any] | list[Any]:
            return payload

        app.openapi_schema = None
        return {"added": True, "path": spec.path, "operation_id": spec.operation_id}

    @app.post("/_demo/reset", include_in_schema=False)
    async def reset_demo() -> dict[str, str]:
        seed()
        return {"status": "reset"}

    return app


app = create_demo_api()
