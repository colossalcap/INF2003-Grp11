"""
Data Loader — Dual-Database CSV Ingestion Pipeline.
=====================================================

One-shot service: reads 6 CSV files → loads into PostgreSQL (ACID) + MongoDB (BASE).

PERFORMANCE OPTIMIZATIONS:
  1. BATCH MONGODB: Events grouped by session in memory, pushed via
     $push: { $each: [...] }, one round-trip per session instead of per event.
  2. NROWS SAMPLING: DEMO_MODE reads first N rows only (no data wasted).
  3. SHARED BCRYPT HASH: Computed once outside loop (saves ~83 min).
  4. BULK INSERTS: Sessions via insert_many(ordered=False).

DEMO_MODE: Controlled by env var (from .env or docker-compose.yml).
  Demo (~1.5m): 2K customers, 1.2K products, 3K orders, 40K events
  Full (~6m):  20K customers, 1.2K products, 33.6K orders, 761K events
"""

import asyncio
import os
import re
import sys
import uuid
from datetime import datetime
from pathlib import Path
from collections import defaultdict

import pandas as pd
from passlib.context import CryptContext
from pymongo import MongoClient

from config import settings
from models.relational import (
    SessionLocal, engine, Base, Customer, Product, Order, OrderItem, User,
)
from models.nosql_schemas import ActionType
from services.nosql_service import compute_all_session_stats, get_mongo_db, init_mongo_indexes

# ============================================================
# CONFIGURATION — Toggle demo mode for fast lecturer setup
# Set DEMO_MODE env var (in .env or docker-compose) to "true" or "false"
# ============================================================
DEMO_MODE = os.getenv("DEMO_MODE", "true").lower() in ("true", "1", "yes")

# Row limits in demo mode (full dataset if DEMO_MODE=False)
DEMO_CUSTOMERS = 2000       # Full: 20,000
DEMO_PRODUCTS = None        # Full: 1,197 (always load all — tiny)
DEMO_ORDERS = 3000          # Full: 33,580
DEMO_CLICKSTREAM_EVENTS = 40000  # Full: 760,958
DEMO_SESSIONS = 10000       # Full: 120,000


def _nrows(demo_limit):
    """Return nrows for pd.read_csv based on DEMO_MODE."""
    return demo_limit if DEMO_MODE else None


# Resolve data directory: backend/data_loader.py -> project_root/data/
DATA_DIR = Path(__file__).resolve().parent.parent / "data"


# ============================================================
# PostgreSQL Loader
# ============================================================
def load_customers_postgres(batch_size: int = 1000):
    """Load customers.csv into PostgreSQL."""
    filepath = DATA_DIR / "customers.csv"
    if not filepath.exists():
        print(f"[WARN] {filepath} not found. Skipping customers.", flush=True)
        return 0

    df = pd.read_csv(filepath, nrows=_nrows(DEMO_CUSTOMERS))
    db = SessionLocal()
    count = 0

    # Pre-compute the shared password hash (bcrypt is slow, do once!)
    pwd_ctx = CryptContext(schemes=['bcrypt'], deprecated='auto')
    SHARED_PASSWORD_HASH = pwd_ctx.hash('password123')

    try:
        for _, row in df.iterrows():
            csv_id = int(row['customer_id'])

            # Create or find User for authentication (must exist BEFORE Customer for FK)
            user = db.query(User).filter_by(username=f"user_{csv_id}").first()
            if not user:
                user = User(
                    username=f"user_{csv_id}",
                    email=str(row.get("email", f"user{csv_id}@example.com")),
                    password_hash=SHARED_PASSWORD_HASH,
                    display_name=str(row.get("name", f"User {csv_id}")),
                    role="admin" if csv_id == 1 else "customer",
                )
                db.add(user)
                db.flush()  # Get user_id for the Customer FK below

            # Create Customer linked to this User
            customer = Customer(
                customer_id=str(uuid.uuid4()),
                user_id=user.user_id,
                country_code=str(row.get("country", "XX"))[:3],
                opt_in_status=str(row.get("marketing_opt_in", "True")).lower() == "true",
            )
            db.add(customer)

            count += 1
            if count % batch_size == 0:
                db.commit()
                print(f"  Loaded {count} customers...", flush=True)

        db.commit()
        print(f"[OK] Loaded {count} customers into PostgreSQL.", flush=True)
    except Exception as e:
        db.rollback()
        print(f"[ERROR] Error loading customers: {e}", flush=True)
        raise
    finally:
        db.close()

    return count


