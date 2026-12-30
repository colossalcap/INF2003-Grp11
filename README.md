# E-Commerce Clickstream and Transaction Analytics

[![Tests](https://github.com/colossalcap/INF2003-Grp11/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/colossalcap/INF2003-Grp11/actions/workflows/tests.yml)

An online store with an analytics dashboard, built on two databases. PostgreSQL handles orders and stock, where every number has to be right. MongoDB handles browsing activity, where there are far more records and speed matters more.

The project comes with about one million rows of sample data and starts with a single command.

![Admin dashboard showing customer segments](docs/screenshots/dashboard.png)

**Built with:** PostgreSQL 15, MongoDB 7, Python 3.11 (FastAPI, SQLAlchemy, Motor), React 18 (Vite, Recharts) and Docker Compose.

Group project for INF2003 Database Design & Implementation, Singapore Institute of Technology, July 2026.

## Contents

- [What it does](#what-it-does)
- [Quick start](#quick-start)
- [How it works](#how-it-works)
- [Database design](#database-design)
- [API](#api)
- [Tests and benchmarks](#tests-and-benchmarks)
- [Configuration](#configuration)
- [Project structure](#project-structure)
- [Troubleshooting](#troubleshooting)
- [Team](#team)

## What it does

**For shoppers:** browse, search and filter 1,197 products, fill a cart and place orders. Stock is checked and deducted in the same transaction as the order, so an item can't be oversold.

**For admins:** a dashboard that answers common business questions.

| Question | Analysis | Database |
|---|---|---|
| Who are the best customers? | RFM segmentation (recency, frequency, monetary value) | PostgreSQL |
| Which products sell together? | Market basket analysis | PostgreSQL |
| What sells most? | Top products and sales by category | PostgreSQL |
| Where do visitors drop out? | Funnel from page view to purchase | MongoDB |
| Is anyone behaving suspiciously? | Alert after 10 cart additions in 60 seconds without a purchase | Both |

| Product catalogue | Conversion funnel |
|---|---|
| ![Product catalogue](docs/screenshots/products.png) | ![Conversion funnel](docs/screenshots/funnel.png) |

## Quick start

You need [Docker Desktop](https://www.docker.com/products/docker-desktop). Everything else runs in containers.

```bash
git clone https://github.com/colossalcap/INF2003-Grp11.git
cd INF2003-Grp11
docker compose up
```

The first start builds the images and loads a sample of the data, which takes about 1.5 minutes once the images are ready. When `ecommerce-data-loader` has exited, open:

| Address | What it is |
|---|---|
| http://localhost:3000 | The store and dashboard |
| http://localhost:8000/docs | Interactive API documentation |

Log in as `user_1` with the password `password123` to see the admin dashboard. `user_2`, `user_3` and so on are ordinary customers with the same password, or you can register your own account.

To make another account an admin:

```bash
docker exec ecommerce-backend python promote_admin.py <username>
```

### Load the full dataset

Copy `.env.example` to `.env`, set `DEMO_MODE=false`, then reset the databases and load again:

```bash
docker compose --profile reset up reset-db
docker compose up -d data-loader
```

| Mode | Customers | Orders | Browsing events | Sessions | Load time |
|---|---|---|---|---|---|
| Sample (default) | about 4,500 | 3,000 | 40,000 | 10,000 | about 1.5 min |
| Full | 20,000 | 33,580 | 760,958 | 120,000 | about 6 min |

The full load took about 19 minutes in an earlier version (same PC, same data). Most of the saving comes from grouping events by session and writing each group to MongoDB in one call.

### Start again with empty databases

The loader only runs on empty databases, so your data survives a restart. To wipe everything and reload:

```bash
docker compose --profile reset up reset-db
docker compose up
```

MongoDB deletes browsing sessions 30 days after they were loaded. If the funnel looks empty, reset and load again.

## How it works

```mermaid
flowchart TD
    UI["React website<br/>port 3000"] -->|"REST with JWT login"| API["FastAPI backend<br/>port 8000"]
    API -->|"orders, stock, accounts"| PG[("PostgreSQL")]
    API -->|"page views, cart actions"| MG[("MongoDB")]
    PG -->|"trigger adds each new order"| OB["Outbox table"]
    OB -->|"background task, every 5 seconds"| MG
```

- **Orders go to PostgreSQL.** The order, its items, the stock change and the outbox record are saved together or not at all. Products are locked while an order is placed, so two shoppers can't buy the last item.
- **Browsing goes to MongoDB.** Each session is one document that collects its own events (the bucket pattern), so recording an event is a single update.
- **The outbox keeps them in sync.** A trigger writes every new order to an outbox table. A background task copies it into a per-customer summary in MongoDB. If the copy fails it is retried, and an order that arrives twice is only counted once.

## Database design

### PostgreSQL

![PostgreSQL entity relationship diagram](docs/ER_Diagram_PostgreSQL.png)

| Table | Purpose |
|---|---|
| `users` | Login accounts, with hashed passwords and a customer or admin role |
| `customers` | Customer details linked to an account |
| `products` | Catalogue, prices and stock (stock can't go below zero) |
| `orders`, `order_items` | Orders and the products in them |
| `outbox` | New orders waiting to be copied to MongoDB |
| `order_audit_log` | Every change to an order's status or total |
| `alerts` | Suspicious activity |

Four triggers in [`backend/triggers.sql`](backend/triggers.sql) do the work that must never be skipped:

| Trigger | Runs | What it does |
|---|---|---|
| `trg_check_stock` | Before an order item is added | Rejects the item if there isn't enough stock |
| `trg_deduct_inventory` | After an order item is added | Reduces the stock |
| `trg_outbox_order` | After an order is created | Queues the order for MongoDB |
| `trg_audit_order` | After an order is changed | Records the old and new values |

### MongoDB

![MongoDB collections diagram](docs/ER_Diagram_MongoDB.png)

| Collection | Pattern | Purpose |
|---|---|---|
| `user_sessions` | Bucket | One document per session, holding its events |
| `session_stats` | Computed | Event counts per session, updated as events arrive |
| `customer_order_summary` | Copy from PostgreSQL | Order count and total spent per customer |
| `funnel_metrics` | Cached | The latest funnel results |

A [combined diagram](docs/ER_Diagram.png) shows both databases together.

## API

Try every endpoint at http://localhost:8000/docs while the project is running.

| Method | Endpoint | Access | Description |
|---|---|---|---|
| `POST` | `/api/auth/register` | Public | Create an account and get a token |
| `POST` | `/api/auth/login` | Public | Log in and get a token |
| `GET` | `/api/auth/me` | Logged in | Your profile |
| `GET` | `/api/products/` | Public | Products, with `page`, `limit`, `category` and `search` |
| `GET` | `/api/products/{id}` | Public | One product |
| `GET` | `/api/products/categories/all` | Public | Category names |
| `POST` | `/api/cart/event` | Logged in | Record a page view, cart addition, checkout or purchase |
| `GET` | `/api/cart/session/{id}` | Logged in | Events in one of your sessions |
| `POST` | `/api/orders/` | Logged in | Place an order |
| `GET` | `/api/orders/` | Logged in | Your orders, or every order for an admin |
| `GET` | `/api/orders/{id}` | Logged in | One order and its items |
| `GET` | `/api/analytics/rfm` | Logged in | Customer segments |
| `GET` | `/api/analytics/market-basket` | Logged in | Products bought together |
| `GET` | `/api/analytics/top-products` | Logged in | Best sellers |
| `GET` | `/api/analytics/sales-by-category` | Logged in | Sales by category |
| `GET` | `/api/analytics/funnel` | Logged in | Conversion funnel |
| `GET` | `/api/analytics/cart-abandonment` | Logged in | Sessions that added to a cart but never checked out |
| `GET` | `/api/analytics/alerts` | Admin | Suspicious activity |
| `GET` | `/api/analytics/audit/{order_id}` | Admin | Changes made to an order |

## Tests and benchmarks

161 checks cover the API, all four triggers, the MongoDB indexes, access rules and error handling. With the project running:

```bash
docker exec ecommerce-backend python tests/test_suite.py
```

GitHub runs the same tests on every push. It also builds the website, checks that a second start doesn't load the data twice, and tries a full reset.

The benchmarks time a bulk insert and an aggregation in MongoDB, and concurrent stock updates and a four-table join in PostgreSQL:

```bash
docker exec ecommerce-backend python benchmark/benchmark_runner.py
```

They save a chart to `backend/benchmark/plots/benchmark_results.png`.

## Configuration

The defaults work without any setup. To change a setting, copy `.env.example` to `.env` and edit it.

| Setting | Default | Purpose |
|---|---|---|
| `DEMO_MODE` | `true` | Load a sample (`true`) or the full dataset (`false`) |
| `JWT_SECRET_KEY` | placeholder | Signs login tokens. Change it for anything but a local demo |
| `JWT_EXPIRE_MINUTES` | `60` | How long a login lasts |
| `FRAUD_EVENT_THRESHOLD` | `10` | Cart additions that trigger an alert |
| `FRAUD_TIME_WINDOW_SECONDS` | `60` | Time window for those additions |
| `OUTBOX_POLL_INTERVAL` | `5` | Seconds between syncs to MongoDB |
| `DEBUG` | `false` | Print every SQL query |

Database names, passwords and the addresses for running without Docker are in `.env.example` too.

## Project structure

```
backend/
  api/             Endpoints: accounts, products, cart, orders, analytics
  services/        SQL analytics, MongoDB operations and the outbox sync
  models/          PostgreSQL tables and MongoDB document types
  tests/           Test suite
  benchmark/       Database benchmarks
  data_loader.py   Loads the CSV files into both databases
  triggers.sql     Tables, indexes and triggers
frontend/src/      React website
data/              Sample data (CSV)
docs/              Diagrams and screenshots
```

The sample data combines two Kaggle datasets: [E-commerce Clickstream and Transaction](https://www.kaggle.com/datasets/waqi786/e-commerce-clickstream-and-transaction-dataset) and [Synthetic E-commerce Transactions + Clickstream 2020–2025](https://www.kaggle.com/datasets/wafaaelhusseini/e-commerce-transactions-clickstream).

## Troubleshooting

| Problem | Fix |
|---|---|
| "Port is already allocated" | Stop whatever is using port 3000, 5432, 8000 or 27017 |
| The website shows no products | Wait for `ecommerce-data-loader` to exit, then refresh |
| "An earlier load did not finish" | Reset the databases, then start again |
| "Admin access required" | Log in as `user_1`, or make your account an admin |

[DOCKER_TROUBLESHOOTING.md](DOCKER_TROUBLESHOOTING.md) covers more Docker problems. New to databases or Docker? [walkthrough.md](walkthrough.md) explains the whole project in plain language, with a glossary.

## Team

Group 11, Team Hanzalians:

- Hanzalah Hisam (team lead)
- Faris Zharfan
- Lucas Leow
- Muhammad Hasan Bin Suwandi
- Muhammad Raees Irfan Bin Ishak
- Muhammad 'Afif Bin Muhd Lotfi Jarhom
