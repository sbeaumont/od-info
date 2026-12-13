"""
Repository for game data access.

This module provides a clean interface for database operations,
hiding SQLAlchemy details from the rest of the application.
"""

import logging
from contextlib import contextmanager
from typing import Iterator

from datetime import datetime, timedelta

from sqlalchemy import select, func, update, delete, or_, tuple_
from sqlalchemy.orm import Session, aliased, selectinload

from odinfo.config import OPS_WINDOW_HOURS
from odinfo.timeutils import current_od_time

from odinfo.domain.models import (
    Base, Dominion, DominionHistory, DominionStatus, TownCrier, ClearSight, BarracksSpy, CastleSpy,
    LandSpy, SurveyDominion, Vision, Revelation, MyDominion, Wonder, War, PinnedDominion, WebhookEvent
)


logger = logging.getLogger('od-info.repository')

def is_newest_of_dominion(entity):
    """Whether a row of an ops table has the newest timestamp of its dominion."""
    newest = aliased(entity)
    # The derived table keeps the delete legal on MySQL, which refuses a subquery on the table it deletes from.
    per_dominion = select(newest.dominion_id.label('dominion'), func.max(newest.timestamp).label('newest')
                          ).group_by(newest.dominion_id).subquery()
    return tuple_(entity.dominion_id, entity.timestamp).in_(select(per_dominion.c.dominion, per_dominion.c.newest))


def recent_or_newest(entity, cutoff: datetime):
    """The rows of an ops table from the cutoff on, and the newest rows of each dominion."""
    return or_(entity.timestamp >= cutoff, is_newest_of_dominion(entity))


def ops_of_every_dominion(cutoff: datetime) -> list:
    """Loader options for every op list, one query each instead of one per dominion, on MySQL a round trip each."""
    return [selectinload(relation.and_(recent_or_newest(relation.property.mapper.class_, cutoff)))
            for relation in (Dominion.history, Dominion.clear_sight, Dominion.barracks_spy, Dominion.castle_spy,
                             Dominion.land_spy, Dominion.survey_dominion, Dominion.vision, Dominion.revelation)]


