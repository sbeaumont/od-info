import math
import logging
from operator import attrgetter

import yaml
import json
from math import erf
from enum import Enum
from collections import defaultdict, namedtuple
from odinfo.config import REF_DATA_DIR, GAME_CONSTANTS_FILE
from functools import cached_property, lru_cache


logger = logging.getLogger('od-info.refdata')

game_constants = json.load(open(GAME_CONSTANTS_FILE))

NON_HOME_CAPACITY = game_constants['non_home_capacity']
BUILD_TICKS = game_constants['build_ticks']
DAILY_LAND_BONUS = game_constants['daily_land_bonus']
CONQUEST_LAND_FACTOR = game_constants['conquest_land_factor']
LAND_ARRIVAL_TICKS = game_constants['land_arrival_ticks']
RETURN_TICKS = game_constants['return_ticks']
# The tool does not know guard status, so every dominion counts as unguarded.
MIN_RANGE = game_constants['bottom_feeding_range']
MAX_RANGE = game_constants['guard_ranges']['none']['max']
MASONRY_MULTIPLIER = game_constants['masonry_multiplier']
# Building bonuses run per percent of land owned and all cap out at 20% owned.
GT_DEFENSE_FACTOR = game_constants['gt_defense_factor']
MAX_GUARD_TOWER_BONUS = game_constants['max_guard_tower_bonus']
GN_OFFENSE_BONUS = game_constants['gn_offense_bonus']
MAX_GRYPHON_NEST_BONUS = game_constants['max_gryphon_nest_bonus']
TEMPLE_BONUS_PER_PERC = game_constants['temple_bonus_per_perc']
MAX_TEMPLE_BONUS = game_constants['max_temple_bonus']
POP_PER_HOME = game_constants['pop_per_home']
PLAT_PER_ALCHEMY_PER_TICK = game_constants['plat_per_alchemy_per_tick']
PLAT_PER_PEASANT_PER_TICK = game_constants['plat_per_peasant_per_tick']
UNITS_PER_BOAT = game_constants['units_per_boat']
BOATS_PER_DOCK = game_constants['boats_per_dock']
BOATS_PER_DOCK_PER_DAY = game_constants['boats_per_dock_per_day']
WAR_BONUS = game_constants['war_bonus']
MUTUAL_WAR_BONUS = game_constants['mutual_war_bonus']

# Bonuses from spells that every dominion is assumed to keep up, since the tool can't see
# them for other dominions. Racial spells come from spells.yml instead.
ARES_BONUS = game_constants['ares_bonus']
MIDAS_TOUCH_BONUS = game_constants['midas_touch_bonus']

# The game shows barracks spy numbers somewhere in [true * fuzz, true / fuzz].
BARRACKS_SPY_FUZZ = game_constants['barracks_spy_fuzz']
MIN_TRAINING_TICKS = game_constants['min_training_ticks']

ImpFactor = namedtuple('ImpFactor', 'max factor plus')

IMP_FACTORS = {name: ImpFactor(**factors) for name, factors in game_constants['imp_factors'].items()}

NETWORTH_VALUES = game_constants['networth_values']
SPEC_SLOTS = game_constants['spec_slots']


class SendableType(Enum):
    PURE_DEFENSE = 1
    PURE_OFFENSE = 2
    HYBRID = 3


def infamy_bonus(infamy, maxbonus) -> float:
    """Max plat bonus 0.075, Gems, Ore and Lumber 0.03"""
    return 0.5 * (1 + erf(0.00452 * (infamy - 385))) * maxbonus


