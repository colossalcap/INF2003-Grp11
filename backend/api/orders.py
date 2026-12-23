"""
============================================================
INF2003 Group 11 — Orders API
Order creation in PostgreSQL (transactional),
which triggers inventory check, deduction, and outbox events.
============================================================
"""

from collections import Counter
from typing import List
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Query as OrmQuery, Session

from models.relational import get_db, User, Customer, Product, Order, OrderItem
from api.auth import get_current_user, new_customer

router = APIRouter()


class OrderItemPayload(BaseModel):
    product_id: str
    quantity: int = Field(gt=0)


class CreateOrderPayload(BaseModel):
    items: List[OrderItemPayload]


def _order_summary(order: Order) -> dict:
    return {
        "order_id": str(order.order_id),
        "customer_id": str(order.customer_id),
        "order_date": order.order_date.isoformat() if order.order_date else None,
        "total_amount": order.total_amount,
        "status": order.status,
    }


def _visible_orders(db: Session, user: User) -> OrmQuery:
    """Admins can see every order, customers only their own."""
    query = db.query(Order)
    if user.role != "admin":
        query = query.join(Order.customer).filter(Customer.user_id == user.user_id)
    return query


@router.post("/")
def create_order(
    payload: CreateOrderPayload,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Create a new order (PostgreSQL transaction).
    Steps:
    1. Find or create customer record linked to this user.
    2. Lock the products, then validate them and their stock.
    3. Create Order + OrderItems (triggers fire: stock check, deduction, outbox).
    """
    if not payload.items:
        raise HTTPException(status_code=400, detail="Order must contain at least one item.")

    customer = db.query(Customer).filter(Customer.user_id == current_user.user_id).first()
    if not customer:
        customer = new_customer(current_user)
        db.add(customer)

    # The row locks make concurrent orders for the same product wait their turn.
    # Locking in a fixed order prevents deadlocks between overlapping orders.
    requested = Counter()
    for item in payload.items:
        requested[item.product_id] += item.quantity
    locked = (
        db.query(Product)
        .filter(Product.product_id.in_(requested))
        .order_by(Product.product_id)
        .with_for_update()
    )
    products = {p.product_id: p for p in locked}

    for product_id, quantity in requested.items():
        product = products.get(product_id)
        if not product:
            raise HTTPException(status_code=404, detail=f"Product {product_id} not found.")
        if product.stock_quantity < quantity:
            raise HTTPException(
                status_code=400,
                detail=f"Insufficient stock for {product_id}. "
                       f"Available: {product.stock_quantity}, Requested: {quantity}",
            )

    created_items = [
        {
            "product_id": item.product_id,
            "quantity": item.quantity,
            "unit_price": products[item.product_id].unit_price,
            "line_total": round(products[item.product_id].unit_price * item.quantity, 2),
        }
        for item in payload.items
    ]
    total_amount = sum(products[i.product_id].unit_price * i.quantity for i in payload.items)

    order = Order(
        customer=customer,
        total_amount=round(total_amount, 2),
        status="confirmed",
        items=[OrderItem(product_id=i.product_id, quantity=i.quantity) for i in payload.items],
    )
    try:
        db.add(order)
        db.commit()  # Triggers check and deduct stock, and write the outbox event
    except SQLAlchemyError as e:
        # Log the real error server-side, return sanitized message to client
        print(f"[ERROR] Order creation failed: {e}")
        raise HTTPException(status_code=500, detail="Order creation failed. Please try again.")

    return {
        "order_id": str(order.order_id),
        "customer_id": str(order.customer_id),
        "total_amount": order.total_amount,
        "status": order.status,
        "items": created_items,
    }


@router.get("/{order_id}")
def get_order(
    order_id: UUID,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Get details of a specific order with its items."""
    order = _visible_orders(db, current_user).filter(Order.order_id == order_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found.")

    return {
        **_order_summary(order),
        "items": [
            {
                "product_id": item.product_id,
                "quantity": item.quantity,
                "unit_price": item.product.unit_price,
            }
            for item in order.items
        ],
    }


@router.get("/")
def list_orders(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
):
    """List recent orders: your own, or everyone's for an admin."""
    query = _visible_orders(db, current_user)
    orders = query.order_by(Order.order_date.desc()).offset((page - 1) * limit).limit(limit)

    return {
        "total": query.count(),
        "page": page,
        "orders": [_order_summary(o) for o in orders],
    }
