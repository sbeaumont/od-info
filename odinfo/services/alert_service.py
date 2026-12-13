"""
Webhook alerts: the rules that watch the data, and the sending of what they find to Discord.

Each rule turns the current data into events. A rule that is not set to always send only
sends the events that are new since its last run, and forgets an event once it no longer holds.
"""

import json
import logging
import os
import sys
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import timedelta
from math import ceil
from typing import Mapping

from odinfo.calculators.military import MilitaryCalculator
from odinfo.calculators.threats import Battlefield, contenders_at
from odinfo.config import (ALERTS_FILE, ARES_LAST_WARNING_HOURS, OPS_WINDOW_HOURS, POTENTIAL_THREAT_MARGIN,
                           THREAT_MAX_TRIGGERS, WEBHOOK_HELD_BY_COUNT, WEBHOOK_TOP_OP_COUNT, Config, executable_path)
from odinfo.domain.models import Dominion
from odinfo.domain.refdata import BUILD_TICKS, MAX_RANGE, MIN_RANGE
from odinfo.repositories.game import GameRepository
from odinfo.services.discord import CONTENT_LIMIT, DESCRIPTION_LIMIT, send_embed, send_text
from odinfo.services.military_service import MilitaryService
from odinfo.services.report_service import BOT_REALM, TOP_NW_COUNT, ReportService
from odinfo.timeutils import current_od_time, hours_since, ticks_since
from odinfoweb.viewmodels.threats import build_threats_vm

logger = logging.getLogger('od-info.alert_service')

SPEC_UNITS = (1, 2)
CONSTRUCTION_KEYS = ('temple', 'gryphon_nest')


NOTHING_TO_REPORT = 'Nothing to report.'
# A third inline field per row that keeps Discord from putting the next card beside the pair.
BLANK_FIELD = ('\u200b', '\u200b', True)
LEVELS = ('info', 'warning', 'critical')
# Embed stripe colors from the dataviz palette: series blue 1, status warning and status critical.
LEVEL_COLORS = {'info': 0x338CED, 'warning': 0xFBB315, 'critical': 0xDC3C3D}


@dataclass
class Event:
    """One thing a rule found, with a key that stays the same while the same thing holds.

    A title makes the event a message of its own. Fields are (name, value, inline) triples, and inline fields sit side by side."""
    key: str
    text: str
    level: str = 'info'
    title: str = ''
    fields: tuple[tuple[str, str, bool], ...] = ()


@dataclass
class Message:
    """What one Discord message shows: an embed, or a plain message when plain is set."""
    title: str
    description: str
    level: str
    fields: tuple[tuple[str, str, bool], ...] = ()
    plain: bool = False


@dataclass
class RuleSettings:
    enabled: bool
    threshold: int
    always: bool
    url: str


def ranked(lines: list[str]) -> str:
    """The lines as a numbered ranking."""
    return '\n'.join(f'{rank}. {line}' for rank, line in enumerate(lines, 1))


class Rule:
    """What a webhook rule is called, what it watches, and the events it finds right now."""
    name: str
    title: str
    icon: str = ''
    plain: bool = False
    description: str
    threshold_label: str | None = None
    threshold_min: int = 0
    default_threshold: int = 0
    default_always: bool = False

    def events(self, threshold: int) -> list[Event]:
        raise NotImplementedError


class OtherRealmsRule(Rule):
    """A rule on the dominions of other realms that are in play."""

    def __init__(self, repo: GameRepository):
        self._repo = repo

    def other_realms(self) -> list[Dominion]:
        my_realm = self._repo.get_my_dominion().realm
        return [dom for dom in self._repo.dominions_in_play() if dom.realm not in (my_realm, BOT_REALM)]


def realmie_label(dom: Dominion) -> str:
    """The dominion name in bold, followed by the Discord name of its player with an @ when it is known."""
    discord_name = (dom.player or '').strip().lstrip('@')
    return f'**{dom.name}** @{discord_name}' if discord_name not in ('', '?') else f'**{dom.name}**'