class Spells(object):
    SPELL_REGISTRY: dict | None = None

    """Loads the offense and defense perks only."""
    def __init__(self):
        self.spells = self._load_spells()

    def value_for_perk(self, race: str, perk_name: str):
        return self.spells[perk_name].get(self.race_key(race), 0)

    @staticmethod
    def race_key(race: str) -> str:
        """spells.yml keys a race as 'dark-elf' where the game calls it 'Dark Elf'."""
        return race.strip().lower().replace(' ', '-')

    @staticmethod
    @lru_cache(maxsize=None)
    def _load_spells() -> dict:
        if not Spells.SPELL_REGISTRY:
            with open(f'{REF_DATA_DIR}/spells.yml', 'r') as f:
                spell_yaml = yaml.safe_load(f)
                spells = defaultdict(dict)
                for spell_name, spell in spell_yaml.items():
                    if spell.get('active', True):
                        for perk, value in spell['perks'].items():
                            for race in spell.get('races', ['all']):
                                spells[perk][race] = spells[perk].get(race, 0) + value
            Spells.SPELL_REGISTRY = spells
        return Spells.SPELL_REGISTRY


class TechTree(object):
    TECHS_REGISTRY: dict | None = None

    def __init__(self):
        self.techs = self._load_techs()

    def value_for_perk(self, perk_name: str, techs: list):
        perk_techs = self.techs[perk_name]
        return sum([perk_techs[tech] for tech in techs if tech in perk_techs.keys()])

    @staticmethod
    @lru_cache(maxsize=None)
    def _load_techs() -> dict:
        if not TechTree.TECHS_REGISTRY:
            with open(f'{REF_DATA_DIR}/techs/v2.yml', 'r') as f:
                tech_yaml = yaml.safe_load(f)
                techs = defaultdict(dict)
                for tech_name, tech in tech_yaml['techs'].items():
                    for perk, value in tech['perks'].items():
                        techs[perk][tech_name] = value
            TechTree.TECHS_REGISTRY = techs
        return TechTree.TECHS_REGISTRY


class Unit(object):
    def __init__(self, yaml_src: dict, dom, slot: int):
        self._data = yaml_src
        self.dom = dom
        self.slot = slot

    def __str__(self):
        return f"Unit({self.name}, {self.offense}OP, {self.defense}DP)"

    def land_bonus(self, perk_name: str) -> float:
        if self.dom.land and self.has_perk(perk_name):
            land_type, percent_per_point, max_bonus = self.get_perk(perk_name)
            return min(float(max_bonus), self.dom.land.ratio_of(land_type) / float(percent_per_point))
        else:
            return 0

    def required_intel_for_stats(self) -> dict:
        """Returns dict of {stat_type: set of required intel types} based on perks.
        Example: {'offense': {'clear_sight'}, 'defense': {'land_spy'}}
        """
        required = {'offense': set(), 'defense': set()}
        if 'perks' not in self._data:
            return required

        for perk_name in self._data['perks'].keys():
            if 'offense_from_land' in perk_name:
                required['offense'].add('land_spy')
            elif 'defense_from_land' in perk_name:
                required['defense'].add('land_spy')
            elif '_wizard_ratio' in perk_name:
                required['offense'].add('clear_sight')
            elif '_from_prestige' in perk_name:
                required['offense'].add('clear_sight')

        return required

    @property
    def name(self) -> str:
        return self._data['name']

    def has_perk(self, name) -> bool:
        return 'perks' in self._data and name in self._data['perks']

    def get_perk(self, name, default=None):
        if self.has_perk(name):
            perk_value = self._data['perks'][name]
            if isinstance(perk_value, str) and (',' in perk_value):
                return perk_value.split(',')
            else:
                return perk_value
        else:
            return default

    @property
    def need_boat(self):
        return self._data.get('need_boat', True)

    @cached_property
    def sendable_type(self) -> SendableType:
        if (self.offense != 0) and (self.defense != 0):
            return SendableType.HYBRID
        elif self.offense == 0:
            return SendableType.PURE_DEFENSE
        elif self.defense == 0:
            return SendableType.PURE_OFFENSE

    @property
    def op_over_dp(self) -> float:
        if self.offense == 0:
            return 0
        elif self.defense == 0:
            return math.inf
        else:
            return self.offense / self.defense

    @property
    def cost(self) -> dict:
        return self._data['cost']

    @cached_property
    def offense(self) -> float:
        op = self._data['power']['offense']
        op += self.land_bonus('offense_from_land')
        if self.has_perk('offense_raw_wizard_ratio'):
            per_percent, max_bonus = self.get_perk('offense_raw_wizard_ratio')
            if self.dom.last_cs and self.dom.last_cs.wpa:
                wpa = float(self.dom.last_cs.wpa)
                wpa_bonus = wpa * float(per_percent)
                if wpa_bonus > float(max_bonus):
                    wpa_bonus = float(max_bonus)
                op += wpa_bonus
        if self.has_perk('offense_from_prestige'):
            percent_per_prestige, max_bonus = self.get_perk('offense_from_prestige')
            if self.dom.last_cs and self.dom.last_cs.prestige:
                prestige_bonus = float(self.dom.last_cs.prestige) / float(percent_per_prestige)
                if prestige_bonus > float(max_bonus):
                    prestige_bonus = float(max_bonus)
                op += prestige_bonus
        return op

    @cached_property
    def defense(self) -> float:
        dp = self._data['power']['defense']
        dp += self.land_bonus('defense_from_land')
        return dp

    @property
    def networth(self) -> float:
        if self.slot in SPEC_SLOTS:
            return NETWORTH_VALUES['specs']
        return NETWORTH_VALUES['elite_point'] * max(self.offense, self.defense)


