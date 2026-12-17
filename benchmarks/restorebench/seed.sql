-- restorebench seed data: deterministic, 100,000 rows across two tables.
-- Uses generate_series and md5 of the row number only (no random()), so every run
-- on every machine produces byte-identical table contents and identical checksums.
SET client_min_messages = warning;
BEGIN;

DROP TABLE IF EXISTS orders;
DROP TABLE IF EXISTS customers;

CREATE TABLE customers (
    id          integer PRIMARY KEY,
    email       text    NOT NULL UNIQUE,
    name        text    NOT NULL,
    created_at  timestamptz NOT NULL
);

CREATE TABLE orders (
    id           integer PRIMARY KEY,
    customer_id  integer NOT NULL REFERENCES customers(id),
    amount_cents integer NOT NULL,
    status       text    NOT NULL,
    note         text    NOT NULL,
    created_at   timestamptz NOT NULL
);

-- 20,000 customers
INSERT INTO customers (id, email, name, created_at)
SELECT i,
       'user' || i || '@example.test',
       'Customer ' || substr(md5('name' || i), 1, 12),
       timestamptz '2025-01-01 00:00:00+00' + (i * interval '37 seconds')
FROM generate_series(1, 20000) AS s(i);

-- 80,000 orders
INSERT INTO orders (id, customer_id, amount_cents, status, note, created_at)
SELECT i,
       ((i * 7919) % 20000) + 1,
       ((i::bigint * 104729) % 100000)::integer,
       (ARRAY['pending', 'paid', 'shipped', 'refunded'])[(i % 4) + 1],
       md5('order' || i) || md5('note' || i),
       timestamptz '2025-01-01 00:00:00+00' + (i * interval '11 seconds')
FROM generate_series(1, 80000) AS s(i);

CREATE INDEX orders_customer_id_idx ON orders (customer_id);

COMMIT;

ANALYZE customers;
ANALYZE orders;
