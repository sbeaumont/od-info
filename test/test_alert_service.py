import json
import os
import tempfile
import unittest
from datetime import timedelta
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from odinfo.config import OPS_WINDOW_HOURS, Config
from odinfo.domain.refdata import BUILD_TICKS
from odinfo.domain.models import (Base, BarracksSpy, ClearSight, Dominion, MyDominion, Revelation,
                                  SurveyDominion)
from odinfo.repositories.game import GameRepository
from odinfo.services.alert_service import AlertService, Event, NOTHING_TO_REPORT, Rule, messages_for, ranked
from odinfo.services.discord import CONTENT_LIMIT, DESCRIPTION_LIMIT
from odinfo.services.military_service import MilitaryService
from odinfo.services.report_service import TOP_NW_COUNT, ReportService
from odinfo.timeutils import current_od_time

MY_REALM = 1
OTHER_REALM = 2
DEFAULT_URL = 'https://discord.example/default'


class AlertServiceTest(unittest.TestCase):

    def setUp(self):
        engine = create_engine('sqlite:///:memory:', echo=False)
        Base.metadata.create_all(engine)
        self.session = Session(engine)
        self.addCleanup(self.session.close)
        self.repo = GameRepository(self.session)
        self.session.add(MyDominion(code=1, realm=MY_REALM, round_id=1, round_start=current_od_time(),
                                    round_duration_days=47))
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.settings_file = os.path.join(directory.name, 'alerts.json')
        config = Config(username='u', password='p', api_key='k', discord_webhook=DEFAULT_URL)
        self.service = AlertService(config, self.repo, ReportService(self.repo), MilitaryService(self.repo),
                                    self.settings_file)
        sender = patch('odinfo.services.alert_service.send_embed')
        self.sent = sender.start()
        self.addCleanup(sender.stop)
        text_sender = patch('odinfo.services.alert_service.send_text')
        self.sent_text = text_sender.start()
        self.addCleanup(text_sender.stop)
        self.next_code = 10
        self.next_scan = 0

    def add_dom(self, realm=OTHER_REALM) -> Dominion:
        dom = Dominion(code=self.next_code, name=f'Dominion {self.next_code}', realm=realm, race='Dwarf')
        self.next_code += 1
        self.session.add(dom)
        return dom

    def add_platinum(self, dom: Dominion, platinum: int):
        self.next_scan += 1
        dom.clear_sight.append(ClearSight(timestamp=current_od_time() + timedelta(seconds=self.next_scan), land=500,
                                          peasants=1, networth=1, prestige=250, resource_platinum=platinum))
        self.session.commit()

    def configure(self, name: str, **changes):
        settings = self.service.settings()
        form = {}
        for rule, rule_settings in settings.items():
            values = {**vars(rule_settings), **(changes if rule == name else {'enabled': False})}
            if values['enabled']:
                form[f'{rule}.enabled'] = 'on'
            if values['always']:
                form[f'{rule}.always'] = 'on'
            form[f'{rule}.threshold'] = str(values['threshold'])
            form[f'{rule}.url'] = values['url']
        self.service.update_settings(form)

    def test_settings_default_to_the_rule_and_enabled(self):
        settings = self.service.settings()
        self.assertTrue(all(rule_settings.enabled for rule_settings in settings.values()))
        self.assertEqual(self.service.rules['platinum_stack'].default_threshold, settings['platinum_stack'].threshold)
        self.assertEqual(BUILD_TICKS, settings['realmie_danger'].threshold)
        self.assertEqual(TOP_NW_COUNT, settings['networth'].threshold)
        self.assertTrue(settings['top_op'].always)

    def test_top_op_has_no_threshold_to_edit(self):
        self.assertIsNone(self.service.rules['top_op'].threshold_label)

    def test_settings_survive_a_save(self):
        self.configure('platinum_stack', enabled=True, threshold=123, url='https://discord.example/plat')
        settings = self.service.settings()['platinum_stack']
        self.assertEqual((True, 123, False, 'https://discord.example/plat'),
                         (settings.enabled, settings.threshold, settings.always, settings.url))

    def test_unknown_rule_in_the_file_raises(self):
        with open(self.settings_file, 'w') as f:
            json.dump({'no_such_rule': {}}, f)
        with self.assertRaises(ValueError):
            self.service.settings()

    def test_platinum_rule_sends_a_stack_once(self):
        stack = self.add_dom()
        self.add_platinum(stack, 800000)
        self.add_platinum(self.add_dom(), 100000)
        self.configure('platinum_stack', enabled=True, threshold=500000)

        self.assertEqual(1, self.service.send_due()['platinum_stack'])
        self.assertEqual(0, self.service.send_due()['platinum_stack'])
        self.assertEqual(1, self.sent.call_count)
        url, title, description, color, fields = self.sent.call_args.args
        self.assertEqual(DEFAULT_URL, url)
        self.assertIn('800,000', description)
        self.assertNotIn('100,000', description)

    def test_platinum_rule_sends_again_after_the_stack_cleared(self):
        stack = self.add_dom()
        self.add_platinum(stack, 800000)
        self.configure('platinum_stack', enabled=True, threshold=500000)
        self.service.send_due()
        self.add_platinum(stack, 1000)
        self.service.send_due()
        self.add_platinum(stack, 900000)
        self.assertEqual(1, self.service.send_due()['platinum_stack'])
        self.assertEqual(2, self.sent.call_count)

    def test_platinum_rule_ignores_my_realm(self):
        self.add_platinum(self.add_dom(realm=MY_REALM), 900000)
        self.configure('platinum_stack', enabled=True, threshold=500000)
        self.assertEqual(0, self.service.send_due()['platinum_stack'])

    def test_always_sends_on_every_run(self):
        self.add_platinum(self.add_dom(), 800000)
        self.configure('platinum_stack', enabled=True, always=True, threshold=500000)
        self.service.send_due()
        self.service.send_due()
        self.assertEqual(2, self.sent.call_count)

    def test_always_post_says_when_there_is_nothing_to_report(self):
        self.configure('platinum_stack', always=True, threshold=500000)
        self.service.send_due()
        self.assertEqual(1, self.sent.call_count)
        self.assertEqual(NOTHING_TO_REPORT, self.sent.call_args.args[2])

    def test_a_rule_that_is_not_always_post_stays_silent_when_there_is_nothing(self):
        self.configure('platinum_stack', threshold=500000)
        self.service.send_due()
        self.sent.assert_not_called()

    def test_disabled_rule_does_not_run(self):
        self.add_platinum(self.add_dom(), 800000)
        self.configure('platinum_stack', enabled=False)
        self.assertNotIn('platinum_stack', self.service.send_due())
        self.sent.assert_not_called()

    def test_rule_url_wins_over_the_default(self):
        self.add_platinum(self.add_dom(), 800000)
        self.configure('platinum_stack', enabled=True, threshold=500000, url='https://discord.example/plat')
        self.service.send_due()
        self.assertEqual('https://discord.example/plat', self.sent.call_args.args[0])

    def service_without_default_url(self) -> AlertService:
        config = Config(username='u', password='p', api_key='k')
        return AlertService(config, self.repo, ReportService(self.repo), MilitaryService(self.repo),
                            self.settings_file)

    def test_rule_without_any_url_is_skipped_by_cron(self):
        self.add_platinum(self.add_dom(), 800000)
        self.configure('platinum_stack', threshold=500000)
        self.assertNotIn('platinum_stack', self.service_without_default_url().send_due())
        self.sent.assert_not_called()

    def test_rule_without_any_url_raises_on_send_now(self):
        self.add_platinum(self.add_dom(), 800000)
        self.configure('platinum_stack', threshold=500000)
        with self.assertRaises(ValueError):
            self.service_without_default_url().send_now('platinum_stack')

    def test_networth_lists_as_many_dominions_as_the_threshold(self):
        report = self.service.rules['networth']._report
        with patch.object(report, 'get_top_nw', return_value=[]) as top, \
                patch.object(report, 'get_unchanged_nw', return_value=[]) as unchanged:
            self.service.rules['networth'].events(7)
        top.assert_called_once_with(filter_zeroes=True, count=7)
        unchanged.assert_called_once_with(top=7)

    def test_send_now_ignores_enabled_and_what_was_sent(self):
        self.add_platinum(self.add_dom(), 800000)
        self.configure('platinum_stack', enabled=False, threshold=500000)
        self.assertEqual(1, self.service.send_now('platinum_stack'))
        self.assertEqual(1, self.service.send_now('platinum_stack'))
        self.assertEqual(2, self.sent.call_count)

    def test_send_now_with_nothing_found_sends_nothing(self):
        self.assertEqual(0, self.service.send_now('platinum_stack'))
        self.sent.assert_not_called()

    def test_spec_drop_counts_specs_not_elites(self):
        dom = self.add_dom()
        dom.barracks_spy.append(BarracksSpy(timestamp=current_od_time(),
                                            training={'unit1': {'5': 2000}, 'unit2': {'9': 1500},
                                                      'unit3': {'12': 9000}}))
        self.session.commit()
        self.assertEqual(1, len(self.service.rules['spec_drop'].events(3500)))
        self.assertEqual(0, len(self.service.rules['spec_drop'].events(3501)))

    def test_temple_drop_adds_temples_and_gryphon_nests(self):
        dom = self.add_dom()
        dom.survey_dominion.append(SurveyDominion(timestamp=current_od_time(), home=10,
                                                  constructing={'temple': {'12': 60}, 'gryphon_nest': {'11': 40},
                                                                'farm': {'12': 900}}))
        self.session.commit()
        self.assertEqual(1, len(self.service.rules['temple_drop'].events(100)))
        self.assertEqual(0, len(self.service.rules['temple_drop'].events(101)))

    def test_temple_drop_ignores_construction_that_has_finished(self):
        dom = self.add_dom()
        dom.survey_dominion.append(SurveyDominion(timestamp=current_od_time() - timedelta(hours=8), home=10,
                                                  constructing={'temple': {'4': 500}, 'gryphon_nest': {'11': 40}}))
        self.session.commit()
        self.assertEqual(1, len(self.service.rules['temple_drop'].events(40)))
        self.assertEqual(0, len(self.service.rules['temple_drop'].events(41)))

    def test_platinum_rule_ignores_an_old_clear_sight(self):
        dom = self.add_dom()
        dom.clear_sight.append(ClearSight(timestamp=current_od_time() - timedelta(hours=OPS_WINDOW_HOURS + 1),
                                          land=500, peasants=1, networth=1, prestige=250,
                                          resource_platinum=900000))
        self.session.commit()
        self.assertEqual([], self.service.rules['platinum_stack'].events(500000))

    def test_ares_rule_reports_ending_and_missing_ares(self):
        warned, last, missing, fine, expired = (self.add_dom(realm=MY_REALM) for _ in range(5))
        now = current_od_time()
        for dom, hours in ((warned, 4), (last, 1), (fine, 20)):
            dom.revelation.append(Revelation(timestamp=now - timedelta(minutes=1), spell='ares_call', duration=hours))
        missing.revelation.append(Revelation(timestamp=now - timedelta(minutes=1), spell='other_spell', duration=5))
        expired.revelation.append(Revelation(timestamp=now - timedelta(hours=3), spell='ares_call', duration=2))
        self.session.commit()
        keys = [event.key for event in self.service.rules['ares_down'].events(4)]
        self.assertEqual({f'{missing.code}:down', f'{expired.code}:down', f'{last.code}:last',
                          f'{warned.code}:warning'}, set(keys))

    def test_ares_warnings_are_sent_once_each(self):
        dom = self.add_dom(realm=MY_REALM)
        dom.revelation.append(Revelation(timestamp=current_od_time() - timedelta(minutes=1), spell='ares_call',
                                         duration=4))
        self.session.commit()
        self.configure('ares_down', enabled=True, threshold=4)
        self.assertEqual(1, self.service.send_due()['ares_down'])
        self.assertEqual(0, self.service.send_due()['ares_down'])
        dom.revelation[0].duration = 1
        self.session.commit()
        self.assertEqual(1, self.service.send_due()['ares_down'])

    def test_ares_warning_mentions_the_discord_name(self):
        named, unnamed, with_at = (self.add_dom(realm=MY_REALM) for _ in range(3))
        named.player, unnamed.player, with_at.player = 'serge', '?', '@kim'
        for dom in (named, unnamed, with_at):
            dom.revelation.append(Revelation(timestamp=current_od_time() - timedelta(minutes=1),
                                             spell='ares_call', duration=2))
        self.session.commit()
        texts = {event.key: event.text for event in self.service.rules['ares_down'].events(4)}
        self.assertEqual(f'**{named.name}** @serge: Ares ends in 2h', texts[f'{named.code}:warning'])
        self.assertEqual(f'**{unnamed.name}**: Ares ends in 2h', texts[f'{unnamed.code}:warning'])
        self.assertEqual(f'**{with_at.name}** @kim: Ares ends in 2h', texts[f'{with_at.code}:warning'])

    def test_ares_warnings_go_out_as_a_plain_message(self):
        dom = self.add_dom(realm=MY_REALM)
        dom.revelation.append(Revelation(timestamp=current_od_time() - timedelta(minutes=1), spell='ares_call',
                                         duration=2))
        self.session.commit()
        self.configure('ares_down', enabled=True, threshold=4)
        self.service.send_due()
        self.sent.assert_not_called()
        url, content = self.sent_text.call_args.args
        self.assertEqual(DEFAULT_URL, url)
        self.assertEqual(f'**Ares ending**\n**{dom.name}**: Ares ends in 2h', content)

    def test_ares_rule_skips_a_realmie_without_revelation(self):
        self.add_dom(realm=MY_REALM)
        self.session.commit()
        self.assertEqual([], self.service.rules['ares_down'].events(3))


