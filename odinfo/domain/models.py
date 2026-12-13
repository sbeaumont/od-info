from datetime import datetime, timedelta
from typing import List, Optional

from sqlalchemy import Integer, String, DateTime, ForeignKey, Float, JSON, Index, Boolean
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from odinfo.domain.domainhelper import Buildings, Land, Technology, Magic
from odinfo.domain.military import Military
from odinfo.timeutils import hours_since, current_od_time, ticks_between, ticks_since
from odinfo.domain.refdata import Race, BARRACKS_SPY_FUZZ, CONQUEST_LAND_FACTOR, LAND_ARRIVAL_TICKS


class Base(DeclarativeBase):
    pass


class TimestampedOpsMixin(object):
    dominion_id = mapped_column('dominion', ForeignKey('Dominions.code'))
    timestamp: Mapped[datetime] = mapped_column(DateTime, default=current_od_time())
    __mapper_args__ = {'primary_key': [dominion_id, timestamp]}


class Dominion(Base):
    __tablename__ = 'Dominions'

    code: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    realm: Mapped[int] = mapped_column(Integer, index=True)
    race: Mapped[str] = mapped_column('race', String(200))
    player: Mapped[str] = mapped_column(String(200), default='?')
    role: Mapped[str] = mapped_column(String(12), default='unknown')
    last_op: Mapped[Optional[datetime]] = mapped_column(DateTime)
    history: Mapped[List['DominionHistory']] = relationship('DominionHistory',
                                                            back_populates='dom',
                                                            order_by='DominionHistory.timestamp.desc()')
    clear_sight: Mapped[List['ClearSight']] = relationship('ClearSight',
                                                  back_populates='dom',
                                                  order_by='ClearSight.timestamp.desc()')
    barracks_spy: Mapped[List['BarracksSpy']] = relationship('BarracksSpy',
                                                         back_populates='dom',
                                                         order_by='BarracksSpy.timestamp.desc()')
    castle_spy: Mapped[List['CastleSpy']] = relationship('CastleSpy',
                                                     back_populates='dom',
                                                     order_by='CastleSpy.timestamp.desc()')
    land_spy: Mapped[List['LandSpy']] = relationship('LandSpy',
                                                     back_populates='dom',
                                                     order_by='LandSpy.timestamp.desc()')
    revelation: Mapped[List['Revelation']] = relationship('Revelation',
                                                     back_populates='dom',
                                                     order_by='Revelation.timestamp.desc()')
    survey_dominion: Mapped[List['SurveyDominion']] = relationship('SurveyDominion',
                                                     back_populates='dom',
                                                     order_by='SurveyDominion.timestamp.desc()')
    vision: Mapped[List['Vision']] = relationship('Vision',
                                                     back_populates='dom',
                                                     order_by='Vision.timestamp.desc()')
    status: Mapped[Optional['DominionStatus']] = relationship('DominionStatus', back_populates='dom')
    pin: Mapped[Optional['PinnedDominion']] = relationship('PinnedDominion', lazy='selectin')
    wars: Mapped[List['War']] = relationship('War',
                                             primaryjoin='or_(Dominion.realm == foreign(War.realm), '
                                                         'Dominion.realm == foreign(War.target_realm))',
                                             viewonly=True, lazy='selectin')

    @property
    def pinned(self) -> bool:
        return self.pin is not None

    @property
    def current_land(self) -> int:
        return self.history[0].land

    def land_at(self, tick: int, invasions: list['TownCrier']) -> int:
        """The land at a tick from now: the Land Spy acres and the land of its later invasions that arrive by then."""
        since = self.last_land.timestamp if self.last_land else None
        conquered = sum(CONQUEST_LAND_FACTOR * invasion.amount for invasion in invasions
                        if (since is None or invasion.timestamp > since)
                        and 0 < LAND_ARRIVAL_TICKS - ticks_since(invasion.timestamp) <= tick)
        return self.current_land + (self.land.arriving_by(tick) if self.land else 0) + conquered

    @property
    def current_networth(self) -> int:
        return self.history[0].networth

    @property
    def current_wpa(self) -> float:
        return self.last_cs.wpa if self.last_cs else 0.0

    @property
    def military(self) -> Military | None:
        return Military.of(self)

    @property
    def navy(self) -> dict | None:
        if self.last_cs and self.last_survey:
            return {
                'docks': self.last_survey.dock,
                'boats': self.last_cs.resource_boats,
                'timestamp': min(self.last_cs.timestamp, self.last_survey.timestamp)
            }
        else:
            return None

    @property
    def race_obj(self) -> Race:
        if not hasattr(self, '_race_obj'):
            self._race_obj = Race(self, self.race)
        return self._race_obj

    @property
    def tech(self) -> Technology:
        return Technology(self)

    @property
    def magic(self) -> Magic:
        return Magic(self, self.revelation)

    @property
    def buildings(self) -> Buildings:
        return Buildings(self, self.last_survey) if self.last_survey else None

    @property
    def land(self) -> Land:
        return Land(self, self.last_land) if self.last_land else None

    @property
    def last_barracks(self):
        return self.barracks_spy[0] if self.barracks_spy else None

    @property
    def last_castle(self):
        return self.castle_spy[0] if self.castle_spy else None

    @property
    def last_cs(self):
        return self.clear_sight[0] if self.clear_sight else None

    @property
    def last_land(self):
        return self.land_spy[0] if self.land_spy else None

    @property
    def last_revelation(self):
        return self.revelation[0] if self.revelation else None

    @property
    def last_survey(self):
        return self.survey_dominion[0] if self.survey_dominion else None

    @property
    def last_vision(self):
        return self.vision[0] if self.vision else None

    def add_last_op(self, potential_last_op: datetime):
        if not self.last_op or (potential_last_op > self.last_op):
            self.last_op = potential_last_op

    @property
    def last_op_since(self) -> int:
        return hours_since(self.last_op)

    def __repr__(self):
        return f'Dominion({self.code}, {self.name}, {self.realm}, {self.race}, {self.player}, {self.role}, {self.last_op})'


