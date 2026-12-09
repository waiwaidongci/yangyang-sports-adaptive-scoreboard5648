"""Slow-receipt standby review: adjudicate a backup scoreboard from probe acknowledgements.

A review (a "场") opens one batch of acknowledgement probes per candidate board.
Each probe is either answered by its cutoff (on-time evidence), answered after the
cutoff (late evidence that belongs to the next review only), or still waiting
(pending). Pending probes are never counted as completed evidence, while a board is
not disqualified merely because some of its probes remain unanswered: it stays
eligible whenever its completed, on-time probes reach the quorum within the wait
budget. The adjudication result is stored once, so retrying the same review never
produces a second judgment.
"""
from json import loads

from ..codec import encode
from ..errors import ServiceError
from .editions import identifier, integer

DEFAULT_PROBES = 100
DEFAULT_WAIT_BUDGET = 30
MAX_BOARDS = 30
MAX_LIMIT = 500

BELOW_QUORUM = 'below_quorum'
WAIT_EXCEEDED = 'wait_exceeded'


def configure(db):
    db.execute('''CREATE TABLE IF NOT EXISTS backup_review(
        review TEXT PRIMARY KEY, scope TEXT NOT NULL, opened_at INTEGER NOT NULL,
        cutoff INTEGER NOT NULL, wait_budget INTEGER NOT NULL, probes_per_board INTEGER NOT NULL,
        quorum INTEGER NOT NULL, boards TEXT NOT NULL, prior_review TEXT,
        judged_at INTEGER, judgment TEXT,
        FOREIGN KEY(prior_review) REFERENCES backup_review(review)
    )''')
    db.execute('''CREATE TABLE IF NOT EXISTS backup_receipt(
        review TEXT NOT NULL, board TEXT NOT NULL, probe INTEGER NOT NULL,
        sent_at INTEGER NOT NULL, received_at INTEGER, latency INTEGER, on_time INTEGER,
        PRIMARY KEY(review, board, probe),
        FOREIGN KEY(review) REFERENCES backup_review(review)
    )''')
    db.execute('CREATE INDEX IF NOT EXISTS backup_receipt_review_board '
               'ON backup_receipt(review, board, received_at)')


def _load(db, review):
    row = db.execute('SELECT * FROM backup_review WHERE review=?', (review,)).fetchone()
    if row is None:
        raise ServiceError(404, 'unknown_review', 'The backup review does not exist')
    return row


def _boards(row):
    # Stored as a JSON array; kept ordered so ranking ties are deterministic.
    return loads(row['boards'])


