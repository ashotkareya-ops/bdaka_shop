-- Speeds up "my purchases", payment polling and stock lookups. Safe to run repeatedly.
CREATE INDEX IF NOT EXISTS ix_orders_user_id ON orders (user_id);
CREATE INDEX IF NOT EXISTS ix_orders_status ON orders (status);
CREATE INDEX IF NOT EXISTS ix_payments_provider_status ON payments (provider, status);
CREATE INDEX IF NOT EXISTS ix_digital_keys_product_status ON digital_keys (product_id, status);