class DominionHistory(TimestampedOpsMixin, Base):
    __tablename__ = 'DominionHistory'
    __table_args__ = (Index('idx_DominionHistory_dom_ts', 'dominion', 'timestamp'),)

    dom: Mapped['Dominion'] = relationship(back_populates='history')
    land: Mapped[int] = mapped_column(Integer)
    networth: Mapped[int] = mapped_column(Integer)

    def __repr__(self):
        return f'DominionHistory({self.dominion_id}, {self.timestamp}, {self.land}, {self.networth})'


class BarracksSpy(TimestampedOpsMixin, Base):
    __tablename__ = 'BarracksSpy'
    __table_args__ = (Index('idx_BarracksSpy_dom_ts', 'dominion', 'timestamp'),)

    dom: Mapped['Dominion'] = relationship(back_populates='barracks_spy')
    draftees: Mapped[int] = mapped_column(Integer, default=0)
    home_unit1: Mapped[int] = mapped_column(Integer, default=0)
    home_unit2: Mapped[int] = mapped_column(Integer, default=0)
    home_unit3: Mapped[int] = mapped_column(Integer, default=0)
    home_unit4: Mapped[int] = mapped_column(Integer, default=0)
    training: Mapped[dict] = mapped_column(JSON, default=JSON.NULL)
    returning: Mapped[dict] = mapped_column('return', JSON, default=JSON.NULL)

    def amount_training(self, unit_type_nr: int) -> int:
        if self.training:
            key = f'unit{unit_type_nr}'
            return sum(self.training[key].values()) if key in self.training else 0
        else:
            return 0

    def aged_amount_training_for_unit(self, unit_type_nr: int) -> int:
        key = f'unit{unit_type_nr}'
        age = ticks_since(self.timestamp)
        if self.training and key in self.training:
            return sum([amount for tick, amount in self.training[key].items() if int(tick) - age > 0])
        else:
            return 0
    
    def aged_amount_training_for_unit_at_time(self, unit_type_nr: int, reference_time) -> int:
        """Calculate training units that hadn't completed by reference_time."""
        key = f'unit{unit_type_nr}'
        if self.training and key in self.training:
            ticks = ticks_between(self.timestamp, reference_time)
            return sum([amount for tick, amount in self.training[key].items() if int(tick) > ticks])
        else:
            return 0

    @property
    def aged_amount_training(self) -> int:
        return sum([self.aged_amount_training_for_unit(i) for i in range(1, 5)])

    def amount_returning(self, unit_type_nr: int) -> int:
        if self.returning:
            key = f'unit{unit_type_nr}'
            return sum(self.returning[key].values()) if key in self.returning else 0
        else:
            return 0

    def arrived_training_for_unit(self, unit_type_nr: int) -> int:
        """Training units that have arrived home since this BS was taken."""
        return self.amount_training(unit_type_nr) - self.aged_amount_training_for_unit(unit_type_nr)

    def paid_training(self, unit_type_nr: int) -> int:
        return self.amount_training(unit_type_nr) if self.paid_until_for_unit(unit_type_nr) > 0 else 0

    def allows_amount(self, unit_type_nr: int, amount: int) -> bool:
        """Whether `amount` units at home and away fit within the fuzz of what this BS shows."""
        shown = getattr(self, f'home_unit{unit_type_nr}') + self.amount_returning(unit_type_nr)
        return shown * BARRACKS_SPY_FUZZ <= amount <= shown / BARRACKS_SPY_FUZZ

    def allows_draftees(self, amount: int) -> bool:
        """Whether `amount` draftees fit within the fuzz of what this BS shows."""
        return self.draftees * BARRACKS_SPY_FUZZ <= amount <= self.draftees / BARRACKS_SPY_FUZZ

    @property
    def military(self) -> dict:
        def calc_unit(nr: int):
            home = getattr(self, f'home_unit{nr}') / BARRACKS_SPY_FUZZ
            away = self.amount_returning(nr) * BARRACKS_SPY_FUZZ
            return home + away + self.paid_training(nr)

        return {
            'unit1': calc_unit(1),
            'unit2': calc_unit(2),
            'unit3': calc_unit(3),
            'unit4': calc_unit(4),
            'draftees': self.draftees / BARRACKS_SPY_FUZZ,
            'timestamp': self.timestamp,
            'paid_until': self.paid_until
        }

    def paid_until_for_unit(self, nr):
        age = ticks_since(self.timestamp)
        max_ticks = 0
        key = f'unit{nr}'
        if key in self.training:
            max_ticks = max(max_ticks, max([int(t) for t in self.training[key]]))
        return max(0, max_ticks - age)

    @property
    def paid_until(self) -> int:
        return max([self.paid_until_for_unit(i) for i in range(1, 5)])

    def __repr__(self):
        return (f'BarracksSpy({self.dominion_id}, '
                f'{self.timestamp}, {self.draftees}, '
                f'{self.home_unit1}, {self.home_unit2}, '
                f'{self.home_unit3}, {self.home_unit4}, '
                f'{self.training}, {self.returning})')