def open_review(db, data):
    review = identifier(data['review'], 'review')
    scope = identifier(data['scope'], 'scope')
    opened_at = integer(data['opened_at'], 'opened_at')
    cutoff = integer(data['cutoff'], 'cutoff')
    if cutoff <= opened_at:
        raise ValueError('cutoff must follow opened_at')
    boards = data['boards']
    if not isinstance(boards, list) or not 1 <= len(boards) <= MAX_BOARDS:
        raise ValueError(f'boards must contain 1–{MAX_BOARDS} identifiers')
    boards = [identifier(value, 'board') for value in boards]
    if len(boards) != len(set(boards)):
        raise ValueError('board identifiers must be unique')
    probes = integer(data.get('probes_per_board', DEFAULT_PROBES), 'probes_per_board', 1, 1000)
    wait_budget = integer(data.get('wait_budget', DEFAULT_WAIT_BUDGET), 'wait_budget', 1)
    quorum = integer(data.get('quorum', probes // 2 + 1), 'quorum', 1, probes)
    prior_name = data.get('prior_review')
    prior = None
    if prior_name is not None:
        prior = identifier(prior_name, 'prior_review')
        previous = _load(db, prior)
        if previous['scope'] != scope:
            raise ServiceError(409, 'prior_review_scope', 'The prior review belongs to another scope')
    if db.execute('SELECT 1 FROM backup_review WHERE review=?', (review,)).fetchone():
        raise ServiceError(409, 'review_exists', 'Open a new review for a replacement batch')
    db.execute('''INSERT INTO backup_review(review,scope,opened_at,cutoff,wait_budget,
        probes_per_board,quorum,boards,prior_review) VALUES(?,?,?,?,?,?,?,?,?)''',
               (review, scope, opened_at, cutoff, wait_budget, probes, quorum,
                encode(boards), prior))
    db.executemany('INSERT INTO backup_receipt(review,board,probe,sent_at) VALUES(?,?,?,?)',
                   [(review, board, probe, opened_at)
                    for board in boards for probe in range(1, probes + 1)])
    return {'review': review, 'scope': scope, 'opened_at': opened_at, 'cutoff': cutoff,
            'wait_budget': wait_budget, 'probes_per_board': probes, 'quorum': quorum,
            'boards': boards, 'prior_review': prior, 'pending_probes': probes * len(boards)}


def _classify(row, received_at):
    if received_at < row['opened_at']:
        raise ValueError('received_at must not precede the probe dispatch time')
    latency = received_at - row['opened_at']
    return latency, int(received_at <= row['cutoff'])


def _record_one(db, row, entry):
    review = row['review']
    board = identifier(entry['board'], 'board')
    if board not in _boards(row):
        raise ServiceError(404, 'unknown_board', 'The board is not part of this review')
    probe = integer(entry['probe'], 'probe', 1, row['probes_per_board'])
    received_at = integer(entry['received_at'], 'received_at')
    latency, on_time = _classify(row, received_at)
    existing = db.execute('SELECT received_at FROM backup_receipt WHERE review=? AND board=? AND probe=?',
                          (review, board, probe)).fetchone()
    if existing is None:
        raise ServiceError(404, 'unknown_probe', 'The probe slot was not allocated for this review')
    if existing['received_at'] is not None:
        if existing['received_at'] != received_at:
            raise ServiceError(409, 'receipt_clash', 'An answered probe cannot change its receipt time')
        return False
    db.execute('''UPDATE backup_receipt SET received_at=?, latency=?, on_time=?
        WHERE review=? AND board=? AND probe=?''',
               (received_at, latency, on_time, review, board, probe))
    return True


def record_receipt(db, data):
    review = identifier(data['review'], 'review')
    row = _load(db, review)
    entries = data.get('receipts')
    if entries is None:
        entries = [{key: data[key] for key in ('board', 'probe', 'received_at')}]
    if not isinstance(entries, list) or not entries:
        raise ValueError('receipts must be a nonempty array')
    recorded = reused = on_time = late = 0
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError('Each receipt must be an object')
        if _record_one(db, row, entry):
            recorded += 1
        else:
            reused += 1
    counts = db.execute('''SELECT coalesce(sum(on_time),0) AS on_time,
        coalesce(sum(CASE WHEN on_time=0 THEN 1 ELSE 0 END),0) AS late
        FROM backup_receipt WHERE review=? AND received_at IS NOT NULL''', (review,)).fetchone()
    return {'review': review, 'recorded': recorded, 'reused': reused,
            'on_time': counts['on_time'], 'late': counts['late']}


def _board_cards(db, row):
    review = row['review']
    cards = []
    for board in _boards(row):
        stats = db.execute('''SELECT
            count(*) AS probes,
            coalesce(sum(CASE WHEN received_at IS NOT NULL AND on_time=1 THEN 1 ELSE 0 END),0) AS on_time,
            coalesce(sum(CASE WHEN on_time=0 THEN 1 ELSE 0 END),0) AS late,
            coalesce(sum(CASE WHEN received_at IS NULL THEN 1 ELSE 0 END),0) AS pending,
            max(CASE WHEN on_time=1 THEN latency END) AS max_on_time_latency
            FROM backup_receipt WHERE review=? AND board=?''', (review, board)).fetchone()
        on_time, pending = stats['on_time'], stats['pending']
        max_latency = stats['max_on_time_latency']
        eligible, reason, message = True, None, None
        # Pending and late probes are never counted as completed evidence.
        if on_time < row['quorum']:
            eligible = False
            reason = BELOW_QUORUM
            message = (f'only {on_time} of {row["quorum"]} required receipts completed on time; '
                       f'{pending} probes are still waiting and are not counted')
        elif max_latency > row['wait_budget']:
            eligible = False
            reason = WAIT_EXCEEDED
            message = f'slowest on-time receipt took {max_latency}s, above the wait budget of {row["wait_budget"]}s'
        cards.append({'board': board, 'probes': stats['probes'], 'on_time': on_time,
                      'late': stats['late'], 'pending': pending,
                      'max_on_time_latency': max_latency, 'eligible': eligible,
                      'reason': reason, 'message': message})
    return cards


def _inherited_late(db, row):
    if row['prior_review'] is None:
        return None
    rows = db.execute('''SELECT board, count(*) AS late FROM backup_receipt
        WHERE review=? AND on_time=0 GROUP BY board ORDER BY board''', (row['prior_review'],)).fetchall()
    return {'prior_review': row['prior_review'], 'late_receipts': {r['board']: r['late'] for r in rows}}


def adjudicate(db, data):
    review = identifier(data['review'], 'review')
    at = integer(data['at'], 'at')
    row = _load(db, review)
    if at < row['cutoff']:
        raise ServiceError(409, 'review_still_open', 'Adjudication is only allowed after the cutoff')
    if row['judgment'] is not None:
        return {**loads(row['judgment']), 'judged_now': False}
    cards = _board_cards(db, row)
    eligible = [card for card in cards if card['eligible']]
    ranked = sorted(eligible, key=lambda card: (-card['on_time'],
                                                card['max_on_time_latency'], card['board']))
    backup_board = ranked[0]['board'] if ranked else None
    rejections = [{'board': card['board'], 'reason': card['reason'], 'message': card['message']}
                  for card in cards if not card['eligible']]
    judgment = {'review': review, 'scope': row['scope'], 'cutoff': row['cutoff'],
                'wait_budget': row['wait_budget'], 'quorum': row['quorum'],
                'probes_per_board': row['probes_per_board'], 'judged_at': at,
                'backup_board': backup_board, 'boards': cards, 'rejections': rejections,
                'inherited_late_feedback': _inherited_late(db, row)}
    db.execute('UPDATE backup_review SET judged_at=?, judgment=? WHERE review=?',
               (at, encode(judgment), review))
    return {**judgment, 'judged_now': True}


def read_review(db, data):
    row = _load(db, identifier(data['review'], 'review'))
    cards = _board_cards(db, row)
    response = {'review': row['review'], 'scope': row['scope'], 'opened_at': row['opened_at'],
                'cutoff': row['cutoff'], 'wait_budget': row['wait_budget'],
                'probes_per_board': row['probes_per_board'], 'quorum': row['quorum'],
                'boards': _boards(row), 'prior_review': row['prior_review'],
                'cards': cards, 'closed': False, 'judgment': None,
                'inherited_late_feedback': _inherited_late(db, row)}
    if row['judgment'] is not None:
        response['closed'] = True
        response['judgment'] = loads(row['judgment'])
    return response


def read_receipts(db, data):
    row = _load(db, identifier(data['review'], 'review'))
    review = row['review']
    limit = integer(data.get('limit', 100), 'limit', 1, MAX_LIMIT)
    query = 'SELECT board,probe,sent_at,received_at,latency,on_time FROM backup_receipt WHERE review=?'
    args = [review]
    board = data.get('board')
    if board is not None:
        board = identifier(board, 'board')
        if board not in _boards(row):
            raise ServiceError(404, 'unknown_board', 'The board is not part of this review')
        query += ' AND board=?'
        args.append(board)
    if data.get('probe') is not None:
        probe = integer(data['probe'], 'probe', 1, row['probes_per_board'])
        query += ' AND probe=?'
        args.append(probe)
    after_board = data.get('after_board')
    if after_board is not None:
        after_board = identifier(after_board, 'after_board')
        after_probe = integer(data.get('after_probe', 0), 'after_probe', 0)
        query += ' AND (board>? OR (board=? AND probe>?))'
        args.extend([after_board, after_board, after_probe])
    query += ' ORDER BY board, probe LIMIT ?'
    args.append(limit + 1)
    rows = db.execute(query, args).fetchall()
    items = []
    for record in rows[:limit]:
        item = dict(record)
        if item['received_at'] is None:
            item['state'] = 'pending'
        else:
            item['state'] = 'on_time' if item['on_time'] else 'late'
        items.append(item)
    next_cursor = None
    if len(rows) > limit:
        last = items[-1]
        next_cursor = {'after_board': last['board'], 'after_probe': last['probe']}
    return {'review': review, 'items': items, 'next': next_cursor, 'limit': limit}
