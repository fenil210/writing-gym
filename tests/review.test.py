"""Holdout review, terminal scoring, and the first-run failures those depend on."""
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import writing_gym.bridge as bridge


def card(card_id, **extra):
    data = {'id': card_id, 'sentence': extra.pop('sentence', 'Sentence ' + card_id)}
    data.update(extra)
    return data


def deck(deck_id, cards, **extra):
    data = {'kind': 'writing-gym-deck', 'version': 1, 'id': deck_id, 'title': extra.pop('title', deck_id),
            'seed': extra.pop('seed', deck_id), 'cards': cards}
    data.update(extra)
    return data


def scored(deck_id, card_id, value, reason=''):
    event = {'id': 'e-%s-%s' % (deck_id, card_id), 'sessionId': 's', 'type': 'calibration',
             'deckId': deck_id, 'cardId': card_id, 'action': 'score', 'value': value}
    if reason:
        event = [event, {'id': 'd-%s-%s' % (deck_id, card_id), 'sessionId': 's', 'type': 'calibration',
                         'deckId': deck_id, 'cardId': card_id, 'action': 'detail',
                         'value': {'score': value, 'reason': reason, 'note': ''}}]
        return event
    return [event]


class Summary(unittest.TestCase):
    def test_repeated_direction_and_a_matching_holdout(self):
        calibration = deck('cal', [
            card('t-a', pairId='t', hypothesis='preamble vs direct', variant='A', topic='timeouts'),
            card('t-b', pairId='t', hypothesis='preamble vs direct', variant='B', topic='timeouts'),
            card('m-a', pairId='m', hypothesis='preamble vs direct', variant='A', topic='migrations'),
            card('m-b', pairId='m', hypothesis='preamble vs direct', variant='B', topic='migrations'),
        ], title='Wording')
        holdout = deck('hold', [
            card('d-a', pairId='d', hypothesis='preamble vs direct', variant='A', topic='deploys'),
            card('d-b', pairId='d', hypothesis='preamble vs direct', variant='B', topic='deploys'),
        ], title='Fresh claims', stage='holdout', lesson={
            'text': 'Cut the preamble.', 'hypothesis': 'preamble vs direct', 'favor': 'B'})
        events = []
        for item in (scored('cal', 't-a', 2), scored('cal', 't-b', 4, 'wording'),
                     scored('cal', 'm-a', 1), scored('cal', 'm-b', 3),
                     scored('hold', 'd-a', 2), scored('hold', 'd-b', 4)):
            events.extend(item)
        self.assertEqual(bridge.summarize({'decks': [calibration, holdout], 'events': events}),
                         '\n'.join([
                             'Calibration',
                             'Wording',
                             '  preamble vs direct',
                             '    timeouts · A 2, B 4 (wording) → B',
                             '    migrations · A 1, B 3 → B',
                             '    same direction on 2 pairs (B). Still a hypothesis, not a rule.',
                             'Holdout',
                             'Fresh claims',
                             '  Lesson: Cut the preamble.',
                             '  Favor: B',
                             '  deploys · A 2, B 4 → agrees',
                             '  1 of 1 fresh pairs agreed with B.',
                             'A match is evidence for this check. It does not save a rule.',
                         ]))

    def test_disagreement_tie_and_unlabeled_prediction(self):
        holdout = deck('hold', [
            card('d-a', pairId='d', variant='A', topic='deploys'),
            card('d-b', pairId='d', variant='B', topic='deploys'),
            card('solo', sentence='Ship behind a flag before users can reach it.', predict='high'),
        ], title='Fresh claims', stage='holdout', lesson={'text': 'Direct should win.', 'favor': 'B'})
        events = []
        for item in (scored('hold', 'd-a', 3), scored('hold', 'd-b', 3), scored('hold', 'solo', 4)):
            events.extend(item)
        text = bridge.summarize({'decks': [holdout], 'events': events})
        self.assertIn('deploys · A 3, B 3 → tie', text)
        self.assertIn('0 of 1 fresh pairs agreed with B, with 1 tie.', text)
        self.assertIn('"Ship behind a flag before users can reach it." predicted high, scored 4 → agrees', text)
        self.assertIn('1 of 1 labeled sentences agreed.', text)
        self.assertIn('does not save a rule', text)

    def test_a_holdout_scored_before_a_lesson_is_not_silently_treated_as_calibration(self):
        holdout = deck('hold', [card('only', sentence='A fresh sentence.')], title='Fresh', stage='holdout')
        text = bridge.summarize({'decks': [holdout], 'events': scored('hold', 'only', 4)})
        self.assertIn('No lesson was sealed with this deck.', text)
        self.assertNotIn('same direction', text)

    def test_a_favored_variant_can_lose_and_mixed_pairs_stay_mixed(self):
        holdout = deck('hold', [
            card('d-a', pairId='d', variant='A', topic='deploys'),
            card('d-b', pairId='d', variant='B', topic='deploys'),
        ], title='Fresh', stage='holdout', lesson={'text': 'Direct should win.', 'favor': 'B'})
        events = []
        for item in (scored('hold', 'd-a', 4), scored('hold', 'd-b', 1)):
            events.extend(item)
        text = bridge.summarize({'decks': [holdout], 'events': events})
        self.assertIn('deploys · A 4, B 1 → disagrees', text)
        self.assertIn('0 of 1 fresh pairs agreed with B.', text)
        calibration = deck('cal', [
            card('t-a', pairId='t', hypothesis='preamble vs direct', variant='A', topic='timeouts'),
            card('t-b', pairId='t', hypothesis='preamble vs direct', variant='B', topic='timeouts'),
            card('m-a', pairId='m', hypothesis='preamble vs direct', variant='A', topic='migrations'),
            card('m-b', pairId='m', hypothesis='preamble vs direct', variant='B', topic='migrations'),
        ], title='Wording')
        mixed = []
        for item in (scored('cal', 't-a', 4), scored('cal', 't-b', 1), scored('cal', 'm-a', 1), scored('cal', 'm-b', 4)):
            mixed.extend(item)
        self.assertIn('mixed directions (A, B). No single lesson follows from this yet.',
                      bridge.summarize({'decks': [calibration], 'events': mixed}))

    def test_one_pair_stays_tentative_and_undo_removes_it(self):
        calibration = deck('cal', [
            card('t-a', pairId='t', hypothesis='preamble vs direct', variant='A', topic='timeouts'),
            card('t-b', pairId='t', hypothesis='preamble vs direct', variant='B', topic='timeouts'),
        ], title='Wording')
        events = []
        for item in (scored('cal', 't-a', 2), scored('cal', 't-b', 4)):
            events.extend(item)
        self.assertIn('one directional pair (B). Tentative until the same direction repeats.',
                      bridge.summarize({'decks': [calibration], 'events': events}))
        events.append({'id': 'undo-1', 'sessionId': 's', 'type': 'calibration', 'deckId': 'cal',
                       'cardId': 't-b', 'action': 'undo', 'value': None})
        self.assertIn('No directional contrast yet.', bridge.summarize({'decks': [calibration], 'events': events}))

    def test_terminal_order_matches_the_browser(self):
        sample = deck('d', [card('a', pairId='p'), card('b', pairId='p'), card('c', pairId='q')], title='test', seed='seed')
        script = (
            "const G=require('./writing_gym/static/core.js'); let raw='';"
            "process.stdin.on('data', chunk => raw += chunk);"
            "process.stdin.on('end', () => process.stdout.write(JSON.stringify(G.order(JSON.parse(raw)))));"
        )
        browser_order = json.loads(subprocess.run(
            ['node', '-e', script], cwd=ROOT, input=json.dumps(sample), text=True,
            capture_output=True, check=True).stdout)
        self.assertEqual([item['id'] for item in bridge.card_order(sample)], browser_order)
        self.assertNotEqual(abs(browser_order.index('a') - browser_order.index('b')), 1)