class CastleSpy(TimestampedOpsMixin, Base):
    __tablename__ = 'CastleSpy'
    __table_args__ = (Index('idx_CastleSpy_dom_ts', 'dominion', 'timestamp'),)

    dom: Mapped['Dominion'] = relationship(back_populates='castle_spy')
    science_points: Mapped[int] = mapped_column(Integer, default=0)
    science_rating: Mapped[float] = mapped_column(Float, default=0)
    keep_points: Mapped[int] = mapped_column(Integer, default=0)
    keep_rating: Mapped[float] = mapped_column(Float, default=0)
    spires_points: Mapped[int] = mapped_column(Integer, default=0)
    spires_rating: Mapped[float] = mapped_column(Float, default=0)
    forges_points: Mapped[int] = mapped_column(Integer, default=0)
    forges_rating: Mapped[float] = mapped_column(Float, default=0)
    walls_points: Mapped[int] = mapped_column(Integer, default=0)
    walls_rating: Mapped[float] = mapped_column(Float, default=0)
    harbor_points: Mapped[int] = mapped_column(Integer, default=0)
    harbor_rating: Mapped[float] = mapped_column(Float, default=0)


class ClearSight(TimestampedOpsMixin, Base):
    __tablename__ = 'ClearSight'
    __table_args__ = (Index('idx_ClearSight_dom_ts', 'dominion', 'timestamp'),)

    dom: Mapped['Dominion'] = relationship(back_populates='clear_sight')
    land: Mapped[int] = mapped_column(Integer)
    peasants: Mapped[int] = mapped_column(Integer)
    networth: Mapped[int] = mapped_column(Integer)
    prestige: Mapped[int] = mapped_column(Integer)
    resource_platinum: Mapped[int] = mapped_column(Integer)
    resource_food: Mapped[int] = mapped_column(Integer, default=0)
    resource_lumber: Mapped[int] = mapped_column(Integer, default=0)
    resource_mana: Mapped[int] = mapped_column(Integer, default=0)
    resource_ore: Mapped[int] = mapped_column(Integer, default=0)
    resource_gems: Mapped[int] = mapped_column(Integer, default=0)
    resource_boats: Mapped[int] = mapped_column(Integer, default=0)
    military_draftees: Mapped[int] = mapped_column(Integer, default=0)
    military_unit1: Mapped[int] = mapped_column(Integer, default=0)
    military_unit2: Mapped[int] = mapped_column(Integer, default=0)
    military_unit3: Mapped[int] = mapped_column(Integer, default=0)
    military_unit4: Mapped[int] = mapped_column(Integer, default=0)
    military_spies: Mapped[Optional[int]] = mapped_column(Integer)
    military_assassins: Mapped[Optional[int]] = mapped_column(Integer)
    military_wizards: Mapped[Optional[int]] = mapped_column(Integer)
    military_archmages: Mapped[Optional[int]] = mapped_column(Integer)
    clear_sight_accuracy: Mapped[float] = mapped_column(Float, default=1.0)
    wpa: Mapped[float] = mapped_column(Float, default=0)
    spa: Mapped[float] = mapped_column(Float, default=0)

    @hybrid_property
    def military(self) -> dict:
        return {
            'unit1': self.military_unit1,
            'unit2': self.military_unit2,
            'unit3': self.military_unit3,
            'unit4': self.military_unit4,
            'draftees': self.military_draftees,
            'timestamp': self.timestamp
        }

    @hybrid_property
    def spywiz(self):
        return self.military_spies, self.military_assassins, self.military_wizards, self.military_archmages