class Race(object):
    RACE_REGISTRY: dict = dict()

    def __init__(self, dom, name: str):
        assert isinstance(name, str)
        self.name = name
        self.dom = dom
        self.yaml = self._load_race_data(self.name)
        self.units = dict()
        self.reverse_units = dict()
        for i in range(1, 5):
            unit = Unit(self.yaml['units'][i - 1], dom, i)
            self.units[i] = unit
            self.reverse_units[unit.name] = i

    @staticmethod
    @lru_cache(maxsize=None)
    def _load_race_data(name) -> dict:
        if name not in Race.RACE_REGISTRY:
            logger.debug(f'Cache miss for race {name}')
            name = name.replace(' ', '').lower()
            with open(f'{REF_DATA_DIR}/races/{name}.yml', 'r') as f:
                Race.RACE_REGISTRY[name] = yaml.safe_load(f)
        return Race.RACE_REGISTRY[name]

    def unit(self, nr: int) -> Unit:
        return self.units[nr]

    def nr_of_unit(self, unit) -> int:
        if isinstance(unit, int):
            return unit
        return self.reverse_units[unit.name]

    def has_perk(self, name) -> bool:
        return 'perks' in self.yaml and name in self.yaml['perks']

    def get_perk(self, name, default=None):
        if self.has_perk(name):
            return self.yaml['perks'][name]
        else:
            return default

    @cached_property
    def hybrid_units(self) -> list[Unit]:
        return sorted([u for u in self.units.values() if u.sendable_type == SendableType.HYBRID], key=attrgetter('op_over_dp'), reverse=True)

    @property
    def hybrids_by_dp(self) -> list[Unit]:
        assert len(self.hybrid_units) + len(self.pure_offense_units) + len(self.pure_defense_units) == len(self.units)
        return sorted(self.hybrid_units, key=attrgetter('defense'), reverse=True)

    @cached_property
    def pure_offense_units(self) -> list[Unit]:
        return [u for u in self.units.values() if u.sendable_type == SendableType.PURE_OFFENSE]

    @property
    def sendable_units(self) -> list[Unit]:
        return self.pure_offense_units + self.hybrids_by_dp

    @cached_property
    def pure_defense_units(self) -> list[Unit]:
        return [u for u in self.units.values() if u.sendable_type == SendableType.PURE_DEFENSE]


if __name__ == '__main__':
    sp = Spells()
    print(sp.spells)
    print(sp.value_for_perk('orc', 'offense'))