class AresDown(Rule):
    name = 'ares_down'
    title = 'Ares ending'
    plain = True
    description = (f'A realmie whose Ares ends soon or is down: a warning at the threshold, a last warning '
                   f'at {ARES_LAST_WARNING_HOURS}h and a message when it is down. '
                   f'Needs a recent Revelation on the realmie.')
    threshold_label = 'Hours before the end for the first warning'
    default_threshold = 4

    def __init__(self, repo: GameRepository):
        self._repo = repo

    @staticmethod
    def hours_left(dom: Dominion) -> int:
        """The hours, rounded up, that the Ares of the newest Revelation still runs. 0 when it is down."""
        newest = dom.last_revelation.timestamp
        for spell in dom.revelation:
            if spell.timestamp == newest and spell.spell == 'ares_call':
                remaining = newest + timedelta(hours=spell.duration) - current_od_time()
                return max(0, ceil(remaining / timedelta(hours=1)))
        return 0

    def events(self, threshold: int) -> list[Event]:
        realmies = [dom for dom in self._repo.dominions_in_play(realm=self._repo.get_my_dominion().realm)
                    if dom.last_revelation]
        left = sorted(((self.hours_left(dom), dom) for dom in realmies), key=lambda pair: pair[0])
        events = []
        for hours, dom in left:
            if hours == 0:
                events.append(Event(f'{dom.code}:down', f'{realmie_label(dom)}: Ares is down', 'critical'))
            elif hours <= ARES_LAST_WARNING_HOURS:
                events.append(Event(f'{dom.code}:last', f'{realmie_label(dom)}: Ares ends in {hours}h, last warning',
                                    'critical'))
            elif hours <= threshold:
                events.append(Event(f'{dom.code}:warning', f'{realmie_label(dom)}: Ares ends in {hours}h',
                                    'warning'))
        return events


class TopOp(Rule):
    name = 'top_op'
    title = 'Top OP'
    icon = '⚔️'
    description = 'The dominions of other realms with the most OP on a 5/4 send, from the Military Tracker.'
    default_always = True

    def __init__(self, repo: GameRepository, military: MilitaryService):
        self._repo = repo
        self._military = military

    def events(self, threshold: int) -> list[Event]:
        my = self._repo.get_my_dominion()
        defense_bonus = self._military.defense_bonus(self._repo.get_dominion(my.code))
        rows = self._military.military_list(my.current_day, defense_bonus, my.realm, top=sys.maxsize)
        others = sorted((row for row in rows if row.realm not in (my.realm, BOT_REALM)),
                        key=lambda row: row.five_over_four_op, reverse=True)[:WEBHOOK_TOP_OP_COUNT]
        if not others:
            return []
        dominions = list(self._repo.dominions_in_play())
        battlefield = self.battlefield(dominions)
        names = {dom.code: dom.name for dom in dominions}
        fields = []
        for rank, row in enumerate(others, 1):
            fields += [(f'{rank}. {row.name} (#{row.realm})',
                        f'{row.five_over_four_op:,} OP / {row.five_over_four_dp:,} DP 5/4\n'
                        f'{row.normal_op:,} OP / {row.normal_dp:,} DP normal\n'
                        f'{row.temples_percent}% Temples\n'
                        f'{row.hittable_75_percent:,} 75% range\n'
                        f'{row.ops_age}h intel age', True),
                       self.held_back(battlefield, names, row.code, my.realm, defense_bonus), BLANK_FIELD]
        return [Event(str(others[0].code), '', title='Top OP', fields=tuple(fields))]

    def battlefield(self, dominions: list[Dominion]) -> Battlefield:
        """The dominions with a military at the current tick."""
        invasions = defaultdict(list)
        for event in self._repo.all_town_crier_events():
            if event.event_type == 'invasion':
                invasions[event.origin].append(event)
        militaries = {dom.code: military for dom in dominions if (military := dom.military)}
        return Battlefield(contenders_at(dominions, 0, invasions, militaries), MIN_RANGE, MAX_RANGE,
                           THREAT_MAX_TRIGGERS)

    @staticmethod
    def held_back(battlefield: Battlefield, names: dict[int, str], code: int, my_realm: int,
                  defense_bonus: float) -> tuple[str, str, bool]:
        """The safe send of the dominion against my realm now, and the dominions that keep it from a full 5/4 send."""
        attacker = next(c for c in battlefield.contenders if c.code == code)
        threats = battlefield.threats_to(attacker)
        mc = attacker.mc_versus(my_realm)
        five_four_op, five_four_dp = mc.five_over_four

        def safe_send_against(threat_op: int) -> str:
            safe_op, safe_dp = mc.safe_op_versus(threat_op)
            if safe_op >= five_four_op:
                safe_op, safe_dp = five_four_op, five_four_dp
            return f'{mc.op_with_temples(safe_op, defense_bonus):,} OP / {safe_dp:,} DP'

        holding = [(c, op, threats[i + 1][1] if i + 1 < len(threats) else 0)
                   for i, (c, op) in enumerate(threats) if op > five_four_dp]
        lines = [f'**{names[c.code]}** (#{c.realm})\n{op:,} OP / {c.mc.five_over_four[1]:,} DP\n'
                 f'({safe_send_against(next_op)})' for c, op, next_op in holding[:WEBHOOK_HELD_BY_COUNT]]
        if len(holding) > len(lines):
            lines.append(f'+{len(holding) - len(lines)} more')
        return (f'{safe_send_against(threats[0][1] if threats else 0)} safe send',
                'Held back by (safe send when out)\n\n' + '\n\n'.join(lines) if holding else 'Held back by nobody', True)