class LandSpy(TimestampedOpsMixin, Base):
    __tablename__ = 'LandSpy'
    __table_args__ = (Index('idx_LandSpy_dom_ts', 'dominion', 'timestamp'),)

    dom: Mapped['Dominion'] = relationship(back_populates='land_spy')
    total: Mapped[int] = mapped_column(Integer)
    barren: Mapped[int] = mapped_column(Integer)
    constructed: Mapped[int] = mapped_column(Integer)
    plain: Mapped[int] = mapped_column(Integer)
    plain_constructed: Mapped[int] = mapped_column(Integer)
    mountain: Mapped[int] = mapped_column(Integer)
    mountain_constructed: Mapped[int] = mapped_column(Integer)
    swamp: Mapped[int] = mapped_column(Integer)
    swamp_constructed: Mapped[int] = mapped_column(Integer)
    cavern: Mapped[int] = mapped_column(Integer)
    cavern_constructed: Mapped[int] = mapped_column(Integer)
    forest: Mapped[int] = mapped_column(Integer)
    forest_constructed: Mapped[int] = mapped_column(Integer)
    hill: Mapped[int] = mapped_column(Integer)
    hill_constructed: Mapped[int] = mapped_column(Integer)
    water: Mapped[int] = mapped_column(Integer)
    water_constructed: Mapped[int] = mapped_column(Integer)
    incoming: Mapped[dict] = mapped_column(JSON, default=JSON.NULL)


