-- ShopManager Stage 1 schema
-- Run this whole file once in the Supabase SQL Editor.
-- MULTI-TENANT RULE: every table except shops carries shop_phone,
-- and the app filters every query by shop_phone.

-- ---------------------------------------------------------
-- 1. SHOPS
-- ---------------------------------------------------------
CREATE TABLE IF NOT EXISTS shops (
    shop_phone              TEXT PRIMARY KEY,
    shop_name               TEXT,
    created_at              TIMESTAMPTZ DEFAULT NOW(),
    trial_end               TIMESTAMPTZ DEFAULT (NOW() + INTERVAL '7 days'),
    is_paid                 BOOLEAN DEFAULT FALSE,
    subscription_expiry     TIMESTAMPTZ,
    paystack_customer_code  TEXT,
    paystack_email          TEXT
);

-- ---------------------------------------------------------
-- 2. PRODUCTS
-- ---------------------------------------------------------
CREATE TABLE IF NOT EXISTS products (
    id            SERIAL PRIMARY KEY,
    shop_phone    TEXT NOT NULL,
    product_name  TEXT NOT NULL,
    quantity      INT NOT NULL DEFAULT 0,
    buy_price     INT NOT NULL DEFAULT 0,
    sell_price    INT NOT NULL DEFAULT 0
);

-- ---------------------------------------------------------
-- 3. SALES
-- ---------------------------------------------------------
CREATE TABLE IF NOT EXISTS sales (
    id             SERIAL PRIMARY KEY,
    shop_phone     TEXT NOT NULL,
    product_name   TEXT NOT NULL,
    quantity       INT NOT NULL DEFAULT 0,
    total_amount   INT NOT NULL DEFAULT 0,
    profit         INT NOT NULL DEFAULT 0,
    sale_type      TEXT NOT NULL DEFAULT 'cash'
                   CHECK (sale_type IN ('cash', 'credit')),
    customer_name  TEXT,
    sale_date      DATE DEFAULT CURRENT_DATE
);

-- ---------------------------------------------------------
-- 4. DEBTORS
-- ---------------------------------------------------------
CREATE TABLE IF NOT EXISTS debtors (
    id            SERIAL PRIMARY KEY,
    shop_phone    TEXT NOT NULL,
    customer_name TEXT NOT NULL,
    amount_owing  INT NOT NULL DEFAULT 0,
    updated_at    TIMESTAMPTZ DEFAULT NOW()
);

-- ---------------------------------------------------------
-- 5. DEBTOR PAYMENTS
-- ---------------------------------------------------------
CREATE TABLE IF NOT EXISTS debtor_payments (
    id             SERIAL PRIMARY KEY,
    shop_phone     TEXT NOT NULL,
    customer_name  TEXT NOT NULL,
    amount_paid    INT NOT NULL DEFAULT 0,
    balance_after  INT NOT NULL DEFAULT 0,
    created_at     TIMESTAMPTZ DEFAULT NOW()
);

-- ---------------------------------------------------------
-- 6. PAYMENTS (Paystack subscription payments)
-- ---------------------------------------------------------
CREATE TABLE IF NOT EXISTS payments (
    id            SERIAL PRIMARY KEY,
    shop_phone    TEXT NOT NULL,
    paystack_ref  TEXT,
    amount        INT NOT NULL DEFAULT 0,
    status        TEXT NOT NULL DEFAULT 'pending',
    created_at    TIMESTAMPTZ DEFAULT NOW(),
    paid_at       TIMESTAMPTZ
);

-- ---------------------------------------------------------
-- INDEXES
-- ---------------------------------------------------------
CREATE INDEX IF NOT EXISTS idx_products_shop
    ON products (shop_phone);

CREATE UNIQUE INDEX IF NOT EXISTS uq_products_shop_name
    ON products (shop_phone, LOWER(product_name));

CREATE INDEX IF NOT EXISTS idx_sales_shop
    ON sales (shop_phone);

CREATE INDEX IF NOT EXISTS idx_sales_shop_date
    ON sales (shop_phone, sale_date);

CREATE INDEX IF NOT EXISTS idx_debtors_shop
    ON debtors (shop_phone);

CREATE UNIQUE INDEX IF NOT EXISTS uq_debtors_shop_name
    ON debtors (shop_phone, LOWER(customer_name));

CREATE INDEX IF NOT EXISTS idx_debtor_payments_shop
    ON debtor_payments (shop_phone);

CREATE INDEX IF NOT EXISTS idx_debtor_payments_shop_name
    ON debtor_payments (shop_phone, LOWER(customer_name));

CREATE INDEX IF NOT EXISTS idx_payments_shop
    ON payments (shop_phone);

CREATE UNIQUE INDEX IF NOT EXISTS uq_payments_ref
    ON payments (paystack_ref);

CREATE INDEX IF NOT EXISTS idx_shops_trial_end
    ON shops (trial_end);

CREATE INDEX IF NOT EXISTS idx_shops_expiry
    ON shops (subscription_expiry);

-- ---------------------------------------------------------
-- ROW LEVEL SECURITY: DISABLED for simplicity
-- The app uses the service_role key on the server only.
-- Never expose that key in any browser or public code.
-- ---------------------------------------------------------
ALTER TABLE shops            DISABLE ROW LEVEL SECURITY;
ALTER TABLE products         DISABLE ROW LEVEL SECURITY;
ALTER TABLE sales            DISABLE ROW LEVEL SECURITY;
ALTER TABLE debtors          DISABLE ROW LEVEL SECURITY;
ALTER TABLE debtor_payments  DISABLE ROW LEVEL SECURITY;
ALTER TABLE payments         DISABLE ROW LEVEL SECURITY;