class FirstRun(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.env = {**os.environ, 'WRITING_GYM_HOME': self.temp.name}
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            self.port = str(sock.getsockname()[1])

    def tearDown(self):
        subprocess.run([sys.executable, '-m', 'writing_gym', 'stop'], cwd=ROOT, env=self.env,
                       capture_output=True, text=True, timeout=10)
        self.temp.cleanup()

    def command(self, *args, input_text=None, check=True):
        result = subprocess.run([sys.executable, *args], cwd=ROOT, env=self.env, input=input_text,
                                capture_output=True, text=True, timeout=20)
        if check and result.returncode != 0:
            raise AssertionError(result.stderr or result.stdout)
        return result

    def test_missing_bridge_and_bad_json_name_the_problem(self):
        missing = self.command('-m', 'writing_gym.bridge', 'status', check=False)
        self.assertNotEqual(missing.returncode, 0)
        self.assertIn('not running', missing.stderr)
        self.assertNotIn('session.json', missing.stderr)
        self.command('-m', 'writing_gym', 'start', '--no-browser', '--port', self.port)
        self.command('-m', 'writing_gym.bridge', 'enqueue', '-', input_text=json.dumps(
            deck('long-title', [card('long-card', sentence='A title-length check.')], title='T' * 150)))
        bad = self.command('-m', 'writing_gym.bridge', 'enqueue', '-', input_text='not json', check=False)
        self.assertIn('could not be parsed', bad.stderr)
        rejected = self.command('-m', 'writing_gym.bridge', 'enqueue', '-', input_text=json.dumps(
            deck('bad', [card('c', predict='maybe')])), check=False)
        self.assertIn('Invalid card predict', rejected.stderr)

    def test_taken_port_is_the_port(self):
        held = socket.socket()
        held.bind(('127.0.0.1', 0))
        port = str(held.getsockname()[1])
        held.listen(1)
        self.addCleanup(held.close)
        result = self.command('-m', 'writing_gym', 'start', '--no-browser', '--port', port, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('already in use', result.stderr)
        self.assertNotIn('data directory', result.stderr)

    def test_localhost_serves_the_app_and_a_foreign_origin_does_not(self):
        self.command('-m', 'writing_gym', 'start', '--no-browser', '--port', self.port)
        page = urllib.request.Request('http://127.0.0.1:%s/' % self.port,
                                      headers={'Host': 'localhost:%s' % self.port})
        with urllib.request.urlopen(page, timeout=5) as response:
            self.assertIn(b'Writing Gym', response.read())
        session = json.loads((Path(self.temp.name) / 'session.json').read_text())
        pair = urllib.request.Request(
            'http://127.0.0.1:%s/api/pair' % self.port, data=b'{}', method='POST',
            headers={'Host': 'localhost:%s' % self.port, 'Origin': 'http://localhost:%s' % self.port,
                     'Sec-Fetch-Site': 'same-origin', 'Content-Type': 'application/json'})
        with urllib.request.urlopen(pair, timeout=5) as response:
            self.assertEqual(json.load(response)['token'], session['token'])
        foreign = urllib.request.Request(
            'http://127.0.0.1:%s/api/state' % self.port,
            headers={'Authorization': 'Bearer ' + session['token'], 'Origin': 'https://example.com'})
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(foreign, timeout=5)
        self.assertEqual(caught.exception.code, 403)

    def scores_for(self, sample, high='B', low='A'):
        lines = []
        for card_id in [item['id'] for item in bridge.card_order(sample)]:
            variant = next(item['variant'] for item in sample['cards'] if item['id'] == card_id)
            lines.append('4' if variant == high else '2' if variant == low else '3')
        return '\n'.join(lines) + '\n'

    def test_rate_hides_the_lesson_and_review_checks_it(self):
        self.command('-m', 'writing_gym', 'start', '--no-browser', '--port', self.port)
        calibration = deck('cal', [
            card('t-a', sentence='When it comes to timeouts, a thirty-second timeout can keep someone waiting after the work has failed.',
                 pairId='t', hypothesis='HYPOTHESIS-TOKEN', variant='A', topic='timeouts', context='The work can fail first.'),
            card('t-b', sentence='A thirty-second timeout can keep someone waiting after the work has failed.',
                 pairId='t', hypothesis='HYPOTHESIS-TOKEN', variant='B', topic='timeouts'),
            card('m-a', sentence='To understand the slow migration, adding an index first can shorten the update.',
                 pairId='m', hypothesis='HYPOTHESIS-TOKEN', variant='A', topic='migrations'),
            card('m-b', sentence='Adding an index before the migration can shorten the update.',
                 pairId='m', hypothesis='HYPOTHESIS-TOKEN', variant='B', topic='migrations'),
        ], title='Wording')
        holdout = deck('hold', [
            card('d-a', sentence='Regarding feature flags, deploying behind a flag lets a team ship code before users can reach it.',
                 pairId='d', hypothesis='HYPOTHESIS-TOKEN', variant='A', topic='deploys'),
            card('d-b', sentence='Deploying behind a flag lets a team ship code before users can reach it.',
                 pairId='d', hypothesis='HYPOTHESIS-TOKEN', variant='B', topic='deploys'),
        ], title='Fresh claims', stage='holdout', lesson={
            'text': 'LESSON-SECRET Cut the preamble.', 'hypothesis': 'HYPOTHESIS-TOKEN', 'favor': 'B'})
        self.command('-m', 'writing_gym.bridge', 'enqueue', '-', input_text=json.dumps(calibration))
        rated = self.command('-m', 'writing_gym.bridge', 'rate', '--deck', 'cal', input_text='nope\n1\nz\n' + self.scores_for(calibration))
        self.assertNotIn('HYPOTHESIS-TOKEN', rated.stdout)
        self.assertIn('The work can fail first.', rated.stdout)
        self.assertIn('Saved 2 / 4.', rated.stdout)
        self.assertIn('Saved 4 / 4.', rated.stdout)
        before = (Path(self.temp.name) / 'queue.json').read_text()
        reported = self.command('-m', 'writing_gym.bridge', 'review')
        self.assertEqual((Path(self.temp.name) / 'queue.json').read_text(), before)
        self.assertIn('same direction on 2 pairs (B)', reported.stdout)
        self.assertNotIn('LESSON-SECRET', reported.stdout)
        self.command('-m', 'writing_gym.bridge', 'enqueue', '-', input_text=json.dumps(holdout))
        blinded = self.command('-m', 'writing_gym.bridge', 'rate', '--deck', 'hold', input_text=self.scores_for(holdout))
        self.assertNotIn('LESSON-SECRET', blinded.stdout)
        self.assertNotIn('HYPOTHESIS-TOKEN', blinded.stdout)
        self.assertIn('Deploying behind a flag', blinded.stdout)
        checked = self.command('-m', 'writing_gym.bridge', 'review')
        self.assertIn('LESSON-SECRET Cut the preamble.', checked.stdout)
        self.assertIn('1 of 1 fresh pairs agreed with B.', checked.stdout)
        self.assertIn('does not save a rule', checked.stdout)
        status = json.loads(self.command('-m', 'writing_gym.bridge', 'status').stdout)
        self.assertEqual(status['context'], {})


if __name__ == '__main__':
    unittest.main(verbosity=2)
