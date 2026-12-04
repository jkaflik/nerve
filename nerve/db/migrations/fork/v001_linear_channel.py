"""Persist the self-hosted Linear app, its installation and webhook queue."""

from __future__ import annotations

import aiosqlite

SQL = """
CREATE TABLE IF NOT EXISTS nerve_linear_app (
    slot INTEGER PRIMARY KEY CHECK (slot = 1),
    public_origin TEXT NOT NULL,
    client_id TEXT NOT NULL,
    client_secret TEXT NOT NULL,
    webhook_secret TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS nerve_linear_installation (
    workspace_id TEXT PRIMARY KEY,
    slot INTEGER NOT NULL UNIQUE DEFAULT 1 CHECK (slot = 1),
    workspace_name TEXT NOT NULL,
    app_user_id TEXT NOT NULL,
    generation TEXT NOT NULL UNIQUE,
    authorized_at REAL NOT NULL,
    access_token TEXT NOT NULL,
    refresh_token TEXT NOT NULL,
    expires_at REAL NOT NULL,
    needs_reauthorization INTEGER NOT NULL DEFAULT 0,
    last_webhook_at REAL
);

CREATE TABLE IF NOT EXISTS nerve_linear_members (
    workspace_id TEXT NOT NULL REFERENCES nerve_linear_installation(workspace_id) ON DELETE CASCADE,
    user_id TEXT NOT NULL,
    PRIMARY KEY (workspace_id, user_id)
);

CREATE TABLE IF NOT EXISTS nerve_linear_deliveries (
    seq INTEGER PRIMARY KEY,
    delivery_id TEXT NOT NULL UNIQUE,
    generation TEXT NOT NULL,
    conversation TEXT NOT NULL,
    priority INTEGER NOT NULL,
    received_at REAL NOT NULL,
    ready_at REAL NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending', 'running', 'reply', 'done')),
    payload TEXT,
    reply TEXT
);
CREATE INDEX IF NOT EXISTS nerve_linear_pending
    ON nerve_linear_deliveries(generation, conversation, priority, seq)
    WHERE state IN ('pending', 'reply');
"""


async def up(db: aiosqlite.Connection) -> None:
    await db.executescript(SQL)