def load_products_postgres(batch_size: int = 1000):
    """Load products.csv into PostgreSQL."""
    filepath = DATA_DIR / "products.csv"
    if not filepath.exists():
        print(f"[WARN] {filepath} not found. Skipping products.", flush=True)
        return 0

    df = pd.read_csv(filepath, nrows=_nrows(DEMO_PRODUCTS))
    db = SessionLocal()
    count = 0

    try:
        for _, row in df.iterrows():
            existing = db.query(Product).filter_by(product_id=str(row["product_id"])).first()
            if existing:
                continue

            raw_name = str(row.get("name", f"Product {row['product_id']}"))
            # Strip trailing number (e.g. "SSD MediumBlue 149" → "SSD MediumBlue")
            clean_name = re.sub(r'\s+\d+$', '', raw_name)

            product = Product(
                product_id=str(row["product_id"]),
                name=clean_name,
                category=str(row.get("category", "Uncategorized")),
                unit_price=float(row.get("price_usd", 0)),
                stock_quantity=1000,  # Default stock
            )
            db.add(product)
            count += 1

            if count % batch_size == 0:
                db.commit()
                print(f"  Loaded {count} products...", flush=True)

        db.commit()
        print(f"[OK] Loaded {count} products into PostgreSQL.", flush=True)
    except Exception as e:
        db.rollback()
        print(f"[ERROR] Error loading products: {e}", flush=True)
        raise
    finally:
        db.close()

    return count


def load_orders_postgres(batch_size: int = 500):
    """Load orders.csv and order_items.csv into PostgreSQL."""
    orders_path = DATA_DIR / "orders.csv"
    items_path = DATA_DIR / "order_items.csv"

    if not orders_path.exists():
        print(f"[WARN] {orders_path} not found. Skipping orders.", flush=True)
        return 0

    df_orders = pd.read_csv(orders_path, nrows=_nrows(DEMO_ORDERS))
    df_items = pd.read_csv(items_path) if items_path.exists() else None
    # If we sampled orders, filter items to only those orders
    if DEMO_MODE and df_items is not None:
        valid_order_ids = set(df_orders["order_id"].astype(str))
        df_items = df_items[df_items["order_id"].astype(str).isin(valid_order_ids)]

    db = SessionLocal()
    count = 0

    # Pre-compute shared password hash
    pwd_ctx = CryptContext(schemes=['bcrypt'], deprecated='auto')
    SHARED_HASH = pwd_ctx.hash('password123')

    try:
        # Map each CSV customer_id to a PostgreSQL UUID customer.
        # Strategy: look up the User (created by load_customers_postgres),
        # then find the Customer already linked to that User via user_id FK.
        csv_customer_ids = df_orders["customer_id"].unique()
        existing_customers = {}

        for cid in csv_customer_ids:
            int_cid = int(cid)

            # Find or create User
            existing_user = db.query(User).filter_by(username=f"user_{int_cid}").first()
            if not existing_user:
                existing_user = User(
                    username=f"user_{int_cid}",
                    email=f"user{int_cid}@ecommerce.local",
                    password_hash=SHARED_HASH,
                    display_name=f"Customer {int_cid}",
                    role="admin" if int_cid == 1 else "customer",
                )
                db.add(existing_user)
                db.flush()

            # Find existing Customer linked to this User (from load_customers_postgres)
            cust = db.query(Customer).filter(Customer.user_id == existing_user.user_id).first()
            if cust:
                existing_customers[int_cid] = cust.customer_id
            else:
                # Create a new Customer linked to the User
                new_cust = Customer(
                    customer_id=str(uuid.uuid4()),
                    user_id=existing_user.user_id,
                    country_code="XX",
                    opt_in_status=True,
                )
                db.add(new_cust)
                db.flush()
                existing_customers[int_cid] = new_cust.customer_id

        db.commit()

        # Running stock, to skip items that would oversell. The inventory trigger
        # updates the products table itself, so nothing is deducted here.
        stock = dict(db.query(Product.product_id, Product.stock_quantity).all())

        # Load orders
        for _, row in df_orders.iterrows():
            csv_cid = int(row["customer_id"])
            cust_uuid = existing_customers.get(csv_cid)
            if not cust_uuid:
                continue

            order = Order(
                order_id=str(uuid.uuid4()),
                customer_id=cust_uuid,
                order_date=pd.to_datetime(row["order_time"]),
                total_amount=float(row.get("total_usd", 0)),
                status="confirmed",
            )
            db.add(order)
            db.flush()

            # Load order items for this order
            if df_items is not None:
                order_items = df_items[df_items["order_id"] == row["order_id"]]
                for _, item_row in order_items.iterrows():
                    product_id = str(int(item_row["product_id"]))
                    quantity = int(item_row.get("quantity", 1))
                    if stock.get(product_id, 0) >= quantity:
                        db.add(OrderItem(
                            order_id=order.order_id,
                            product_id=product_id,
                            quantity=quantity,
                        ))
                        stock[product_id] -= quantity

            count += 1
            if count % batch_size == 0:
                db.commit()
                print(f"  Loaded {count} orders...", flush=True)

        db.commit()
        print(f"[OK] Loaded {count} orders into PostgreSQL.", flush=True)
    except Exception as e:
        db.rollback()
        print(f"[ERROR] Error loading orders: {e}", flush=True)
        raise
    finally:
        db.close()

    return count