class Revelation(Base):
    __tablename__ = 'Revelation'
    __table_args__ = (Index('idx_Revelation_dom_ts', 'dominion', 'timestamp'),)

    dominion_id = mapped_column('dominion', ForeignKey('Dominions.code'), index=True)
    timestamp: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow())
    dom: Mapped['Dominion'] = relationship(back_populates='revelation')
    spell: Mapped[str] = mapped_column(String(80))
    duration: Mapped[int] = mapped_column(Integer)
    __mapper_args__ = {'primary_key': [dominion_id, timestamp, spell]}


class SurveyDominion(TimestampedOpsMixin, Base):
    __tablename__ = 'SurveyDominion'
    __table_args__ = (Index('idx_SurveyDominion_dom_ts', 'dominion', 'timestamp'),)

    dom: Mapped['Dominion'] = relationship(back_populates='survey_dominion')
    home: Mapped[int] = mapped_column(Integer)
    alchemy: Mapped[int] = mapped_column(Integer, default=0)
    farm: Mapped[int] = mapped_column(Integer, default=0)
    smithy: Mapped[int] = mapped_column(Integer, default=0)
    masonry: Mapped[int] = mapped_column(Integer, default=0)
    ore_mine: Mapped[int] = mapped_column(Integer, default=0)
    gryphon_nest: Mapped[int] = mapped_column(Integer, default=0)
    tower: Mapped[int] = mapped_column(Integer, default=0)
    wizard_guild: Mapped[int] = mapped_column(Integer, default=0)
    temple: Mapped[int] = mapped_column(Integer, default=0)
    diamond_mine: Mapped[int] = mapped_column(Integer, default=0)
    school: Mapped[int] = mapped_column(Integer, default=0)
    lumberyard: Mapped[int] = mapped_column(Integer, default=0)
    factory: Mapped[int] = mapped_column(Integer, default=0)
    guard_tower: Mapped[int] = mapped_column(Integer, default=0)
    shrine: Mapped[int] = mapped_column(Integer, default=0)
    barracks: Mapped[int] = mapped_column(Integer, default=0)
    dock: Mapped[int] = mapped_column(Integer, default=0)
    barren_land: Mapped[int] = mapped_column(Integer, default=0)
    total_land: Mapped[int] = mapped_column(Integer, default=0)
    constructing: Mapped[Optional[dict]] = mapped_column(JSON, default=JSON.NULL)


class Vision(TimestampedOpsMixin, Base):
    __tablename__ = 'Vision'
    __table_args__ = (Index('idx_Vision_dom_ts', 'dominion', 'timestamp'),)

    dom: Mapped['Dominion'] = relationship(back_populates='vision')
    techs: Mapped[Optional[dict]] = mapped_column(JSON, default=JSON.NULL)


class TownCrier(Base):
    __tablename__ = 'TownCrier'

    timestamp: Mapped[datetime] = mapped_column(DateTime)
    origin: Mapped[Optional[int]] = mapped_column(Integer)
    origin_name: Mapped[Optional[str]] = mapped_column(String(200))
    target: Mapped[Optional[int]] = mapped_column(Integer)
    target_name: Mapped[Optional[str]] = mapped_column(String(200))
    event_type: Mapped[str] = mapped_column(String(200), default='other')
    amount: Mapped[Optional[int]] = mapped_column(Integer)

    __mapper_args__ = {'primary_key': [timestamp, origin, event_type, target]}


