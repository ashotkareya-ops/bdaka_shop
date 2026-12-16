-- NOTE: the current code does not use this column yet; apply it only if you add the feature.
-- Track products automatically disabled because they disappeared from the supplier feed.
ALTER TABLE products
    ADD COLUMN IF NOT EXISTS supplier_missing BOOLEAN NOT NULL DEFAULT FALSE;