# ============================================================
# MongoDB Loader (BATCH-OPTIMIZED)
# ============================================================
async def load_clickstream_to_mongo(batch_size: int = 5000):
    """
    Load clickstream events from clickstream_events.csv and sessions.csv into MongoDB.
    Uses the Bucket Pattern (user_sessions collection).

    OPTIMIZED: Uses $push with $each to batch all events per session
    into a SINGLE MongoDB operation, instead of one call per event.
    Sessions are bulk-inserted with insert_many (unordered, ignore dupes).
    """
    events_path = DATA_DIR / "clickstream_events.csv"
    sessions_path = DATA_DIR / "sessions.csv"

    if not events_path.exists() and not sessions_path.exists():
        print("[WARN] No clickstream files found. Skipping MongoDB load.", flush=True)
        return 0

    # The per-session updates below look documents up by (customer_id, session_id),
    # so make sure the index exists even if the backend has not started yet.
    await init_mongo_indexes()

    db = await get_mongo_db()
    total_count = 0

    # ----------------------------------------------------------
    # Phase 1: Bulk-insert session documents
    # ----------------------------------------------------------
    if sessions_path.exists():
        df_sessions = pd.read_csv(sessions_path, nrows=_nrows(DEMO_SESSIONS))
        session_docs = []
        seen = set()

        for _, row in df_sessions.iterrows():
            sid = str(row["session_id"])
            cid = str(row["customer_id"])
            key = (cid, sid)
            if key in seen:
                continue
            seen.add(key)
            now = datetime.utcnow()
            session_docs.append({
                "customer_id": cid,
                "session_id": sid,
                "events": [],
                "event_count": 0,
                "start_time": now,
                "end_time": now,
                "flagged": False,
            })

        if session_docs:
            try:
                result = await db.user_sessions.insert_many(session_docs, ordered=False)
                total_count += len(result.inserted_ids)
                print(f"  Bulk-inserted {len(result.inserted_ids)} session documents.", flush=True)
            except Exception:
                # Duplicate key errors are fine — sessions may already exist
                print("  Sessions exist, skipping bulk insert.", flush=True)

    # ----------------------------------------------------------
    # Phase 2: Batch-load events grouped by session
    # ----------------------------------------------------------
    if events_path.exists():
        print("  Reading clickstream events...", flush=True)
        df_events = pd.read_csv(events_path, nrows=_nrows(DEMO_CLICKSTREAM_EVENTS))
        print(f"  Grouping {len(df_events)} events by session...", flush=True)

        # Map CSV event types to ActionType
        type_map = {
            "page_view": ActionType.PAGE_VIEW.value,
            "add_to_cart": ActionType.ADD_TO_CART.value,
            "checkout": ActionType.CHECKOUT.value,
            "purchase": ActionType.PURCHASE.value,
            "remove_from_cart": ActionType.PAGE_VIEW.value,
        }

        # Group events by (customer_id, session_id) in memory
        session_events: dict = defaultdict(list)

        # The events file has no customer column, so look it up in sessions.csv
        session_customer: dict = {}  # session_id -> customer_id
        if sessions_path.exists():
            df_owners = pd.read_csv(sessions_path, usecols=["session_id", "customer_id"], dtype=str)
            session_customer = dict(zip(df_owners["session_id"], df_owners["customer_id"]))

        for _, row in df_events.iterrows():
            event_type_str = str(row.get("event_type", "page_view")).lower()
            action_type = type_map.get(event_type_str, ActionType.PAGE_VIEW.value)
            product_id = str(int(row["product_id"])) if pd.notna(row.get("product_id")) else None
            session_id = str(row["session_id"])

            session_events[session_id].append({
                "action_type": action_type,
                "product_id": product_id,
                "timestamp": datetime.utcnow(),
            })

        # Batch-write: one update_one per session with $push + $each
        event_count = 0
        sessions_processed = 0

        for session_id, events in session_events.items():
            customer_id = session_customer.get(session_id, "unknown")
            n = len(events)

            await db.user_sessions.update_one(
                {"customer_id": customer_id, "session_id": session_id},
                {
                    "$push": {"events": {"$each": events}},
                    "$inc": {"event_count": n},
                    "$set": {"end_time": datetime.utcnow()},
                    "$setOnInsert": {"start_time": datetime.utcnow(), "flagged": False},
                },
                upsert=True,
            )

            event_count += n
            sessions_processed += 1

            if sessions_processed % batch_size == 0:
                print(f"  Batched {event_count} events across {sessions_processed} sessions...", flush=True)

        print(f"[OK] Loaded {event_count} clickstream events across {sessions_processed} sessions.", flush=True)

        print("  Computing pre-aggregated session_stats (Computed Pattern)...", flush=True)
        stats_count = await compute_all_session_stats()
        print(f"[OK] Populated session_stats for {stats_count} sessions.", flush=True)
        total_count += event_count

    return total_count


