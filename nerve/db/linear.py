"""Private Linear channel state and write-ahead webhook delivery."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class LinearApp:
    public_origin: str
    client_id: str
    client_secret: str = field(repr=False)
    webhook_secret: str = field(repr=False)


@dataclass(frozen=True)
class LinearInstallation:
    workspace_id: str
    workspace_name: str
    app_user_id: str
    generation: str
    authorized_at: float
    access_token: str = field(repr=False)
    refresh_token: str = field(repr=False)
    expires_at: float
    needs_reauthorization: int = 0
    last_webhook_at: float | None = None


class LinearStore:
    async def get_linear_app(self) -> LinearApp | None:
        async with self.db.execute(
            "SELECT public_origin, client_id, client_secret, webhook_secret FROM nerve_linear_app",
        ) as cursor:
            row = await cursor.fetchone()
        return LinearApp(**dict(row)) if row else None

    async def save_linear_app(self, app: LinearApp) -> None:
        await self._write(
            "INSERT OR REPLACE INTO nerve_linear_app VALUES (1, ?, ?, ?, ?)",
            (app.public_origin, app.client_id, app.client_secret, app.webhook_secret),
        )

    async def get_linear_installation(self) -> LinearInstallation | None:
        async with self.db.execute(
            """SELECT workspace_id, workspace_name, app_user_id, generation, authorized_at,
                      access_token, refresh_token, expires_at, needs_reauthorization, last_webhook_at
                 FROM nerve_linear_installation""",
        ) as cursor:
            row = await cursor.fetchone()
        return LinearInstallation(**dict(row)) if row else None

    async def save_linear_installation(self, grant: LinearInstallation) -> None:
        async with self._atomic():
            await self.db.execute(
                """INSERT INTO nerve_linear_installation
                   (workspace_id, workspace_name, app_user_id, generation, authorized_at,
                    access_token, refresh_token, expires_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(workspace_id) DO UPDATE SET
                    workspace_name = excluded.workspace_name, app_user_id = excluded.app_user_id,
                    generation = excluded.generation, authorized_at = excluded.authorized_at,
                    access_token = excluded.access_token, refresh_token = excluded.refresh_token,
                    expires_at = excluded.expires_at, needs_reauthorization = 0,
                    last_webhook_at = NULL""",
                (grant.workspace_id, grant.workspace_name, grant.app_user_id, grant.generation,
                 grant.authorized_at, grant.access_token, grant.refresh_token, grant.expires_at),
            )
            await self._clear_linear_deliveries("generation != ?", grant.generation)

    async def remove_linear_installation(self, generation: str) -> None:
        async with self._atomic():
            await self.db.execute(
                "DELETE FROM nerve_linear_installation WHERE generation = ?", (generation,),
            )
            await self._clear_linear_deliveries("generation = ?", generation)

    async def _clear_linear_deliveries(self, condition: str, generation: str) -> None:
        await self.db.execute(
            f"""UPDATE nerve_linear_deliveries SET state = 'done', payload = NULL, reply = NULL
                 WHERE state != 'done' AND {condition}""",
            (generation,),
        )

    async def refresh_linear_tokens(
        self, generation: str, access_token: str, refresh_token: str, expires_at: float,
    ) -> None:
        await self._write(
            """UPDATE nerve_linear_installation SET access_token = ?, refresh_token = ?, expires_at = ?
               WHERE generation = ?""",
            (access_token, refresh_token, expires_at, generation),
        )

    async def mark_linear_reauthorization(self, generation: str) -> None:
        await self._write(
            "UPDATE nerve_linear_installation SET needs_reauthorization = 1 WHERE generation = ?",
            (generation,),
        )

    async def clear_linear_webhook_status(self, generation: str) -> None:
        await self._write(
            "UPDATE nerve_linear_installation SET last_webhook_at = NULL WHERE generation = ?",
            (generation,),
        )

    async def get_linear_members(self, workspace_id: str) -> set[str]:
        async with self.db.execute(
            "SELECT user_id FROM nerve_linear_members WHERE workspace_id = ?", (workspace_id,),
        ) as cursor:
            return {row[0] async for row in cursor}

    async def set_linear_member(self, workspace_id: str, user_id: str, enabled: bool) -> None:
        if enabled:
            await self._write(
                "INSERT OR IGNORE INTO nerve_linear_members VALUES (?, ?)", (workspace_id, user_id),
            )
        else:
            await self._write(
                "DELETE FROM nerve_linear_members WHERE workspace_id = ? AND user_id = ?",
                (workspace_id, user_id),
            )

    async def enqueue_linear_delivery(
        self, generation: str, delivery_id: str, conversation: str, priority: bool,
        payload: dict[str, Any], now: float,
    ) -> None:
        async with self._atomic():
            await self.db.execute(
                """INSERT INTO nerve_linear_deliveries
                   (delivery_id, generation, conversation, priority, received_at, ready_at, payload)
                   SELECT ?, generation, ?, ?, ?, ?, ? FROM nerve_linear_installation
                    WHERE generation = ?
                   ON CONFLICT(delivery_id) DO NOTHING""",
                (delivery_id, conversation, priority, now, now, json.dumps(payload), generation),
            )
            await self.db.execute(
                """UPDATE nerve_linear_installation SET last_webhook_at = MAX(COALESCE(last_webhook_at, 0), ?)
                   WHERE generation = ?""",
                (now, generation),
            )

    async def get_linear_deliveries(self, now: float) -> list[dict[str, Any]]:
        # Keep FIFO per conversation; priority signals (Stop, revocation)
        # have their own lane and can pass a running user turn.
        async with self.db.execute(
            """SELECT d.* FROM nerve_linear_deliveries d JOIN (
                   SELECT MIN(q.seq) AS head
                     FROM nerve_linear_deliveries q JOIN nerve_linear_installation i
                       ON i.generation = q.generation
                    WHERE q.state IN ('pending', 'reply')
                    GROUP BY q.conversation, q.priority
               ) lane ON lane.head = d.seq
                ORDER BY (d.ready_at > ?), d.priority DESC, d.ready_at, d.seq LIMIT 64""",
            (now,),
        ) as cursor:
            return [dict(row) async for row in cursor]

    async def admit_linear_turn(self, seq: int, generation: str, user_id: str) -> bool:
        # Commit the hand-off before running any agent tools. A restart can
        # replay unstarted work and replies, but must not repeat an agent turn
        # whose side effects may already have happened.
        write = await self._write(
            """UPDATE nerve_linear_deliveries SET state = 'running', payload = NULL
                WHERE seq = ? AND state = 'pending' AND EXISTS (
                    SELECT 1 FROM nerve_linear_installation i JOIN nerve_linear_members m
                      ON i.workspace_id = m.workspace_id
                     WHERE i.generation = ? AND i.needs_reauthorization = 0 AND m.user_id = ?
                )""",
            (seq, generation, user_id),
        )
        return write.rowcount == 1

    async def save_linear_reply(self, seq: int, reply: dict[str, str]) -> None:
        await self._write(
            """UPDATE nerve_linear_deliveries
                  SET state = 'reply', payload = NULL, reply = ?, attempts = 0, ready_at = 0
                WHERE seq = ? AND state IN ('pending', 'running')""",
            (json.dumps(reply), seq),
        )

    async def finish_linear_delivery(self, seq: int) -> None:
        await self._write(
            """UPDATE nerve_linear_deliveries SET state = 'done', payload = NULL, reply = NULL
               WHERE seq = ?""",
            (seq,),
        )

    async def retry_linear_delivery(self, seq: int, ready_at: float) -> None:
        await self._write(
            """UPDATE nerve_linear_deliveries SET attempts = attempts + 1, ready_at = ?
               WHERE seq = ? AND state IN ('pending', 'reply')""",
            (ready_at, seq),
        )

    async def recover_linear_deliveries(self) -> None:
        await self._write(
            "UPDATE nerve_linear_deliveries SET state = 'done' WHERE state = 'running'",
        )

    async def prune_linear_deliveries(self, cutoff: float) -> None:
        await self._write(
            """DELETE FROM nerve_linear_deliveries
               WHERE received_at < ? AND state != 'running'""",
            (cutoff,),
        )
