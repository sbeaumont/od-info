import unittest
from datetime import datetime, timedelta

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from odinfo.domain.models import Base, ClearSight, Dominion, DominionHistory, DominionStatus, Revelation, TownCrier
from odinfo.repositories.game import GameRepository

NOW = datetime(2026, 12, 13, 12, 0, 0)
CUTOFF = NOW - timedelta(hours=48)


def clear_sight(dom_code: int, hours_ago: int) -> ClearSight:
    return ClearSight(dominion_id=dom_code, timestamp=NOW - timedelta(hours=hours_ago), land=1, peasants=1,
                      networth=1, prestige=1, resource_platinum=1)


class TestDominionQueries(unittest.TestCase):
    def setUp(self):
        engine = create_engine('sqlite://')
        Base.metadata.create_all(engine)
        self.session = Session(engine)
        self.repo = GameRepository(self.session)
        self.session.add_all([Dominion(code=1, name='mine', realm=1, race='Human'),
                              Dominion(code=2, name='other', realm=2, race='Human'),
                              Dominion(code=3, name='locked', realm=1, race='Human')])
        self.session.add_all([DominionStatus(dominion_id=code, timestamp=NOW - timedelta(hours=code),
                                             in_protection=False, locked=code == 3, abandoned=False)
                              for code in (1, 2, 3)])
        self.session.commit()

    def test_dominions_in_play_of_a_realm_leave_out_the_locked(self):
        self.assertEqual([1], [dom.code for dom in self.repo.dominions_in_play(realm=1)])

    def test_dominions_in_play_without_a_realm_are_all_in_play(self):
        self.assertEqual({1, 2}, {dom.code for dom in self.repo.dominions_in_play()})

    def test_latest_index_timestamp_is_the_newest_status(self):
        self.assertEqual(NOW - timedelta(hours=1), self.repo.latest_dom_index_timestamp())


class TestCleanupOldOps(unittest.TestCase):
    def setUp(self):
        engine = create_engine('sqlite://')
        Base.metadata.create_all(engine)
        self.session = Session(engine)
        self.repo = GameRepository(self.session)
        self.session.add_all([Dominion(code=1, name='fresh', realm=1, race='Human'),
                              Dominion(code=2, name='stale', realm=1, race='Human')])
        self.session.commit()

    def remaining(self, entity, dom_code: int) -> list[int]:
        rows = self.session.execute(select(entity.timestamp).where(entity.dominion_id == dom_code)).scalars()
        return sorted(round((NOW - timestamp).total_seconds() / 3600) for timestamp in rows)

    def test_deletes_old_ops_behind_a_newer_one(self):
        self.session.add_all([clear_sight(1, 1), clear_sight(1, 60), clear_sight(1, 100)])
        self.session.commit()
        deleted = self.repo.cleanup_old_ops(CUTOFF)
        self.assertEqual(2, deleted['ClearSight'])
        self.assertEqual([1], self.remaining(ClearSight, 1))

    def test_keeps_the_newest_op_of_a_dominion_when_it_is_old(self):
        self.session.add_all([clear_sight(2, 60), clear_sight(2, 100)])
        self.session.commit()
        self.repo.cleanup_old_ops(CUTOFF)
        self.assertEqual([60], self.remaining(ClearSight, 2))

    def test_keeps_every_spell_of_the_newest_revelation(self):
        timestamp = NOW - timedelta(hours=60)
        self.session.add_all([Revelation(dominion_id=2, timestamp=timestamp, spell='ares_call', duration=12),
                              Revelation(dominion_id=2, timestamp=timestamp, spell='midas_touch', duration=12),
                              Revelation(dominion_id=2, timestamp=NOW - timedelta(hours=100), spell='ares_call',
                                         duration=12)])
        self.session.commit()
        self.repo.cleanup_old_ops(CUTOFF)
        self.assertEqual([60, 60], self.remaining(Revelation, 2))

    def test_keeps_the_dominion_history(self):
        self.session.add_all([DominionHistory(dominion_id=1, timestamp=NOW - timedelta(hours=hours), land=1,
                                              networth=1) for hours in (1, 60, 100)])
        self.session.commit()
        self.repo.cleanup_old_ops(CUTOFF)
        self.assertEqual([1, 60, 100], self.remaining(DominionHistory, 1))


def town_crier_event(hours_ago: int) -> TownCrier:
    return TownCrier(timestamp=NOW - timedelta(hours=hours_ago), origin=1, origin_name='a', target=2,
                     target_name='b', event_type='invasion', amount=10)


class TestReplaceTownCrierEvents(unittest.TestCase):
    def setUp(self):
        engine = create_engine('sqlite://')
        Base.metadata.create_all(engine)
        self.session = Session(engine)
        self.repo = GameRepository(self.session)
        self.session.add_all([town_crier_event(hours) for hours in (1, 2, 3)])
        self.session.commit()

    def stored_hours(self) -> list[int]:
        rows = self.session.execute(select(TownCrier.timestamp)).scalars()
        return sorted(round((NOW - timestamp).total_seconds() / 3600) for timestamp in rows)

    def test_a_smaller_reload_raises_and_keeps_the_table(self):
        with self.assertRaises(ValueError):
            self.repo.replace_all_town_crier_events([town_crier_event(1)])
        self.assertEqual([1, 2, 3], self.stored_hours())

    def test_a_larger_reload_replaces_the_table(self):
        self.repo.replace_all_town_crier_events([town_crier_event(hours) for hours in (1, 2, 3, 4)])
        self.assertEqual([1, 2, 3, 4], self.stored_hours())