class GameRepository:
    """
    Repository for accessing game data.

    Provides a collection-like interface for Dominions and other game entities.
    Accepts a SQLAlchemy Session, making it work with both Flask-SQLAlchemy
    and standalone SQLAlchemy usage.
    """

    def __init__(self, session: Session):
        self._session = session

    @property
    def session(self) -> Session:
        """Expose session for cases where direct access is needed (e.g., commits)."""
        return self._session

    @contextmanager
    def transaction(self):
        """
        Context manager for grouping multiple operations in a single transaction.

        Auto-commits on success, rolls back on exception.

        Note: Most write methods (add_dominion, update_*, replace_*) already
        use this internally and auto-commit. Use this directly only when you
        need to group multiple reads and writes atomically.
        """
        try:
            yield
            self._session.commit()
        except Exception:
            self._session.rollback()
            raise

    # ----------------------------- Dominion queries

    def all_dominions(self, with_ops=False) -> Iterator[Dominion]:
        """Return all dominions, with the recent and newest ops of each when with_ops."""
        statement = select(Dominion)
        if with_ops:
            statement = statement.options(*self._ops_options())
        return self._session.execute(statement).scalars()

    @staticmethod
    def _ops_options() -> list:
        return ops_of_every_dominion(current_od_time() - timedelta(hours=OPS_WINDOW_HOURS))

    def dominions_in_play(self, realm: int | None = None) -> Iterator[Dominion]:
        """Return the dominions that are not in protection, locked or abandoned, of one realm when given."""
        out_of_play = select(DominionStatus.dominion_id).where(
            or_(DominionStatus.in_protection, DominionStatus.locked, DominionStatus.abandoned))
        statement = select(Dominion).where(Dominion.code.not_in(out_of_play))
        if realm is not None:
            statement = statement.where(Dominion.realm == realm)
        return self._session.execute(statement.options(*self._ops_options())).scalars()

    def get_dominion(self, dom_id: int) -> Dominion | None:
        """Get a dominion by its code/id."""
        return self._session.execute(
            select(Dominion).where(Dominion.code == dom_id)
        ).scalar()

    def get_dominions_by_realm(self, realm_number: int) -> Iterator[Dominion]:
        """Get all dominions in a specific realm."""
        return self._session.execute(
            select(Dominion).where(Dominion.realm == realm_number)
        ).scalars()

    def get_realmies(self, dom_id: int) -> Iterator[Dominion]:
        """Get all dominions in the same realm as the given dominion."""
        dom = self.get_dominion(dom_id)
        if dom is None:
            raise ValueError(f"Dominion {dom_id} not found")
        return self.get_dominions_by_realm(dom.realm)

    def get_realm_of_dominion(self, dom_id: int) -> int:
        """Get the realm number for a dominion."""
        dom = self.get_dominion(dom_id)
        if dom is None:
            raise ValueError(f"Dominion {dom_id} not found")
        return dom.realm

    def get_my_dominion(self) -> MyDominion | None:
        """The dominion of the API key, None before the first update."""
        return self._session.execute(select(MyDominion)).scalar()

    def add_dominion(self, dominion: Dominion) -> None:
        """Add a single dominion (auto-commits)."""
        with self.transaction():
            self._session.add(dominion)

    def add_dominions(self, dominions: list[Dominion]) -> None:
        """Add multiple dominions in a single transaction."""
        with self.transaction():
            self._session.add_all(dominions)

    def update_dominion_role(self, dom_id: int, role: str) -> None:
        """Update the role of a dominion."""
        with self.transaction():
            self._session.execute(
                update(Dominion).where(Dominion.code == dom_id).values(role=role)
            )

    def update_dominion_player(self, dom_id: int, player_name: str) -> None:
        """Update the player name of a dominion."""
        with self.transaction():
            self._session.execute(
                update(Dominion).where(Dominion.code == dom_id).values(player=player_name)
            )

    def update_dominion_pinned(self, dom_id: int, pinned: bool) -> None:
        """Pin or unpin a dominion."""
        with self.transaction():
            self._session.execute(delete(PinnedDominion).where(PinnedDominion.dominion_id == dom_id))
            if pinned:
                self._session.add(PinnedDominion(dominion_id=dom_id))

    # ----------------------------- TownCrier queries

    def all_town_crier_events(self) -> Iterator[TownCrier]:
        """Return all town crier events."""
        return self._session.execute(select(TownCrier)).scalars()

    def replace_all_town_crier_events(self, events: list[TownCrier]) -> None:
        """
        Replace all town crier events with a new set.

        Deletes existing events and adds the new ones in a single transaction.
        Raises when the new set is smaller than the stored one: the Town Crier never shrinks.
        """
        stored = self._session.execute(select(func.count()).select_from(TownCrier)).scalar()
        if len(events) < stored:
            raise ValueError(f"The reload has {len(events)} Town Crier events and the table has {stored}. "
                             f"The reload would lose events, so nothing was changed.")
        with self.transaction():
            self._session.query(TownCrier).delete()
            self._session.add_all(events)

    def add_town_crier_events(self, events: list[TownCrier]) -> None:
        """Add town crier events (auto-commits)."""
        with self.transaction():
            self._session.add_all(events)

    def latest_dom_index_timestamp(self) -> datetime | None:
        """The time of the newest dominion index update, None when there is none."""
        return self._session.execute(select(func.max(DominionStatus.timestamp))).scalar()

    def latest_town_crier_timestamp(self) -> datetime | None:
        """The time of the newest stored town crier event, None when there are none."""
        return self._session.execute(select(func.max(TownCrier.timestamp))).scalar()

    # ----------------------------- Wonders

    def replace_wonders(self, wonders: list[Wonder]) -> None:
        """Replace all wonders with the current state (auto-commits)."""
        with self.transaction():
            self._session.query(Wonder).delete()
            self._session.add_all(wonders)

    # ----------------------------- Wars

    def replace_wars(self, wars: list[War]) -> None:
        """Replace all wars with the current state (auto-commits)."""
        with self.transaction():
            self._session.query(War).delete()
            self._session.add_all(wars)

    # ----------------------------- Webhook events

    def webhook_keys(self, rule: str) -> set[str]:
        """The keys of the events a webhook rule has sent and that still hold."""
        return set(self._session.execute(select(WebhookEvent.key).where(WebhookEvent.rule == rule)).scalars())

    def replace_webhook_keys(self, rule: str, keys: set[str]) -> None:
        """Replace the sent events of a webhook rule (auto-commits)."""
        with self.transaction():
            self._session.execute(delete(WebhookEvent).where(WebhookEvent.rule == rule))
            now = current_od_time()
            self._session.add_all(WebhookEvent(rule=rule, key=key, timestamp=now) for key in keys)

    # ----------------------------- General utilities

    def is_empty(self) -> bool:
        """Check if the database has any dominions."""
        count = self._session.execute(
            select(func.count()).select_from(Dominion)
        ).scalar()
        is_empty = count == 0
        logger.debug(f'is_database_empty: {is_empty}')
        return is_empty

    def commit(self) -> None:
        """Commit the current transaction."""
        self._session.commit()

    # ----------------------------- Ops cleanup

    def cleanup_old_ops(self, cutoff_time: datetime) -> dict[str, int]:
        """
        Delete ops entries older than cutoff_time, except the newest ops of each dominion.

        Preserves DominionHistory (for land/networth graphs) and TownCrier.
        Returns a dict mapping table name to number of deleted rows.
        """
        ops_tables = [
            ClearSight,
            BarracksSpy,
            CastleSpy,
            LandSpy,
            SurveyDominion,
            Vision,
            Revelation,
        ]

        deleted_counts = {}
        with self.transaction():
            for table in ops_tables:
                result = self._session.execute(
                    delete(table).where(table.timestamp < cutoff_time, ~is_newest_of_dominion(table))
                )
                deleted_counts[table.__tablename__] = result.rowcount
                logger.info(f"Deleted {result.rowcount} rows from {table.__tablename__}")

        return deleted_counts

    def count_all_tables(self) -> dict[str, int]:
        """Count rows in every table."""
        return {table.name: self._session.execute(select(func.count()).select_from(table)).scalar()
                for table in Base.metadata.sorted_tables}

    def count_ops(self) -> dict[str, int]:
        """Count rows in each ops table."""
        ops_tables = [
            ClearSight,
            BarracksSpy,
            CastleSpy,
            LandSpy,
            SurveyDominion,
            Vision,
            Revelation,
        ]

        counts = {}
        for table in ops_tables:
            count = self._session.execute(
                select(func.count()).select_from(table)
            ).scalar()
            counts[table.__tablename__] = count

        return counts