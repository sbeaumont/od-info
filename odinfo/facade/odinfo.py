"""
Facade object to ensure that all "business and data logic" doesn't get mixed into user interface code.

This class is intentionally the smorgasbord of queries and actions that the UI (flask_app) needs
so that any ugliness is contained in this class.

The facade coordinates between services and handles cross-cutting concerns like caching.
Domain-specific operations are delegated to specialized services.
"""

import logging
from datetime import datetime
from typing import Callable

from odinfo.calculators.military import MilitaryCalculator
from odinfo.calculators.networthcalculator import get_networth_deltas
from odinfo.config import (Config, OPS_WINDOW_HOURS, POTENTIAL_THREAT_MARGIN, SECRET_FILE, THREAT_MAX_TRIGGERS,
                           executable_path, write_secrets)
from odinfo.repositories.game import GameRepository
from odinfo.domain.models import Dominion, MyDominion
from odinfo.timeutils import hours_since, add_duration, current_od_time
from odinfo.facade.awardstats import AwardStats
from odinfo.facade.cache import FacadeCache
from odinfo.opsdata.updater import query_stealables
from odinfo.services.alert_service import AlertService, Rule, RuleSettings
from odinfo.services.od_api import ODApi
from odinfo.services.od_session import ODSession
from odinfo.services.military_service import MilitaryService
from odinfo.services.report_service import ReportService
from odinfo.services.update_service import UpdateService
from odinfoweb.viewmodels.overview import build_overview_list_vm
from odinfoweb.viewmodels.ratios import build_ratio_list_vm
from odinfoweb.viewmodels.targets import build_targets_vm
from odinfoweb.viewmodels.threats import build_threats_vm

logger = logging.getLogger('od-info.facade')