# ============================================================
# Main Loader
# ============================================================
def customers_loaded() -> bool:
    """The loader starts with the customers, and user_1 is the first of them."""
    with SessionLocal() as db:
        return db.query(User).filter_by(username="user_1").first() is not None


def load_finished() -> bool:
    """The loader ends with session_stats, so look for a session from the events file there."""
    first_event = pd.read_csv(DATA_DIR / "clickstream_events.csv", nrows=1, dtype=str)
    with MongoClient(settings.MONGO_URI) as client:
        stats = client[settings.MONGO_DB].session_stats
        return stats.find_one({"session_id": first_event["session_id"][0]}) is not None


def run_data_loader():
    """Run the full data ingestion pipeline."""
    mode_str = "DEMO MODE (fast)" if DEMO_MODE else "FULL DATASET (slow)"
    print("=" * 60, flush=True)
    print(f"[DATA LOADER] E-Commerce Data Loader — {mode_str}", flush=True)
    print("=" * 60, flush=True)

    # Ensure PostgreSQL tables exist before loading
    print("\n--- Initializing PostgreSQL tables ---", flush=True)
    Base.metadata.create_all(bind=engine)
    print("[OK] Tables ensured.", flush=True)

    # Loading twice would duplicate the customers, orders and events
    if customers_loaded():
        if load_finished():
            print("[OK] The data is already loaded. Reset the databases first to load it again.", flush=True)
            return
        sys.exit("[ERROR] An earlier load did not finish. Reset the databases, then load again.")

    print("\n--- PostgreSQL: Customers ---", flush=True)
    load_customers_postgres()

    print("\n--- PostgreSQL: Products ---", flush=True)
    load_products_postgres()

    print("\n--- PostgreSQL: Orders & Order Items ---", flush=True)
    load_orders_postgres()

    print("\n--- MongoDB: Clickstream Events ---", flush=True)
    asyncio.run(load_clickstream_to_mongo())

    print("\n" + "=" * 60, flush=True)
    print("[OK] Data loading complete!", flush=True)
    print("=" * 60, flush=True)


if __name__ == "__main__":
    run_data_loader()