class PlatinumStack(OtherRealmsRule):
    name = 'platinum_stack'
    title = 'Platinum stacking'
    description = f'A dominion of another realm with a lot of platinum on a Clear Sight of the last {OPS_WINDOW_HOURS} hours.'
    threshold_label = 'Minimum platinum'
    default_threshold = 500000

    def events(self, threshold: int) -> list[Event]:
        stacks = sorted(((dom.last_cs.resource_platinum, dom) for dom in self.other_realms()
                         if dom.last_cs and hours_since(dom.last_cs.timestamp) <= OPS_WINDOW_HOURS),
                        key=lambda pair: pair[0], reverse=True)
        return [Event(str(dom.code), f'**{dom.name}** · realm {dom.realm} · **{platinum:,}** platinum '
                                     f'· CS {hours_since(dom.last_cs.timestamp)}h old')
                for platinum, dom in stacks if platinum >= threshold]


class SpecDrop(OtherRealmsRule):
    name = 'spec_drop'
    title = 'Big spec drop'
    description = 'A dominion of another realm with a lot of specs in training on its newest Barracks Spy.'
    threshold_label = 'Minimum specs in training'
    default_threshold = 3000

    def events(self, threshold: int) -> list[Event]:
        drops = sorted(((sum(dom.last_barracks.aged_amount_training_for_unit(nr) for nr in SPEC_UNITS), dom)
                        for dom in self.other_realms() if dom.last_barracks),
                       key=lambda pair: pair[0], reverse=True)
        return [Event(str(dom.code), f'**{dom.name}** · realm {dom.realm} · **{specs:,}** specs in training '
                                     f'· BS {hours_since(dom.last_barracks.timestamp)}h old')
                for specs, dom in drops if specs >= threshold]


class TempleDrop(OtherRealmsRule):
    name = 'temple_drop'
    title = 'Big temple / Gryphon Nest drop'
    description = 'A dominion of another realm with a lot of temples and Gryphon Nests under construction ' \
                  'on its newest Survey Dominion.'
    threshold_label = 'Minimum temples plus Gryphon Nests'
    default_threshold = 100

    def events(self, threshold: int) -> list[Event]:
        drops = []
        for dom in self.other_realms():
            if dom.last_survey and dom.last_survey.constructing:
                age = ticks_since(dom.last_survey.timestamp)
                building = {key: sum(amount for tick, amount in dom.last_survey.constructing.get(key, {}).items()
                                     if int(tick) > age)
                            for key in CONSTRUCTION_KEYS}
                drops.append((sum(building.values()), building, dom))
        return [Event(str(dom.code), f"**{dom.name}** · realm {dom.realm} · **{building['temple']:,}** temples "
                                     f"and **{building['gryphon_nest']:,}** Gryphon Nests under construction "
                                     f"· survey {hours_since(dom.last_survey.timestamp)}h old")
                for total, building, dom in sorted(drops, key=lambda drop: drop[0], reverse=True)
                if total >= threshold]