class ListRule(Rule):
    name = 'list'
    title = 'Title'


class IconRule(ListRule):
    icon = '🚨'


class PlainRule(ListRule):
    plain = True


class MessagesTest(unittest.TestCase):

    def test_lines_are_cut_into_messages_that_fit(self):
        events = [Event(str(n), 'x' * 500) for n in range(10)]
        messages = messages_for(ListRule(), events)
        self.assertGreater(len(messages), 1)
        self.assertTrue(all(len(message.description) <= DESCRIPTION_LIMIT for message in messages))
        self.assertEqual(10, sum(len(message.description.splitlines()) for message in messages))

    def test_an_event_with_a_title_is_a_message_of_its_own(self):
        messages = messages_for(ListRule(), [Event('a', 'one', title='First'), Event('b', 'two', title='Second')])
        self.assertEqual(['First', 'Second'], [message.title for message in messages])

    def test_the_most_severe_event_sets_the_level(self):
        events = [Event('a', 'one', 'warning'), Event('b', 'two', 'critical'), Event('c', 'three')]
        message, = messages_for(ListRule(), events)
        self.assertEqual('critical', message.level)
        self.assertEqual(['one', 'two', 'three'], message.description.splitlines())

    def test_only_the_title_has_the_icon_of_the_rule(self):
        message, = messages_for(IconRule(), [Event('a', 'one')])
        self.assertEqual('🚨 Title', message.title)
        self.assertEqual('one', message.description)

    def test_a_plain_rule_makes_plain_messages_that_fit(self):
        events = [Event(str(n), 'x' * 500) for n in range(10)]
        messages = messages_for(PlainRule(), events)
        self.assertGreater(len(messages), 1)
        self.assertTrue(all(message.plain for message in messages))
        self.assertTrue(all(len(f'**{message.title}**\n{message.description}') <= CONTENT_LIMIT
                            for message in messages))

    def test_the_fields_of_an_event_reach_its_message(self):
        message, = messages_for(ListRule(), [Event('a', '', title='First', fields=(('name', 'value', True),))])
        self.assertEqual((('name', 'value', True),), message.fields)

    def test_a_ranking_is_numbered(self):
        self.assertEqual(['1. a', '2. b', '3. c'], ranked(['a', 'b', 'c']).splitlines())


if __name__ == '__main__':
    unittest.main()
