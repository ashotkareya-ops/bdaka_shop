-- Track products automatically disabled because they disappeared from the supplier feed.
ALTER TABLE products
    ADD COLUMN IF NOT EXISTS supplier_missing BOOLEAN NOT NULL DEFAULT FALSE;