class RealmieInDanger(Rule):
    name = 'realmie_danger'
    title = 'Realmie in danger'
    icon = '🚨'
    plain = True
    description = 'A realmie that a dominion of another realm can break with a safe send, as on the Threats page.'
    threshold_label = 'Ticks to look ahead'
    default_threshold = BUILD_TICKS
    default_always = True

    def __init__(self, repo: GameRepository):
        self._repo = repo

    def events(self, threshold: int) -> list[Event]:
        my_realm = self._repo.get_my_dominion().realm
        dominions = list(self._repo.dominions_in_play())
        town_crier = list(self._repo.all_town_crier_events())
        events = []
        for dom in (dom for dom in dominions if dom.realm == my_realm and dom.military):
            rows = build_threats_vm(dominions, town_crier, dom.code, MIN_RANGE, MAX_RANGE, THREAT_MAX_TRIGGERS,
                                    POTENTIAL_THREAT_MARGIN, None, None)
            breaks = sorted(((tick, cell.margin, row) for row in rows if row.in_range
                             for tick, cell in enumerate(row.cells[:threshold + 1]) if cell.status == 'now'),
                            key=lambda found: (found[0], -found[1]))
            if breaks:
                tick, margin, row = breaks[0]
                events.append(Event(str(dom.code), f'{realmie_label(dom)} · DP {MilitaryCalculator(dom).dp:,} · '
                                                   f'{len({found[2].code for found in breaks})} can break it, '
                                                   f'**{row.name}** first, by {margin:,} at +{tick}', 'critical'))
        return events


class Networth(Rule):
    name = 'networth'
    title = 'Networth'
    description = 'The biggest networth growers, and the largest dominions whose networth did not move.'
    threshold_label = 'Dominions in each list'
    threshold_min = 1
    default_threshold = TOP_NW_COUNT
    default_always = True

    def __init__(self, report: ReportService):
        self._report = report

    @staticmethod
    def rows_list(rows: list[dict]) -> str:
        return ranked([f"**{row['name']}** · realm {row['realm']} · **{row['nwdelta']:+,}** in {row['span']} "
                       f"· networth {row['networth']:,} · {row['land']:,} acres" for row in rows])

    def events(self, threshold: int) -> list[Event]:
        events = []
        growers = self._report.get_top_nw(filter_zeroes=True, count=threshold)
        if growers:
            events.append(Event(f"growers:{growers[0]['code']}", self.rows_list(growers),
                                title=f'Top {len(growers)} networth growers'))
        unchanged = self._report.get_unchanged_nw(top=threshold)
        if unchanged:
            events.append(Event(f"unchanged:{unchanged[0]['code']}", self.rows_list(unchanged),
                                title=f'Top {len(unchanged)} largest networth unchanged'))
        return events


def messages_for(rule: Rule, events: list[Event]) -> list[Message]:
    """The messages for the events: one for each event with a title, the other events as lines cut to fit.

    A plain rule gets plain messages, each led by its title."""
    def message(title: str, description: str, level: str, fields: tuple = ()) -> Message:
        return Message(f'{rule.icon} {title}' if rule.icon else title, description, level, fields, rule.plain)

    limit = CONTENT_LIMIT - len(f'**{message(rule.title, "", "info").title}**\n') if rule.plain else DESCRIPTION_LIMIT
    messages, lines, level = [], [], 'info'
    for event in events:
        if event.title:
            messages.append(message(event.title, event.text, event.level, event.fields))
            continue
        if lines and len('\n'.join(lines + [event.text])) > limit:
            messages.append(message(rule.title, '\n'.join(lines), level))
            lines, level = [], 'info'
        lines.append(event.text)
        level = max(level, event.level, key=LEVELS.index)
    if lines:
        messages.append(message(rule.title, '\n'.join(lines), level))
    return messages


