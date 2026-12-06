CREATE TABLE IF NOT EXISTS admin_users (
    id BIGINT PRIMARY KEY,
    slot INTEGER NOT NULL DEFAULT 1 UNIQUE,
    username VARCHAR(128) NOT NULL UNIQUE,
    password_hash VARCHAR(512) NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT admin_users_single_slot CHECK (slot = 1)
)