class DominionStatus(Base):
    """The status flags of a dominion at the last dominion index update."""
    __tablename__ = 'DominionStatus'

    dominion_id: Mapped[int] = mapped_column('dominion', ForeignKey('Dominions.code'), primary_key=True)
    dom: Mapped['Dominion'] = relationship(back_populates='status')
    timestamp: Mapped[datetime] = mapped_column(DateTime)
    in_protection: Mapped[bool] = mapped_column(Boolean)
    locked: Mapped[bool] = mapped_column(Boolean)
    abandoned: Mapped[bool] = mapped_column(Boolean)

    def __repr__(self):
        return (f'DominionStatus({self.dominion_id}, {self.timestamp}, '
                f'{self.in_protection}, {self.locked}, {self.abandoned})')


class PinnedDominion(Base):
    """A dominion the players track, shown in its own section above the lists."""
    # A table of its own, because no table changes during a round. Becomes a column on Dominions in the next round.
    __tablename__ = 'PinnedDominion'

    dominion_id: Mapped[int] = mapped_column('dominion', ForeignKey('Dominions.code'), primary_key=True)


class Wonder(Base):
    """A wonder of the round."""
    __tablename__ = 'Wonder'

    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    realm: Mapped[int] = mapped_column(Integer, index=True)
    name: Mapped[str] = mapped_column(String(200))
    power: Mapped[int] = mapped_column(Integer)
    max_power: Mapped[int] = mapped_column(Integer)
    power_is_approximate: Mapped[bool] = mapped_column(Boolean)


class War(Base):
    """A war declaration that has not ended. A mutual war is two rows."""
    __tablename__ = 'War'

    realm: Mapped[int] = mapped_column(Integer, primary_key=True)
    target_realm: Mapped[int] = mapped_column(Integer, primary_key=True)
    target_realm_name: Mapped[str] = mapped_column(String(200))
    status: Mapped[str] = mapped_column(String(20))
    declared_at: Mapped[datetime] = mapped_column(DateTime)
    active_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    inactive_at: Mapped[Optional[datetime]] = mapped_column(DateTime)

    def is_active(self, tick_time: datetime) -> bool:
        """Whether the war gives its bonus after the tick at the time."""
        return self.active_at <= tick_time and (self.inactive_at is None or self.inactive_at > tick_time)


class WebhookEvent(Base):
    """An event a webhook rule has sent and that still holds, so the rule does not send it again."""
    __tablename__ = 'WebhookEvent'

    rule: Mapped[str] = mapped_column(String(40), primary_key=True)
    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    timestamp: Mapped[datetime] = mapped_column(DateTime)


class MyDominion(Base):
    """The dominion of the API key, and the round it plays in."""
    __tablename__ = 'MyDominion'

    code: Mapped[int] = mapped_column(Integer, primary_key=True)
    realm: Mapped[int] = mapped_column(Integer)
    round_id: Mapped[int] = mapped_column(Integer)
    round_start: Mapped[datetime] = mapped_column(DateTime)
    round_duration_days: Mapped[int] = mapped_column(Integer)

    @property
    def current_day(self) -> int:
        """The round day, where the first day of the round is day 1."""
        since_start = current_od_time() - self.round_start
        if since_start < timedelta(0):
            raise ValueError(f"The round has not started yet, it starts at {self.round_start}")
        return since_start // timedelta(days=1) + 1

    def __repr__(self):
        return f'MyDominion({self.code}, {self.realm}, {self.round_id}, {self.round_start}, {self.round_duration_days})'


class SchemaVersion(Base):
    __tablename__ = 'SchemaVersion'

    timestamp: Mapped[datetime] = mapped_column(DateTime)
    version: Mapped[str] = mapped_column(String(30))

    __mapper_args__ = {'primary_key': [timestamp]}


def schema_version(db) -> str:
    return db.session.query(SchemaVersion).order_by(SchemaVersion.timestamp.desc()).first().version