class ODInfoFacade(object):
    def __init__(self, config: Config, repo: GameRepository, cache: FacadeCache, on_wait: Callable[[str], None]):
        self._config = config
        self._od_session = None
        self._od_api = None
        self._on_wait = on_wait
        self._repo = repo
        self._cache = cache
        self._update_service = UpdateService(config, repo, lambda: self.od_session, lambda: self.od_api)
        self._report_service = ReportService(repo)
        self._military_service = MilitaryService(repo)
        self._alert_service = AlertService(config, repo, self._report_service, self._military_service)
        self._update_service.initialize_if_empty()

    def clear_cache(self):
        logger.debug("Cache cleared (had %d entries)", len(self._cache))
        self._cache.clear()

    def invalidate_cache(self, prefix: str):
        removed = self._cache.invalidate_prefix(prefix)
        logger.debug("Cache invalidated for prefix '%s' (%d entries removed)", prefix, removed)

    @property
    def od_session(self):
        """Session for OpenDominion website (not database)."""
        if not self._od_session:
            self._od_session = ODSession(self._config, self.my_dominion().code)
        return self._od_session.session

    @property
    def od_api(self) -> ODApi:
        """Client for the OpenDominion API."""
        if not self._od_api:
            self._od_api = ODApi(self._config.api_key, self._on_wait)
        return self._od_api

    def teardown(self):
        if self._od_session is not None:
            self._od_session.close()
        if self._od_api is not None:
            self._od_api.close()

    def update_all(self):
        """Update ops for all dominions that have newer scans available."""
        self._update_service.update_all()
        self.clear_cache()

    # ---------------------------------------- COMMANDS - Update from OpenDominion.net

    def update_dom_index(self):
        """Update the dominion index from OpenDominion search page."""
        self._update_service.update_dom_index()

    def update_ops(self, dom_code: int):
        """Update ops data for a single dominion."""
        self._update_service.update_ops(dom_code)

    def update_single_dom(self, dom_code: int):
        """Update ops for a single dominion and clear cache."""
        self._update_service.update_ops(dom_code)
        self.clear_cache()

    def update_realms(self):
        """Update the wonders and wars from the OpenDominion API."""
        self._update_service.update_realms()
        self.clear_cache()

    def update_town_crier(self):
        """Add the new Town Crier events from the OpenDominion API."""
        self._update_service.update_town_crier()
        self.clear_cache()

    def reload_town_crier(self):
        """Replace all Town Crier events with every page scraped from OpenDominion."""
        self._update_service.reload_town_crier()
        self.clear_cache()

    def update_realmies(self):
        """Update ops for all dominions in the player's realm."""
        self._update_service.update_realmies()

    # ---------------------------------------- COMMANDS - Change directly

    def update_role(self, dom_code, role):
        logger.debug("Updating dominion %s role to %s", dom_code, role)
        self._repo.update_dominion_role(dom_code, role)
        self.invalidate_cache('dom_list')

    def update_player(self, dom_code, player_name):
        logger.debug("Updating dominion player of dominion %s to %s", dom_code, player_name)
        self._repo.update_dominion_player(dom_code, player_name)
        self.invalidate_cache('dom_list')

    def update_pinned(self, dom_code: int, pinned: bool):
        logger.debug("Updating dominion %s pinned to %s", dom_code, pinned)
        self._repo.update_dominion_pinned(dom_code, pinned)
        self.clear_cache()

    # ---------------------------------------- COMMANDS - Send out information

    def send_webhook_alerts(self) -> dict[str, int]:
        """Run every enabled webhook rule and send what is due. The events sent, by rule."""
        return self._alert_service.send_due()

    def send_webhook_rule(self, name: str) -> int:
        """Send everything one webhook rule finds now, whatever its settings say. The events sent."""
        return self._alert_service.send_now(name)

    def update_webhook_settings(self, form):
        """Save the settings of the webhook rules from the Webhooks page."""
        self._alert_service.update_settings(form)

    def webhook_rules(self) -> list[tuple[Rule, RuleSettings]]:
        """Every webhook rule with its settings."""
        settings = self._alert_service.settings()
        return [(rule, settings[name]) for name, rule in self._alert_service.rules.items()]

    def default_webhook(self) -> str:
        """The webhook URL from secret.txt for the rules that have none of their own."""
        return self._config.discord_webhook or ''

    def set_default_webhook(self, url: str) -> None:
        """Write the default webhook URL to secret.txt and use it from now on."""
        write_secrets(executable_path(SECRET_FILE), {'discord_webhook': url})
        self._config.discord_webhook = url

    # ---------------------------------------- QUERIES - Single Dominion

    def dominion(self, dom_code):
        return self._repo.get_dominion(dom_code)

    def my_dominion(self) -> MyDominion:
        """The dominion of the API key and its round."""
        return self._repo.get_my_dominion()

    def current_player_dominion(self) -> Dominion:
        """Get the current player's dominion."""
        return self._repo.get_dominion(self.my_dominion().code)

    def time_last_update(self) -> datetime:
        """The time of the last data update, from cron or the Update link."""
        return self._repo.latest_dom_index_timestamp()

    def ops_age(self, dom: Dominion):
        return hours_since(dom.last_op)

    def dom_status(self, dom_code: int, update=False):
        """Get information of a specific dominion."""
        logger.debug("Getting dom status for %s", dom_code)
        if update:
            self.update_ops(dom_code)
        return self._repo.get_dominion(dom_code).last_cs

    def nw_history(self, dom_code):
        """Get the networth history of a specific dominion."""
        logger.debug("Getting NW history for %s", dom_code)
        return self._repo.get_dominion(dom_code).history

    # ---------------------------------------- QUERIES - Lists

    def dom_list(self, since='-12 hours'):
        """Get overview information of all dominions."""
        cache_key = f'dom_list_{since}'
        if cache_key in self._cache:
            logger.debug("Returning cached dom_list for %s", cache_key)
            return self._cache[cache_key]

        logger.debug("Computing dom_list for %s", cache_key)
        dominions = list(self._repo.all_dominions(with_ops=True))
        nw_deltas = get_networth_deltas(self._repo)
        result = build_overview_list_vm(dominions, nw_deltas)
        self._cache[cache_key] = result
        return result

    def get_town_crier(self):
        logger.debug("Getting Town Crier")
        return self._repo.all_town_crier_events()

    def ratio_list(self):
        """Overview of the ratios of all dominions."""
        cache_key = 'ratio_list'
        if cache_key in self._cache:
            logger.debug("Returning cached ratio_list")
            return self._cache[cache_key]

        logger.debug("Computing ratio_list")
        result = build_ratio_list_vm(list(self._repo.dominions_in_play()))
        self._cache[cache_key] = result
        return result

    def all_doms_ops_age(self):
        cache_key = 'all_doms_ops_age'
        if cache_key in self._cache:
            logger.debug("Returning cached all_doms_ops_age")
            return self._cache[cache_key]

        logger.debug("Computing all_doms_ops_age")
        result = {dom.code: hours_since(dom.last_op) for dom in self._repo.all_dominions()}
        self._cache[cache_key] = result
        return result

    def military_list(self, defense_bonus: float, versus_op=0, top=20):
        """Get military overview for top dominions, seen from a defender with this DP bonus."""
        cache_key = f'military_list_{defense_bonus}_{versus_op}_{top}'
        if cache_key in self._cache:
            logger.debug("Returning cached military_list for %s", cache_key)
            return self._cache[cache_key]

        current_day = self.my_dominion().current_day
        result_list = self._military_service.military_list(
            current_day, defense_bonus, self.my_dominion().realm, versus_op, top)
        self._cache[cache_key] = result_list
        return result_list

    def player_defense_bonus(self) -> float:
        """The logged-in player's own DP bonus, the default the +Tmps columns are seen from."""
        return self._military_service.defense_bonus(self.current_player_dominion())

    def top_op(self, mil_calc_result: list):
        """Find the dominion with highest 5/4 OP from a military list."""
        return self._military_service.top_op(mil_calc_result)

    def current_strength(self, dom: Dominion) -> tuple[int | None, int | None, str | None]:
        """Get current strength (refined) for a single dominion."""
        return self._military_service.calculate_current_strength(dom, self.my_dominion().realm)

    def refine_paid_strength(self, dom: Dominion) -> tuple[int | None, int | None, str | None]:
        """Get refined paid strength (at paid_until tick) for a single dominion."""
        return self._military_service.refine_paid_strength(dom, self.my_dominion().realm)

    def strength_forecast(self, dom: Dominion) -> list[tuple[int, int, int]]:
        """Get 12-tick strength forecast for a single dominion."""
        return self._military_service.strength_forecast(dom, self.my_dominion().realm)

    def realmies(self) -> list[Dominion]:
        logger.debug("Getting Realmies")
        return list(self._repo.dominions_in_play(realm=self.my_dominion().realm))

    def realmies_with_blops_info(self):
        """Get realmies with military calculator info including blops (boats)."""
        current_day = self.my_dominion().current_day
        return self._military_service.realmies_with_blops_info(self.realmies(), current_day)

    def targets(self, attacker: Dominion) -> list:
        """Possible targets for the attacker, from data that costs no ops."""
        cache_key = f'targets_{attacker.code}'
        if cache_key in self._cache:
            logger.debug("Returning cached targets for %s", cache_key)
            return self._cache[cache_key]

        logger.debug("Computing targets for %s", cache_key)
        result = build_targets_vm(list(self._repo.dominions_in_play()),
                                  attacker.current_land,
                                  MilitaryCalculator(attacker).temple_bonus,
                                  list(self._repo.all_town_crier_events()),
                                  attacker.realm)
        self._cache[cache_key] = result
        return result

    def threats(self, defender_code: int, min_range: float, max_range: float, land_bonus_tick: int | None,
                home_dp: int | None) -> list:
        """Who can hit the defender at each tick from now to the horizon, and what has to happen first."""
        cache_key = f'threats_{defender_code}_{min_range}_{max_range}_{land_bonus_tick}_{home_dp}'
        if cache_key in self._cache:
            logger.debug("Returning cached threats for %s", cache_key)
            return self._cache[cache_key]

        logger.debug("Computing threats for %s", cache_key)
        result = build_threats_vm(list(self._repo.dominions_in_play()), list(self._repo.all_town_crier_events()),
                                  defender_code, min_range, max_range, THREAT_MAX_TRIGGERS, POTENTIAL_THREAT_MARGIN,
                                  land_bonus_tick, home_dp)
        self._cache[cache_key] = result
        return result

    def stealables(self) -> list:
        logger.debug("Listing stealables")
        since = add_duration(current_od_time(as_str=True), -12, True)
        result = query_stealables(self._repo, since, self._repo.get_realm_of_dominion(self.my_dominion().code))
        return result

    # ---------------------------------------- QUERIES - Utility

    def name_for_dom_code(self, domcode):
        """Get the name connected with a dominion code."""
        logger.debug("Getting name for %s", domcode)
        return self._repo.get_dominion(domcode).name

    # ---------------------------------------- QUERIES - Reports

    def get_unchanged_nw(self, top: int | None = None, since: int = 12):
        """Get dominions with unchanged networth, capped at top if one is given."""
        return self._report_service.get_unchanged_nw(top, since=since)

    def get_pinned_nw(self, since: int = 12):
        """Networth rows of the pinned dominions."""
        return self._report_service.get_pinned_nw(since=since)

    def get_top_nw(self, filter_zeroes=False, since: int = 12):
        """Get the top networth gainers."""
        return self._report_service.get_top_nw(filter_zeroes, since=since)

    def count_without_delta(self, since: int = 12) -> int:
        """How many dominions have too few readings to report a networth delta for."""
        return self._report_service.count_without_delta(since=since)

    def award_stats(self):
        # self.update_town_crier()
        return AwardStats(self._repo.session)

    # ---------------------------------------- COMMANDS - Database Maintenance

    def cleanup_old_ops(self, hours: int = OPS_WINDOW_HOURS) -> dict[str, int]:
        """
        Delete ops older than specified hours.

        Preserves DominionHistory (for graphs) and TownCrier.
        Returns dict of table name -> deleted row count.
        """
        cutoff = add_duration(current_od_time(as_str=True), -hours, True)
        logger.info(f"Cleaning up ops older than {cutoff} ({hours} hours)")
        deleted = self._repo.cleanup_old_ops(cutoff)
        self.clear_cache()
        return deleted

    def table_row_counts(self) -> dict[str, int]:
        """Current row counts for every table."""
        return self._repo.count_all_tables()

    def get_ops_counts(self) -> dict[str, int]:
        """Get current row counts for all ops tables."""
        return self._repo.count_ops()
