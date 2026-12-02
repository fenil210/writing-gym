#!/usr/bin/env python3
"""Private loopback queue for a locally running Writing Gym and writing agent."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import secrets
import sys
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import parse_qs, urlsplit
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PACKAGE = Path(__file__).resolve().parent
REPO = PACKAGE.parent
STATIC = PACKAGE / 'static'
HOME = Path(os.environ.get('WRITING_GYM_HOME', Path.home() / '.writing-gym')).expanduser()
MAX_BODY = 250_000
ID = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$')
FILES = {'/': 'index.html', '/index.html': 'index.html', '/style.css': 'style.css',
         '/core.js': 'core.js', '/fixtures.js': 'fixtures.js', '/app.js': 'app.js',
         '/bridge-client.js': 'bridge-client.js'}
TYPES = {'.html': 'text/html; charset=utf-8', '.css': 'text/css; charset=utf-8',
         '.js': 'text/javascript; charset=utf-8'}


def atomic_json(path, value):
    temporary = path.with_suffix('.tmp')
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as output:
        json.dump(value, output, ensure_ascii=False)
        output.flush()
        os.fsync(output.fileno())
    os.replace(temporary, path)


def validate_lesson(lesson):
    if not isinstance(lesson, dict):
        raise ValueError('Invalid lesson')
    text = lesson.get('text')
    if not isinstance(text, str) or not text.strip() or len(text) > 500:
        raise ValueError('Invalid lesson')
    for field, limit in (('hypothesis', 500), ('favor', 200)):
        if field not in lesson:
            continue
        value = lesson[field]
        if not isinstance(value, str) or not value.strip() or len(value) > limit:
            raise ValueError('Invalid lesson ' + field)


def validate_deck(deck):
    if not isinstance(deck, dict) or deck.get('kind') != 'writing-gym-deck' or deck.get('version') != 1:
        raise ValueError('Expected a version 1 Writing Gym deck')
    for key, limit in (('id', 100), ('title', 150), ('seed', 100)):
        if not isinstance(deck.get(key), str) or not deck[key].strip() or len(deck[key]) > limit:
            raise ValueError('Invalid deck ' + key)
    if not ID.fullmatch(deck['id']) or deck['id'] in ('__proto__', 'constructor', 'prototype'):
        raise ValueError('Invalid deck ID')
    if 'stage' in deck and deck['stage'] not in ('calibrate', 'holdout'):
        raise ValueError('Invalid deck stage')
    if 'lesson' in deck:
        validate_lesson(deck['lesson'])
    cards = deck.get('cards')
    if not isinstance(cards, list) or not 1 <= len(cards) <= 100:
        raise ValueError('Deck requires 1–100 cards')
    ids = set()
    for card in cards:
        if not isinstance(card, dict) or not isinstance(card.get('id'), str) or not ID.fullmatch(card['id']):
            raise ValueError('Invalid card ID')
        if card['id'] in ids or card['id'] in ('__proto__', 'constructor', 'prototype'):
            raise ValueError('Duplicate or reserved card ID')
        ids.add(card['id'])
        if not isinstance(card.get('sentence'), str) or not card['sentence'].strip() or len(card['sentence']) > 2000:
            raise ValueError('Invalid card sentence')
        for field, limit in [('context', 150), ('pairId', 100), ('hypothesis', 500), ('variant', 200), ('topic', 200)]:
            if field in card and (not isinstance(card[field], str) or len(card[field]) > limit):
                raise ValueError('Invalid card ' + field)
        if 'predict' in card and card['predict'] not in ('high', 'low'):
            raise ValueError('Invalid card predict')


def fnv(text):
    # Same 32-bit FNV-1a as core.js, so terminal and browser show one order.
    hash_value = 2166136261
    for char in text:
        hash_value ^= ord(char)
        hash_value = (hash_value * 16777619) & 0xFFFFFFFF
    return hash_value


def card_order(deck):
    pending = sorted(deck['cards'], key=lambda card: (fnv(deck['seed'] + ':' + card['id']), card['id']))
    ordered = []
    while pending:
        last = ordered[-1] if ordered else None
        index = 0
        if last is not None:
            for candidate, card in enumerate(pending):
                if not card.get('pairId') or card.get('pairId') != last.get('pairId'):
                    index = candidate
                    break
        ordered.append(pending.pop(index))
    return ordered


def calibration_results(events):
    latest = {}
    for event in events or []:
        if not isinstance(event, dict) or event.get('type') != 'calibration':
            continue
        deck_id, card_id = event.get('deckId'), event.get('cardId')
        if not isinstance(deck_id, str) or not isinstance(card_id, str):
            continue
        key = (deck_id, card_id)
        action = event.get('action')
        if action == 'score' and event.get('value') in (1, 2, 3, 4):
            latest[key] = {'score': event['value'], 'skipped': False, 'reason': '', 'note': ''}
        elif action == 'skip':
            latest[key] = {'score': None, 'skipped': True, 'reason': '', 'note': ''}
        elif action == 'undo':
            latest.pop(key, None)
        elif action == 'detail' and key in latest and isinstance(event.get('value'), dict):
            value = event['value']
            if isinstance(value.get('reason'), str):
                latest[key]['reason'] = value['reason']
            if isinstance(value.get('note'), str):
                latest[key]['note'] = value['note']
    return latest


def results_by_deck(data):
    grouped = {}
    for (deck_id, card_id), result in calibration_results(data.get('events') or []).items():
        grouped.setdefault(deck_id, {})[card_id] = None if result['skipped'] else result['score']
    return grouped


def _cards(deck):
    return [card for card in deck.get('cards') or [] if isinstance(card, dict) and isinstance(card.get('id'), str)]


def _is_holdout(deck):
    return deck.get('stage') == 'holdout' or isinstance(deck.get('lesson'), dict)


def _pair_groups(cards):
    groups, order = {}, []
    for card in cards:
        pair_id = card.get('pairId') or ''
        if not pair_id:
            continue
        if pair_id not in groups:
            groups[pair_id] = []
            order.append(pair_id)
        groups[pair_id].append(card)
    return [(pair_id, groups[pair_id]) for pair_id in order]


def _label(card):
    return card.get('variant') or card['id']


def _topic(cards):
    for card in cards:
        if isinstance(card.get('topic'), str) and card['topic'].strip():
            return card['topic'].strip()
    return cards[0].get('pairId') or cards[0]['id']


def _hypothesis(cards):
    labels = [card.get('hypothesis') if isinstance(card.get('hypothesis'), str) else '' for card in cards]
    return labels[0] if len(set(labels)) == 1 else 'mixed labels'


def _clip(text):
    text = ' '.join((text or '').split())
    return text if len(text) <= 72 else text[:69] + '...'


def _scored_parts(deck_id, cards, results):
    scored, missing = [], False
    for card in cards:
        result = results.get((deck_id, card['id']))
        if not result or result['skipped'] or result['score'] is None:
            missing = True
        else:
            scored.append((card, result))
    if missing or len(scored) < 2:
        return None
    scored.sort(key=lambda item: _label(item[0]))
    parts = ', '.join('%s %d%s' % (_label(card), result['score'],
                                  ' (%s)' % result['reason'] if result.get('reason') else '')
                        for card, result in scored)
    best = max(result['score'] for _, result in scored)
    tops = [card for card, result in scored if result['score'] == best]
    winner = _label(tops[0]) if len(tops) == 1 else None
    return parts, winner


def _direction(winners):
    directional = [winner for winner in winners if winner]
    if not directional:
        return 'No directional contrast yet.'
    if len(set(directional)) > 1:
        return 'mixed directions (%s). No single lesson follows from this yet.' % ', '.join(directional)
    label = directional[0]
    if len(directional) == 1:
        return 'one directional pair (%s). Tentative until the same direction repeats.' % label
    return 'same direction on %d pairs (%s). Still a hypothesis, not a rule.' % (len(directional), label)


def _calibration_lines(deck, results):
    cards = _cards(deck)
    if not any(results.get((deck['id'], card['id'])) for card in cards):
        return []
    real_pairs = [(pair_id, group) for pair_id, group in _pair_groups(cards) if len(group) >= 2]
    paired_ids = {card['id'] for _, group in real_pairs for card in group}
    lines = [deck.get('title') or deck['id']]
    for card in cards:
        if card['id'] in paired_ids:
            continue
        result = results.get((deck['id'], card['id']))
        if not result:
            continue
        if result['skipped'] or result['score'] is None:
            lines.append('  %s · skipped' % card['id'])
        else:
            reason = ' (%s)' % result['reason'] if result.get('reason') else ''
            lines.append('  %s · %d%s' % (card['id'], result['score'], reason))
    grouped, order = {}, []
    for _, group in real_pairs:
        label = _hypothesis(group)
        if label not in grouped:
            grouped[label] = []
            order.append(label)
        grouped[label].append(group)
    if not grouped:
        lines.append('  No paired contrast in this round.')
    for label in order:
        indent = '    ' if label else '  '
        if label:
            lines.append('  %s' % label)
        winners = []
        for group in grouped[label]:
            topic = _topic(group)
            scored = _scored_parts(deck['id'], group, results)
            if scored is None:
                winners.append(None)
                lines.append('%s%s · incomplete, left out of the check' % (indent, topic))
                continue
            parts, winner = scored
            winners.append(winner)
            lines.append('%s%s · %s → %s' % (indent, topic, parts, 'tie' if winner is None else winner))
        lines.append(indent + _direction(winners))
    return lines


def _holdout_lines(deck, results):
    cards = _cards(deck)
    lines = [deck.get('title') or deck['id']]
    lesson = deck.get('lesson') if isinstance(deck.get('lesson'), dict) else None
    if lesson and isinstance(lesson.get('text'), str) and lesson['text'].strip():
        lines.append('  Lesson: %s' % ' '.join(lesson['text'].split()))
    else:
        lines.append('  No lesson was sealed with this deck.')
    favor = lesson.get('favor').strip() if lesson and isinstance(lesson.get('favor'), str) and lesson['favor'].strip() else None
    hypothesis = lesson.get('hypothesis').strip() if lesson and isinstance(lesson.get('hypothesis'), str) else None
    if favor:
        lines.append('  Favor: %s' % favor)
    if not any(results.get((deck['id'], card['id'])) for card in cards):
        lines.append('  Not scored yet.')
        return lines, False
    all_pairs = [(pair_id, group) for pair_id, group in _pair_groups(cards) if len(group) >= 2]
    selected = [item for item in all_pairs if not hypothesis or _hypothesis(item[1]) == hypothesis]
    compared = False
    if favor:
        if hypothesis and all_pairs and not selected:
            lines.append('  No pair is labeled "%s".' % hypothesis)
        elif not selected:
            lines.append('  No paired contrast to test the favored variant.')
        else:
            present = {card.get('variant') for _, group in selected for card in group if card.get('variant')}
            if favor not in present:
                lines.append('  Favor %s is not a variant on these cards (%s).' % (
                    favor, ', '.join(sorted(present)) or 'none'))
                selected = []
            agreed = disagreed = ties = 0
            for _, group in selected:
                topic = _topic(group)
                scored = _scored_parts(deck['id'], group, results)
                if scored is None:
                    lines.append('  %s · incomplete, left out of the check' % topic)
                    continue
                parts, winner = scored
                if winner is None:
                    ties += 1
                    lines.append('  %s · %s → tie' % (topic, parts))
                elif winner == favor:
                    agreed += 1
                    lines.append('  %s · %s → agrees' % (topic, parts))
                else:
                    disagreed += 1
                    lines.append('  %s · %s → disagrees' % (topic, parts))
            total = agreed + disagreed + ties
            if total:
                compared = True
                if ties:
                    lines.append('  %d of %d fresh pairs agreed with %s, with %d %s.' % (
                        agreed, total, favor, ties, 'tie' if ties == 1 else 'ties'))
                else:
                    lines.append('  %d of %d fresh pairs agreed with %s.' % (agreed, total, favor))
    predict_cards = [card for card in cards if not card.get('pairId') and card.get('predict') in ('high', 'low')]
    predicted = checked = 0
    for card in predict_cards:
        result = results.get((deck['id'], card['id']))
        shown = _clip(card.get('sentence') or card['id'])
        if not result or result['skipped'] or result['score'] is None:
            lines.append('  "%s" predicted %s, not scored' % (shown, card['predict']))
            continue
        ok = result['score'] >= 3 if card['predict'] == 'high' else result['score'] <= 2
        checked += 1
        predicted += 1 if ok else 0
        lines.append('  "%s" predicted %s, scored %d → %s' % (
            shown, card['predict'], result['score'], 'agrees' if ok else 'disagrees'))
    if checked:
        compared = True
        lines.append('  %d of %d labeled sentences agreed.' % (predicted, checked))
    if not compared and favor is None and not predict_cards and lesson and any(
            results.get((deck['id'], card['id'])) for card in cards):
        lines.append('  The lesson names no favored variant to test.')
    return lines, compared


def summarize(data):
    """Report contrasts, and whether a lesson sealed on a holdout deck matched later scores.

    Read-only. A match is not a saved rule.
    """
    if not isinstance(data, dict):
        return 'No rounds yet. Your agent sends one with: python3 -m writing_gym.bridge enqueue -'
    results = calibration_results(data.get('events') or [])
    decks = [deck for deck in data.get('decks') or [] if isinstance(deck, dict)]
    if not decks:
        return 'No rounds yet. Your agent sends one with: python3 -m writing_gym.bridge enqueue -'
    lines, compared = [], False
    calibration = []
    for deck in decks:
        if _is_holdout(deck):
            continue
        calibration.extend(_calibration_lines(deck, results))
    if calibration:
        lines.append('Calibration')
        lines.extend(calibration)
    holdout = []
    for deck in decks:
        if not _is_holdout(deck):
            continue
        block, did = _holdout_lines(deck, results)
        holdout.extend(block)
        compared = compared or did
    if holdout:
        lines.append('Holdout')
        lines.extend(holdout)
    if not lines:
        return 'No scores yet. Score the open round in the browser, or run: python3 -m writing_gym.bridge rate'
    if compared:
        lines.append('A match is evidence for this check. It does not save a rule.')
    return '\n'.join(lines)


def _post_event(session_id, fields):
    request('POST', '/api/events', {'id': secrets.token_hex(16), 'sessionId': session_id, **fields})


def rate(deck_id=None):
    """Score one waiting round from the terminal. Pair metadata and any sealed lesson stay hidden."""
    data = request('GET', '/api/status')
    session_id = data['sessionId']
    results = calibration_results(data.get('events') or [])
    chosen = order = None
    for deck in data.get('decks') or []:
        if deck_id and deck.get('id') != deck_id:
            continue
        sequence = card_order(deck)
        if any((deck['id'], card['id']) not in results for card in sequence):
            chosen, order = deck, sequence
            break
    if chosen is None:
        print('No sentence is waiting%s. Your agent sends a round with: python3 -m writing_gym.bridge enqueue -' % (
            ' in deck %s' % deck_id if deck_id else ''), flush=True)
        return
    position = 0
    while position < len(order) and (chosen['id'], order[position]['id']) in results:
        position += 1
    acted = []
    while position < len(order):
        card = order[position]
        print('%s · %d / %d' % (chosen.get('title') or chosen['id'], position + 1, len(order)), flush=True)
        if isinstance(card.get('context'), str) and card['context'].strip():
            print(card['context'], flush=True)
            print(flush=True)
        print(card.get('sentence') or '', flush=True)
        print(flush=True)
        print('Score 1–4, s skip, z undo, q quit', flush=True)
        try:
            print('> ', end='', flush=True)
            line = sys.stdin.readline()
            if line == '':
                raise EOFError
            choice = line.strip().lower()
        except (EOFError, KeyboardInterrupt):
            print('\nStopped. Resume with: python3 -m writing_gym.bridge rate', flush=True)
            return
        if choice in ('1', '2', '3', '4'):
            _post_event(session_id, {'type': 'calibration', 'deckId': chosen['id'], 'cardId': card['id'],
                                     'action': 'score', 'value': int(choice)})
            results[(chosen['id'], card['id'])] = {'score': int(choice), 'skipped': False, 'reason': '', 'note': ''}
            acted.append(card['id'])
            print('Saved %s / 4.' % choice, flush=True)
            position += 1
        elif choice == 's':
            _post_event(session_id, {'type': 'calibration', 'deckId': chosen['id'], 'cardId': card['id'],
                                     'action': 'skip', 'value': None})
            results[(chosen['id'], card['id'])] = {'score': None, 'skipped': True, 'reason': '', 'note': ''}
            acted.append(card['id'])
            print('Skipped.', flush=True)
            position += 1
        elif choice == 'z':
            if not acted:
                print('Nothing to undo.', flush=True)
                continue
            last = acted.pop()
            _post_event(session_id, {'type': 'calibration', 'deckId': chosen['id'], 'cardId': last,
                                     'action': 'undo', 'value': None})
            results.pop((chosen['id'], last), None)
            position = next(index for index, item in enumerate(order) if item['id'] == last)
            print('Undid the last score.', flush=True)
        elif choice == 'q':
            print('Stopped. Resume with: python3 -m writing_gym.bridge rate', flush=True)
            return
        else:
            print('Enter 1, 2, 3, 4, s, z, or q.', flush=True)
    print('Round complete. See what the scores support with: python3 -m writing_gym.bridge review', flush=True)


class Bridge:
    def __init__(self):
        self.path = HOME / 'queue.json'
        self.condition = threading.Condition()
        self.watchers = 0
        self.pairing_armed = False
        self.data = json.loads(self.path.read_text()) if self.path.exists() else {
            'sessionId': secrets.token_hex(16), 'decks': [], 'proposals': [], 'events': [], 'context': {}}

    def save(self):
        atomic_json(self.path, self.data)


class Handler(BaseHTTPRequestHandler):
    server_version = 'WritingGym/1'

    def log_message(self, *args):
        pass  # URLs and private material never enter the server log.

    def send(self, status, data, content_type='application/json; charset=utf-8'):
        body = data if isinstance(data, bytes) else json.dumps(data, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Content-Security-Policy', "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(body)

    def loopback(self):
        port = self.server.server_address[1]
        hosts = {'127.0.0.1:%d' % port, 'localhost:%d' % port}
        return hosts, {'http://' + host for host in hosts}

    def allowed(self, api=False):
        if self.client_address[0] != '127.0.0.1':
            return False
        hosts, origins = self.loopback()
        if (self.headers.get('Host') or '').lower() not in hosts:
            return False
        origin = self.headers.get('Origin')
        if origin and origin.lower() not in origins:
            return False
        if api and not secrets.compare_digest(self.headers.get('Authorization', ''), 'Bearer ' + self.server.token):
            return False
        return True

    def do_GET(self):
        if not self.allowed(self.path.startswith('/api/')):
            return self.send(403, {'error': 'Not paired or invalid local origin'})
        if self.path in FILES:
            target = STATIC / FILES[self.path]
            return self.send(200, target.read_bytes(), TYPES[target.suffix])
        bridge = self.server.bridge
        with bridge.condition:
            if self.path == '/api/state':
                return self.send(200, {'sessionId': bridge.data['sessionId'], 'decks': bridge.data['decks'],
                                       'proposals': bridge.data['proposals'], 'listening': bridge.watchers > 0,
                                       'results': results_by_deck(bridge.data)})
            if self.path == '/api/status':
                return self.send(200, bridge.data)
            parsed = urlsplit(self.path)
            query = parse_qs(parsed.query)
            if parsed.path == '/api/agent-state':
                deck_id = query.get('deck', [''])[0]
                decks = bridge.data['decks']
                selected = next((deck for deck in decks if deck['id'] == deck_id), None) if deck_id else None
                if deck_id and not selected:
                    return self.send(404, {'error': 'Unknown deck'})
                context = bridge.data['context']
                return self.send(200, {'sessionId': bridge.data['sessionId'],
                    'decks': [{'id': d['id'], 'title': d['title'], 'cards': len(d['cards'])} for d in decks[:100]],
                    'moreDecks': len(decks) > 100, 'deck': selected, 'context': context,
                    'eventCount': len(bridge.data['events']), 'review': summarize(bridge.data)})
            if parsed.path == '/api/feedback':
                try:
                    after = max(0, int(query.get('after', ['0'])[0]))
                    limit = min(100, max(1, int(query.get('limit', ['50'])[0])))
                except ValueError:
                    return self.send(400, {'error': 'Invalid cursor or limit'})
                if after > len(bridge.data['events']):
                    return self.send(400, {'error': 'Cursor is beyond the event log'})
                candidates = bridge.data['events'][after:after + limit]
                events = []
                size = 0
                for event in candidates:
                    item_size = len(json.dumps(event, ensure_ascii=False).encode())
                    if events and size + item_size > 200_000:
                        break
                    events.append(event)
                    size += item_size
                cursor = after + len(events)
                return self.send(200, {'events': events, 'cursor': cursor,
                                       'hasMore': cursor < len(bridge.data['events'])})
            if self.path.startswith('/api/watch?'):
                try:
                    after = max(0, int(self.path.split('after=', 1)[1].split('&', 1)[0]))
                except (ValueError, IndexError):
                    return self.send(400, {'error': 'Invalid event cursor'})
                bridge.watchers += 1
                try:
                    bridge.condition.wait_for(lambda: len(bridge.data['events']) > after, timeout=20)
                    return self.send(200, {'events': bridge.data['events'][after:], 'cursor': len(bridge.data['events'])})
                finally:
                    bridge.watchers -= 1
        return self.send(404, {'error': 'Not found'})

    def do_POST(self):
        if self.path == '/api/pair':
            _, origins = self.loopback()
            origin = (self.headers.get('Origin') or '').lower()
            if not self.allowed(False) or origin not in origins or self.headers.get('Sec-Fetch-Site') != 'same-origin':
                return self.send(403, {'error': 'Pairing requires the local app page'})
            with self.server.bridge.condition:
                if not self.server.bridge.pairing_armed:
                    return self.send(403, {'error': 'Run the start command to enable pairing'})
                self.server.bridge.pairing_armed = False
            return self.send(200, {'token': self.server.token})
        if not self.allowed(True):
            return self.send(403, {'error': 'Not paired or invalid local origin'})
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if length <= 0 or length > MAX_BODY:
                raise ValueError('Invalid request size')
            payload = json.loads(self.rfile.read(length))
            if not isinstance(payload, dict):
                raise ValueError('Expected an object')
            bridge = self.server.bridge
            with bridge.condition:
                data = bridge.data
                if self.path == '/api/arm-pair':
                    bridge.pairing_armed = True
                elif self.path == '/api/shutdown':
                    threading.Timer(0.1, self.server.shutdown).start()
                elif self.path == '/api/decks':
                    validate_deck(payload)
                    existing = {card['id'] for deck in data['decks'] for card in deck['cards']}
                    if any(deck['id'] == payload['id'] for deck in data['decks']) or any(card['id'] in existing for card in payload['cards']):
                        raise ValueError('Deck or card ID already exists')
                    data['decks'].append(payload)
                elif self.path == '/api/proposals':
                    if not isinstance(payload.get('sentence'), str) or not payload['sentence'].strip() or len(payload['sentence']) > 2000:
                        raise ValueError('Invalid candidate')
                    if not isinstance(payload.get('section'), str) or not payload['section'].strip() or len(payload['section']) > 100:
                        raise ValueError('Invalid section')
                    payload = {'id': secrets.token_hex(16), 'sentence': payload['sentence'], 'section': payload['section']}
                    data['proposals'].append(payload)
                elif self.path == '/api/events':
                    if not isinstance(payload.get('id'), str) or not ID.fullmatch(payload['id']):
                        raise ValueError('Invalid event ID')
                    if payload.get('sessionId') != data['sessionId']:
                        raise ValueError('Wrong session')
                    if not any(event['id'] == payload['id'] for event in data['events']):
                        data['events'].append(payload)
                elif self.path == '/api/context':
                    data['context'] = payload
                else:
                    return self.send(404, {'error': 'Not found'})
                bridge.save()
                bridge.condition.notify_all()
            return self.send(200, {'ok': True})
        except (ValueError, TypeError, json.JSONDecodeError) as error:
            return self.send(400, {'error': str(error)})


def request(method, path, payload=None, timeout=25):
    session = json.loads((HOME / 'session.json').read_text())
    data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode()
    req = urllib.request.Request('http://127.0.0.1:%s%s' % (session['port'], path), data=data, method=method,
                                 headers={'Authorization': 'Bearer ' + session['token'], 'Content-Type': 'application/json'})
    with urllib.request.urlopen(req, timeout=timeout) as response:
        return json.load(response)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    serve = commands.add_parser('serve', help='Start private local app and queue')
    serve.add_argument('--port', type=int, default=8765)
    serve.add_argument('--quiet', action='store_true', help=argparse.SUPPRESS)
    enqueue = commands.add_parser('enqueue', help='Send a version 1 deck from file, or - for stdin')
    enqueue.add_argument('file')
    proposal = commands.add_parser('propose', help='Send one Article Lab candidate')
    proposal.add_argument('--section', required=True)
    proposal.add_argument('--sentence', required=True)
    commands.add_parser('status', help='Read private queued decks, article context and feedback')
    commands.add_parser('review', help='Show contrasts and whether a sealed holdout lesson matched')
    rate_cmd = commands.add_parser('rate', help='Score the next waiting round in the terminal')
    rate_cmd.add_argument('--deck', help='Score this deck id instead of the first waiting round')
    watch = commands.add_parser('watch', help='Wait for feedback; Ctrl-C to stop')
    watch.add_argument('--after', type=int, default=0, help='Resume after this event cursor')
    args = parser.parse_args()
    HOME.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(HOME, 0o700)
    os.umask(0o077)
    if args.command == 'serve':
        lock = open(HOME / 'server.lock', 'a+')
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            sys.exit('A Writing Gym bridge is already running for this data directory.')
        bridge = Bridge()
        server = ThreadingHTTPServer(('127.0.0.1', args.port), Handler)
        server.daemon_threads = True
        server.host = '127.0.0.1:%d' % server.server_address[1]
        server.token = secrets.token_urlsafe(32)
        server.bridge = bridge
        atomic_json(HOME / 'session.json', {'port': server.server_address[1], 'token': server.token})
        if not args.quiet:
            print('Open this private pairing link in the same computer browser:', flush=True)
            print('http://%s/#pair=%s' % (server.host, server.token), flush=True)
            print('Keep this process running. Data stays in %s.' % HOME, flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
            (HOME / 'session.json').unlink(missing_ok=True)
    elif args.command == 'enqueue':
        try:
            if args.file == '-':
                data = json.load(sys.stdin)
            else:
                with open(args.file, encoding='utf-8') as source:
                    data = json.load(source)
        except json.JSONDecodeError:
            sys.exit('Deck JSON could not be parsed. Expected one version 1 writing-gym-deck object.')
        validate_deck(data)
        print(json.dumps(request('POST', '/api/decks', data)))
    elif args.command == 'propose':
        print(json.dumps(request('POST', '/api/proposals', {'section': args.section, 'sentence': args.sentence})))
    elif args.command == 'status':
        print(json.dumps(request('GET', '/api/status'), ensure_ascii=False, indent=2))
    elif args.command == 'review':
        print(summarize(request('GET', '/api/status')), flush=True)
    elif args.command == 'rate':
        rate(args.deck)
    elif args.command == 'watch':
        cursor = args.after
        print('Waiting for feedback. Stop with Ctrl-C.', file=sys.stderr, flush=True)
        while True:
            result = request('GET', '/api/watch?after=' + str(cursor))
            for event in result['events']:
                cursor += 1
                print(json.dumps({'cursor': cursor, 'event': event}, ensure_ascii=False), flush=True)


if __name__ == '__main__':
    try:
        main()
    except FileNotFoundError:
        sys.exit('Writing Gym bridge is not running. From this checkout run: python3 -m writing_gym start')
    except urllib.error.URLError as error:
        if isinstance(getattr(error, 'reason', None), ConnectionRefusedError):
            sys.exit('Writing Gym bridge is not running. From this checkout run: python3 -m writing_gym start')
        sys.exit(str(error))
    except (OSError, ValueError) as error:
        sys.exit(str(error))