class AlertService:
    """Runs the webhook rules on their settings and sends what they find."""

    def __init__(self, config: Config, repo: GameRepository, report: ReportService, military: MilitaryService,
                 settings_file: str = executable_path(ALERTS_FILE)):
        self._config = config
        self._repo = repo
        self._settings_file = settings_file
        rules = [AresDown(repo), TopOp(repo, military), PlatinumStack(repo), SpecDrop(repo), TempleDrop(repo),
                 RealmieInDanger(repo), Networth(report)]
        self.rules = {rule.name: rule for rule in rules}

    def settings(self) -> dict[str, RuleSettings]:
        """The settings of every rule: what alerts.json says, and the defaults of the rule for the rest."""
        saved = {}
        if os.path.exists(self._settings_file):
            with open(self._settings_file) as f:
                saved = json.load(f)
        unknown = set(saved) - set(self.rules)
        if unknown:
            raise ValueError(f'{self._settings_file} has settings for unknown rules: {", ".join(sorted(unknown))}')
        return {name: RuleSettings(**{'enabled': True, 'threshold': rule.default_threshold,
                                      'always': rule.default_always, 'url': '', **saved.get(name, {})})
                for name, rule in self.rules.items()}

    def update_settings(self, form: Mapping[str, str]) -> None:
        """Save the settings from a form with the fields enabled, threshold, always and url, each after a rule name."""
        settings = {name: RuleSettings(enabled=f'{name}.enabled' in form,
                                       threshold=int(form[f'{name}.threshold']),
                                       always=f'{name}.always' in form,
                                       url=form[f'{name}.url'].strip())
                    for name in self.rules}
        with open(self._settings_file, 'w') as f:
            json.dump({name: asdict(rule_settings) for name, rule_settings in settings.items()}, f, indent=2)

    def _url(self, settings: RuleSettings) -> str:
        """The webhook URL of the rule, or of secret.txt when the rule has none. Empty when there is neither."""
        return settings.url or self._config.discord_webhook or ''

    def _send(self, rule: Rule, settings: RuleSettings, events: list[Event]) -> None:
        url = self._url(settings)
        if not url:
            raise ValueError(f'No webhook URL for {rule.name}: give one on the Webhooks page or as '
                             f'discord_webhook in secret.txt')
        self._post(rule, url, messages_for(rule, events))

    def _post(self, rule: Rule, url: str, messages: list[Message]) -> None:
        for message in messages:
            logger.debug('Sending %s to Discord: %s', rule.name, message)
            if message.plain:
                send_text(url, f'**{message.title}**\n{message.description}')
            else:
                send_embed(url, message.title, message.description, LEVEL_COLORS[message.level], message.fields)

    def send_due(self) -> dict[str, int]:
        """Run every enabled rule that has a webhook URL and send its due events. The events sent, by rule."""
        sent = {}
        for name, settings in self.settings().items():
            if not settings.enabled or not self._url(settings):
                continue
            rule = self.rules[name]
            events = rule.events(settings.threshold)
            known = set() if settings.always else self._repo.webhook_keys(name)
            due = [event for event in events if event.key not in known]
            if due:
                self._send(rule, settings, due)
            elif settings.always:
                self._post(rule, self._url(settings), messages_for(rule, [Event('nothing', NOTHING_TO_REPORT)]))
            if not settings.always:
                self._repo.replace_webhook_keys(name, {event.key for event in events})
            sent[name] = len(due)
        return sent

    def send_now(self, name: str) -> int:
        """Run one rule and send all its events, whatever its settings say. The number of events sent."""
        settings = self.settings()[name]
        events = self.rules[name].events(settings.threshold)
        if events:
            self._send(self.rules[name], settings, events)
        return len(events)
