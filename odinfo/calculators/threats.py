from dataclasses import dataclass, field

from odinfo.calculators.military import MilitaryCalculator
from odinfo.domain.domainhelper import in_range, range_limit
from odinfo.domain.military import Military
from odinfo.domain.models import Dominion


@dataclass
class Contender:
    """A dominion at one tick: its realm, its land and a calculator on its military home then."""
    code: int
    realm: int
    land: int
    mc: MilitaryCalculator
    home_dp: int | None = None
    versus_mcs: dict[int, MilitaryCalculator] = field(default_factory=dict, repr=False)
    war_bonuses: dict[tuple[int, int], float] = field(default_factory=dict, repr=False)

    def mc_versus(self, realm: int) -> MilitaryCalculator:
        """The calculator with the OP bonuses against the realm, kept once made."""
        if realm not in self.versus_mcs:
            # Most realms are not at war, and a calculator per realm makes every 5/4 send again
            realms = (self.realm, realm)
            if realms not in self.war_bonuses:
                self.war_bonuses[realms] = MilitaryCalculator.war_bonus_against(self.mc.dom, realm, self.mc.tick)
            self.versus_mcs[realm] = (MilitaryCalculator(self.mc.dom, self.mc.tick, realm, self.mc.military)
                                      if self.war_bonuses[realms] else self.mc)
        return self.versus_mcs[realm]

    @property
    def sent(self) -> bool:
        """Whether the army is out, with home_dp as the DP left at home."""
        return self.home_dp is not None

    @property
    def dp(self) -> int:
        return self.home_dp if self.sent else self.mc.dp

    @property
    def lowest_dp(self) -> int:
        """The DP at home after a 5/4 send, or the DP left at home when the army is out."""
        return self.home_dp if self.sent else self.mc.five_over_four[1]


@dataclass
class Trigger:
    """A threat that has to send before an attacker can break the defender with its safe send."""
    code: int
    free: bool


@dataclass
class Strike:
    """What one attacker can send at the defender at one tick, as OP against the DP of the defender."""
    attacker: int
    defender_dp: int
    five_four_op: int
    safe_send_op: int | None
    held_by: list[int]
    triggers: list[Trigger]
    triggered_op: int | None
    triggered_dp: int | None
    war_bonus: float

    @property
    def five_four_margin(self) -> int:
        return self.five_four_op - self.defender_dp

    @property
    def safe_send_margin(self) -> int | None:
        return None if self.safe_send_op is None else self.safe_send_op - self.defender_dp

    @property
    def triggered_margin(self) -> int | None:
        return None if self.triggered_op is None else self.triggered_op - self.triggered_dp


def contenders_at(doms: list[Dominion], tick: int, invasions: dict[int, list],
                  militaries: dict[int, Military]) -> list[Contender]:
    """A contender at the tick for every dominion with a military, with invasions keyed by attacker.

    The war bonus depends on the two realms only, so the contenders of a tick share it."""
    war_bonuses = {}
    return [Contender(dom.code, dom.realm, dom.land_at(tick, invasions.get(dom.code, [])),
                      MilitaryCalculator(dom, tick, military=militaries[dom.code].at(tick)),
                      war_bonuses=war_bonuses)
            for dom in doms if dom.code in militaries]


def threats_to(attacker: Contender, contenders: list[Contender], min_range: float,
               max_range: float) -> list[tuple[Contender, int]]:
    """Dominions in another realm with the attacker in range and their army at home, with their 5/4 send against it,
    strongest first."""
    threats = [(c, c.mc_versus(attacker.realm).five_four_op_with_temples(attacker.mc.defense_bonus))
               for c in contenders
               if c.realm != attacker.realm and not c.sent
               and in_range(attacker.land, c.land, min_range, max_range)]
    return sorted(threats, key=lambda threat: threat[1], reverse=True)


def safe_send(mc: MilitaryCalculator, threat_op: int) -> int:
    """The OP the attacker can send while its home DP still beats the threat."""
    return min(mc.safe_op_versus(threat_op)[0], mc.five_over_four[0])


class Battlefield(object):
    """All contenders at one tick, with the threats to each of them kept once calculated."""

    def __init__(self, contenders: list[Contender], min_range: float, max_range: float, max_triggers: int):
        self.contenders = contenders
        self.min_range = min_range
        self.max_range = max_range
        self.max_triggers = max_triggers
        self._threats = {}

    def threats_to(self, contender: Contender) -> list[tuple[Contender, int]]:
        if contender.code not in self._threats:
            self._threats[contender.code] = threats_to(contender, self.contenders, self.min_range, self.max_range)
        return self._threats[contender.code]

    def is_free_sender(self, contender: Contender) -> bool:
        """Whether the home DP after a 5/4 send beats every threat to the dominion."""
        threats = self.threats_to(contender)
        return not threats or threats[0][1] <= contender.lowest_dp

    def strike(self, attacker: Contender, defender: Contender) -> Strike:
        """The 5/4 send and safe send of the attacker at the defender, and the threats that have to send first."""
        defense_bonus = defender.mc.defense_bonus
        defender_dp = defender.dp
        attacker_mc = attacker.mc_versus(defender.realm)
        five_four_op = attacker_mc.five_four_op_with_temples(defense_bonus)
        lowest_dp = (defender.lowest_dp
                     if in_range(attacker.land, defender.land, self.min_range, self.max_range) else defender_dp)
        # No send is more than the 5/4 send, and a defender that sends still keeps its 5/4 home DP.
        if five_four_op <= lowest_dp:
            return Strike(attacker.code, defender_dp, five_four_op, None, [], [], None, None,
                          attacker_mc.war_bonus)
        threats = self.threats_to(attacker)

        def op_at_defender(threat_index: int) -> int:
            threat_op = threats[threat_index][1] if threat_index < len(threats) else 0
            return attacker_mc.op_with_temples(safe_send(attacker_mc, threat_op), defense_bonus)

        safe_send_op = op_at_defender(0)
        triggers, triggered_op, triggered_dp = [], None, None
        if safe_send_op <= defender_dp:
            for count in range(1, min(len(threats), self.max_triggers) + 1):
                sent = [c for c, _ in threats[:count]]
                dp = defender.lowest_dp if defender.code in [c.code for c in sent] else defender_dp
                op = op_at_defender(count)
                if op > dp:
                    triggers = [Trigger(c.code, self.is_free_sender(c)) for c in sent]
                    triggered_op, triggered_dp = op, dp
                    break

        held_by = [c.code for c, op in threats if op > attacker_mc.five_over_four[1]]
        return Strike(attacker.code, defender_dp, five_four_op, safe_send_op,
                      held_by, triggers, triggered_op, triggered_dp, attacker_mc.war_bonus)

    def strikes_on(self, defender: Contender) -> list[Strike]:
        """A strike for every dominion in another realm that has the defender in range."""
        return [self.strike(c, defender)
                for c in self.contenders
                if c.realm != defender.realm and in_range(defender.land, c.land, self.min_range, self.max_range)]

    def strikes_out_of_range(self, defender: Contender) -> list[Strike]:
        """A strike, as if in range, for every dominion in another realm that has the defender below its minimum range."""
        return [self.strike(c, defender)
                for c in self.contenders
                if c.realm != defender.realm and defender.land < range_limit(c.land, self.min_range)]
