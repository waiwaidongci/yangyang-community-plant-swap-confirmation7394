"""Whole-shift reconciliation against immutable original tickets.

A shift (班) keeps two transcribed ledgers (两册). Every cell (格) is copied
correctly in at least one book; the original funnel tickets (原票) are the
authority, so cell adjudication is deterministic and yields exactly one
whole-shift account (唯一的整班账).

The module also keeps the operator-side trade-off between ticket flips
(翻票) and retained staff (留人): a plan that dominates the incumbent on
both dimensions switches the order (换单). Late original-ticket records
credit the verification hours they save to the next shift, and shift
settlement keyed by the original order (原单) is replay-safe after an
interruption without duplicating a refund (不重复退).
"""
from hashlib import blake2s
import json
import re

from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import live_sources, strategy
from .editions import active, identifier, integer

#: Cumulative funnel counters carried by every original ticket.
COUNT_FIELDS = ('sent', 'opened', 'confirmed')
#: Stock / in-flight counters that are balances rather than cumulative totals.
BALANCE_FIELDS = ('remaining', 'pending')
ALL_FIELDS = COUNT_FIELDS + BALANCE_FIELDS
#: The eight cells of the canonical two-booth shift grid (2 sources x 4 counts).
DEFAULT_GRID_FIELDS = ('sent', 'opened', 'confirmed', 'remaining')

#: Story anchors used as defaults for the verification staffing planner.
HISTORICAL_SHIFTS = 100
ONE_TICKET_SHIFTS = 93
NIGHT_TICKET_DEPTH = 4
UNIFORM_TICKET_DEPTH = 3
CONCURRENT_WORKERS = 2
CONCURRENT_CELLS = 8
P95_LATENCY_MS = 80.0

CELL_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,127}\Z')
ORDER_NAME = re.compile(r'[A-Za-z0-9._:-]{1,128}\Z')

MISSING = object()


def configure(db):
    db.execute('''CREATE TABLE IF NOT EXISTS shift_account(
        scope TEXT NOT NULL, shift TEXT NOT NULL,
        fingerprint TEXT NOT NULL, account TEXT NOT NULL,
        resolution TEXT NOT NULL, at INTEGER NOT NULL,
        PRIMARY KEY(scope, shift)
    )''')
    db.execute('''CREATE TABLE IF NOT EXISTS shift_work_credit(
        scope TEXT NOT NULL, shift TEXT NOT NULL, ticket TEXT NOT NULL,
        hours INTEGER NOT NULL, at INTEGER NOT NULL, reason TEXT NOT NULL DEFAULT '',
        target_shift TEXT NOT NULL DEFAULT '', digest TEXT NOT NULL DEFAULT '',
        PRIMARY KEY(scope, shift, ticket)
    )''')
    db.execute('''CREATE TABLE IF NOT EXISTS shift_order_settlement(
        order_id TEXT PRIMARY KEY, scope TEXT NOT NULL, shift TEXT NOT NULL,
        kind TEXT NOT NULL, amount INTEGER NOT NULL, digest TEXT NOT NULL,
        result TEXT NOT NULL, at INTEGER NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )''')


def cell_identifier(value, label='cell'):
    if not isinstance(value, str) or not CELL_NAME.fullmatch(value):
        raise ValueError(f'{label} must be a cell identifier of at most 128 characters')
    return value


def order_identifier(value, label='order_id'):
    if not isinstance(value, str) or not ORDER_NAME.fullmatch(value):
        raise ValueError(f'{label} must be 1–128 identifier characters')
    return value


def as_mapping(value, label):
    if not isinstance(value, dict):
        raise ValueError(f'{label} must be an object')
    return value


def book_cells(book, label):
    """Accept either ``{cell: value}`` or ``{'name': ..., 'cells': {...}}``."""
    book = as_mapping(book, label)
    if 'cells' in book and isinstance(book['cells'], dict):
        cells = book['cells']
    else:
        cells = book
    return {cell_identifier(cell, f'{label} cell'): value for cell, value in cells.items()}


def account_fingerprint(account):
    return blake2s(encode(account).encode('utf-8'), digest_size=16).hexdigest()


def adjudicate_cell(cell, books, authority):
    """Resolve one grid cell.

    ``books`` is the ordered pair of transcribed ledgers; ``authority`` maps
    cells to the value read from the immutable original tickets. The original
    ticket always wins when present; the returned ``correct_books`` records
    which transcriptions agree with it (the brief guarantees at least one).
    """
    first, second = books
    a_present, b_present = cell in first, cell in second
    a_value = first[cell] if a_present else MISSING
    b_value = second[cell] if b_present else MISSING
    original = authority[cell] if cell in authority else MISSING

    result = {'cell': cell, 'first': a_value if a_present else None,
              'second': b_value if b_present else None,
              'original': original if original is not MISSING else None,
              'correct_books': [], 'status': 'conflict', 'value': None}

    if original is not MISSING:
        if a_present and a_value == original:
            result['correct_books'].append(0)
        if b_present and b_value == original:
            result['correct_books'].append(1)
        result['value'] = original
        result['status'] = 'reconciled' if result['correct_books'] else 'authority_only'
        return result

    if a_present and b_present:
        if a_value == b_value:
            result['value'] = a_value
            result['correct_books'] = [0, 1]
            result['status'] = 'copies_agree'
        else:
            result['status'] = 'conflict'
    elif a_present or b_present:
        result['value'] = a_value if a_present else b_value
        result['correct_books'] = [0 if a_present else 1]
        result['status'] = 'single_copy'
    else:
        result['status'] = 'empty'
    return result


def reconcile_ledgers(cells, books, authority=None):
    """Merge two ledgers into the unique deterministic whole-shift account.

    ``cells`` is the ordered grid (格). When omitted it is the sorted union
    of authority and both books. Returns the account plus per-cell audit.
    """
    books = [book_cells(books[0], 'first ledger'), book_cells(books[1], 'second ledger')]
    authority = {cell_identifier(cell, 'authority cell'): value
                 for cell, value in (authority or {}).items()}
    if cells is None:
        cells = sorted(set(authority) | set(books[0]) | set(books[1]))
    else:
        cells = [cell_identifier(cell) for cell in cells]
        if len(cells) != len(set(cells)):
            raise ValueError('cell list must not repeat cells')

    resolutions, account, conflicts, copy_gaps = [], {}, [], []
    for cell in cells:
        resolution = adjudicate_cell(cell, books, authority)
        resolutions.append(resolution)
        if resolution['status'] == 'conflict':
            conflicts.append({'cell': cell, 'first': resolution['first'],
                              'second': resolution['second']})
        if resolution['status'] == 'authority_only':
            copy_gaps.append(cell)
        if resolution['value'] is not None and resolution['status'] != 'conflict':
            account[cell] = resolution['value']

    account = {cell: account[cell] for cell in sorted(account)}
    unique = not conflicts and len(account) == len(cells)
    return {
        'account': account,
        'cell_results': resolutions,
        'conflicts': conflicts,
        'copy_gaps': copy_gaps,
        'total_cells': len(cells),
        'reconciled_cells': len(account),
        'unique': unique,
        'fingerprint': account_fingerprint(account),
    }


def authority_for_shift(db, scope, entries, at, ttl, fields=DEFAULT_GRID_FIELDS):
    """Build the cell->value authority map from the newest original ticket
    of every listed source candidate. Only fresh usable frames count.

    Also returns structured cross-ticket cumulative regressions so the
    reconciliation report can carry the same conservation verdict as
    ``diagnose-current-inputs``.
    """
    fields = tuple(fields)
    unknown = [field for field in fields if field not in ALL_FIELDS]
    if unknown:
        raise ValueError(f'Unknown ledger field(s): {",".join(unknown)}')
    authority, states, conservation = {}, {}, []
    for key in sorted(entries):
        view = live_sources.view(db, scope, key, at, ttl)
        states[key] = {k: v for k, v in view.items() if k != 'values'}
        if view['state'] != 'fresh':
            continue
        values = view['values']
        for field in fields:
            if field in values:
                authority[f'{key}:{field}'] = values[field]
        prior_max = live_sources.prior_cumulative_max(
            db, scope, key, view['generation'], view['sequence'], at)
        for regression in strategy.cumulative_regressions(values, prior_max):
            conservation.append({'key': key, **regression,
                                 'sequence': view['sequence'], 'observed_at': view['observed_at']})
    return authority, states, conservation


# ---------------------------------------------------------------------------
# Verification staffing trade-off (翻票 vs 留人) and the 换单 switch rule.
# ---------------------------------------------------------------------------

def normalize_plan(plan, index=0):
    if not isinstance(plan, dict):
        raise ValueError('Each verification plan must be an object')
    name = plan.get('name') or plan.get('id') or f'plan-{index + 1}'
    if not isinstance(name, str) or not name.strip():
        raise ValueError('Each verification plan needs a name')
    tickets = integer(plan.get('tickets', plan.get('flips')), 'tickets', 0, 100000)
    staff = integer(plan.get('staff', plan.get('people')), 'staff', 0, 100000)
    return {'name': name, 'tickets': tickets, 'staff': staff,
            'note': str(plan.get('note', ''))}


def dominates(challenger, incumbent):
    """Pareto dominance on (tickets flipped, staff retained), both lower better."""
    return (challenger['tickets'] <= incumbent['tickets']
            and challenger['staff'] <= incumbent['staff']
            and (challenger['tickets'] < incumbent['tickets']
                 or challenger['staff'] < incumbent['staff']))


def choose_plan(plans, incumbent=None):
    """Pick the verification order under the brief's switch rule.

    A challenger that flips fewer tickets without retaining more people, or
    retains fewer people without flipping more tickets, dominates the
    incumbent and triggers 换单. Deterministic lexicographic tie-breaking.
    """
    normalized = [normalize_plan(plan, index) for index, plan in enumerate(plans)]
    if not normalized:
        raise ValueError('At least one verification plan is required')
    names = {plan['name'] for plan in normalized}
    if len(names) != len(normalized):
        raise ValueError('Verification plan names must be unique')

    current = None
    if incumbent is not None:
        incumbent_name = incumbent if isinstance(incumbent, str) else incumbent.get('name')
        current = next((plan for plan in normalized if plan['name'] == incumbent_name), None)
        if current is None:
            raise ValueError(f'Unknown incumbent plan: {incumbent_name}')

    ranked = sorted(normalized, key=lambda plan: (plan['tickets'], plan['staff'], plan['name']))
    if current is None:
        chosen = ranked[0]
        switched = False
        reason = 'best_lexicographic_plan'
    else:
        challenger = min((plan for plan in normalized if plan['name'] != current['name']
                          and dominates(plan, current)),
                         key=lambda plan: (plan['tickets'], plan['staff'], plan['name']),
                         default=None)
        if challenger is not None:
            chosen, switched, reason = challenger, True, 'dominates_incumbent'
        else:
            chosen, switched, reason = current, False, 'incumbent_not_dominated'

    return {'selected': chosen['name'], 'switched': switched, 'reason': reason,
            'plans': normalized,
            'comparison': {'incumbent': current['name'] if current else None,
                           'rule': 'fewer_tickets_or_fewer_staff_without_increase'}}


def story_plans(stats=None):
    """The canonical night-vs-uniform choice encoded by the season statistics."""
    stats = stats or {}
    shifts = integer(stats.get('shifts', HISTORICAL_SHIFTS), 'shifts', 1, 100000)
    one_ticket = integer(stats.get('one_ticket', ONE_TICKET_SHIFTS), 'one_ticket', 0, shifts)
    night_depth = integer(stats.get('night_tickets', NIGHT_TICKET_DEPTH), 'night_tickets', 1, 1000)
    uniform_depth = integer(stats.get('uniform_tickets', UNIFORM_TICKET_DEPTH),
                            'uniform_tickets', 1, 1000)
    night_staff = integer(stats.get('night_staff', night_depth), 'night_staff', 0, 1000)
    uniform_staff = integer(stats.get('uniform_staff', uniform_depth),
                            'uniform_staff', 0, 1000)
    plans = [
        {'name': 'night-check-four', 'tickets': night_depth, 'staff': night_staff,
         'note': f'Night shift keeps capacity for {night_depth} tickets'},
        {'name': 'uniform-check-three', 'tickets': uniform_depth, 'staff': uniform_staff,
         'note': f'Checking {uniform_depth} tickets every shift needs fewer staff'},
    ]
    decision = choose_plan(plans, incumbent='night-check-four')
    decision['history'] = {'shifts': shifts, 'one_ticket': one_ticket,
                           'one_ticket_rate': round(one_ticket / shifts, 4),
                           'night_total_flips': shifts * night_depth,
                           'uniform_total_flips': shifts * uniform_depth,
                           'staff_saved': night_staff - uniform_staff}
    return decision


# ---------------------------------------------------------------------------
# Action handlers.
# ---------------------------------------------------------------------------

def _parse_shift(data):
    scope = identifier(data['scope'], 'scope')
    shift = identifier(data.get('shift', data.get('shift_id', 'current-shift')), 'shift')
    at = integer(data['at'], 'at')
    return scope, shift, at


def _two_books(value, label):
    if isinstance(value, dict):
        if len(value) != 2:
            raise ValueError(f'{label} must contain exactly two books')
        return list(value.values())
    if isinstance(value, list) and len(value) == 2:
        return value
    raise ValueError(f'{label} must be a pair of ledgers')


def reconcile(db, data):
    scope, shift, at = _parse_shift(data)
    active_edition = active(db)

    explicit_cells = data.get('cells')
    if explicit_cells is not None and not isinstance(explicit_cells, list):
        raise ValueError('cells must be a list of cell identifiers')
    fields = data.get('fields', DEFAULT_GRID_FIELDS)
    if not isinstance(fields, (list, tuple)) or not fields:
        raise ValueError('fields must be a non-empty list')
    fields = list(fields)

    if 'authority' in data and data['authority'] is not None:
        authority = as_mapping(data['authority'], 'authority')
        authority_states = {}
        conservation = []
    else:
        authority, authority_states, conservation = authority_for_shift(
            db, scope, active_edition['entries'], at, active_edition['ttl'], fields)

    if 'ledgers' in data:
        books = _two_books(data['ledgers'], 'ledgers')
    elif 'books' in data:
        books = _two_books(data['books'], 'books')
    elif 'book_a' in data or 'book_b' in data or 'first_book' in data or 'second_book' in data:
        first = data.get('book_a', data.get('first_book'))
        second = data.get('book_b', data.get('second_book'))
        if first is None or second is None:
            raise ValueError('Both ledgers must be provided as book_a and book_b')
        books = [first, second]
    else:
        raise ValueError('Provide ledgers as [first_book, second_book]')

    result = reconcile_ledgers(explicit_cells, books, authority)
    result.update({'scope': scope, 'shift': shift, 'at': at,
                   'edition': active_edition['edition'], 'epoch': active_edition['epoch'],
                   'authority_states': authority_states,
                   'conservation': {'regressions': conservation,
                                     'rule': 'cumulative counters must not rewind across original tickets'}})

    carried = db.execute('''SELECT COALESCE(SUM(hours), 0) FROM shift_work_credit
        WHERE scope=? AND target_shift=?''', (scope, shift)).fetchone()[0]
    result['carried_hours'] = int(carried)

    if data.get('persist', True):
        previous = db.execute('SELECT fingerprint FROM shift_account WHERE scope=? AND shift=?',
                              (scope, shift)).fetchone()
        if previous is not None and previous['fingerprint'] != result['fingerprint']:
            raise ServiceError(409, 'shift_account_changed',
                               'The shift account already exists with a different reconciliation')
        resolution = encode({'account': result['account'], 'cell_results': result['cell_results'],
                             'conflicts': result['conflicts'], 'copy_gaps': result['copy_gaps']})
        if previous is None:
            db.execute('''INSERT INTO shift_account(scope,shift,fingerprint,account,resolution,at)
                VALUES(?,?,?,?,?,?)''',
                       (scope, shift, result['fingerprint'], encode(result['account']),
                        resolution, at))
            result['persisted'] = True
            result['reused'] = False
        else:
            result['persisted'] = True
            result['reused'] = True
    return result


def plan_action(db, data):
    if 'plans' in data:
        decision = choose_plan(data['plans'], data.get('incumbent'))
    else:
        stats = data.get('history')
        if not isinstance(stats, dict):
            stat_keys = ('shifts', 'one_ticket', 'night_tickets', 'uniform_tickets',
                         'night_staff', 'uniform_staff')
            stats = {key: data[key] for key in stat_keys if key in data}
        decision = story_plans(stats or None)
    decision.setdefault('scope', data.get('scope'))
    return decision


def record_late_credit(db, data):
    scope = identifier(data['scope'], 'scope')
    shift = identifier(data['shift'], 'shift')
    ticket = order_identifier(data['ticket'], 'ticket')
    at = integer(data['at'], 'at')
    hours = integer(data.get('hours', data.get('saved_hours', 1)), 'hours', 1, 100000)
    reason = str(data.get('reason', 'late_original_ticket'))[:120]
    target = data.get('target_shift', data.get('next_shift', ''))
    if target is not None and target != '':
        target = identifier(target, 'target_shift')
    digest = payload_hash({'scope': scope, 'shift': shift, 'ticket': ticket,
                           'hours': hours, 'at': at, 'reason': reason, 'target_shift': target})
    known = db.execute('SELECT digest FROM shift_work_credit WHERE scope=? AND shift=? AND ticket=?',
                       (scope, shift, ticket)).fetchone()
    if known is not None:
        if known['digest'] != digest:
            raise ServiceError(409, 'credit_conflict',
                               'Late ticket credit was already recorded with different content')
        total = db.execute('SELECT COALESCE(SUM(hours),0) FROM shift_work_credit WHERE scope=? AND shift=?',
                           (scope, shift)).fetchone()[0]
        carried = db.execute('''SELECT COALESCE(SUM(hours),0) FROM shift_work_credit
            WHERE scope=? AND target_shift=?''', (scope, target)).fetchone()[0] if target else 0
        return {'recorded': False, 'replayed': True, 'scope': scope, 'shift': shift,
                'ticket': ticket, 'saved_hours': hours, 'shift_hours': int(total),
                'carried_to': target or None, 'next_shift_hours': int(carried)}
    db.execute('''INSERT INTO shift_work_credit(scope,shift,ticket,hours,at,reason,target_shift,digest)
        VALUES(?,?,?,?,?,?,?,?)''', (scope, shift, ticket, hours, at, reason, target, digest))
    total = db.execute('SELECT COALESCE(SUM(hours),0) FROM shift_work_credit WHERE scope=? AND shift=?',
                       (scope, shift)).fetchone()[0]
    carried = db.execute('''SELECT COALESCE(SUM(hours),0) FROM shift_work_credit
        WHERE scope=? AND target_shift=?''', (scope, target)).fetchone()[0] if target else 0
    return {'recorded': True, 'replayed': False, 'scope': scope, 'shift': shift,
            'ticket': ticket, 'saved_hours': hours, 'shift_hours': int(total),
            'carried_to': target or None, 'next_shift_hours': int(carried),
            'digest': digest}


def read_credits(db, data):
    scope = identifier(data['scope'], 'scope')
    shift = data.get('shift')
    if shift is not None:
        shift = identifier(shift, 'shift')
        rows = db.execute('''SELECT scope,shift,ticket,hours,at,reason,target_shift
            FROM shift_work_credit WHERE scope=? AND shift=? ORDER BY at,ticket''',
            (scope, shift)).fetchall()
    else:
        rows = db.execute('''SELECT scope,shift,ticket,hours,at,reason,target_shift
            FROM shift_work_credit WHERE scope=? ORDER BY shift,at,ticket''', (scope,)).fetchall()
    credits = [dict(row) for row in rows]
    balances = {}
    for row in credits:
        if row['target_shift']:
            balances[row['target_shift']] = balances.get(row['target_shift'], 0) + row['hours']
    return {'scope': scope, 'credits': credits, 'carried_balances': balances}


def settle_order(db, data):
    """Crash-safe idempotent settlement/refund keyed by the original order."""
    order_id = order_identifier(data['order_id'], 'order_id')
    scope = identifier(data['scope'], 'scope')
    shift = identifier(data.get('shift', 'current-shift'), 'shift')
    kind = identifier(data.get('kind', 'refund'), 'kind')
    amount = integer(data.get('amount', data.get('refund', 0)), 'amount', 0, 100000000)
    at = integer(data['at'], 'at')
    detail = data.get('detail', {})
    if detail is not None and not isinstance(detail, dict):
        raise ValueError('detail must be an object')
    payload = {'order_id': order_id, 'scope': scope, 'shift': shift, 'kind': kind,
               'amount': amount, 'at': at, 'detail': detail or {}}
    digest = payload_hash(payload)
    known = db.execute('SELECT digest,result FROM shift_order_settlement WHERE order_id=?',
                       (order_id,)).fetchone()
    if known is not None:
        if known['digest'] != digest:
            raise ServiceError(409, 'order_conflict',
                               'Original order was already settled with different content')
        stored = json.loads(known['result'])
        return {**stored, 'replayed': True, 'recorded': False}
    result = {'order_id': order_id, 'scope': scope, 'shift': shift, 'kind': kind,
              'amount': amount, 'at': at, 'recorded': True, 'replayed': False}
    db.execute('''INSERT INTO shift_order_settlement(order_id,scope,shift,kind,amount,digest,result,at)
        VALUES(?,?,?,?,?,?,?,?)''',
               (order_id, scope, shift, kind, amount, digest, encode(result), at))
    return result


def read_settlement(db, data):
    order_id = order_identifier(data['order_id'], 'order_id')
    row = db.execute('SELECT result FROM shift_order_settlement WHERE order_id=?', (order_id,)).fetchone()
    if row is None:
        raise ServiceError(404, 'unknown_order', 'Original order has not been settled')
    return json.loads(row['result'])


def read_account(db, data):
    scope = identifier(data['scope'], 'scope')
    shift = identifier(data['shift'], 'shift')
    row = db.execute('SELECT * FROM shift_account WHERE scope=? AND shift=?', (scope, shift)).fetchone()
    if row is None:
        raise ServiceError(404, 'shift_account_missing', 'No reconciled account for this shift')
    return {'scope': row['scope'], 'shift': row['shift'], 'fingerprint': row['fingerprint'],
            'at': row['at'], 'account': json.loads(row['account']),
            'resolution': json.loads(row['resolution'])}


# Convenience aliases for the same contracts under the vocabulary used in
# operator runbooks and alternative module entry points.
merge_ledgers = reconcile_ledgers
reconcile_two_books = reconcile_ledgers
build_shift_account = reconcile_ledgers
reconcile_shift = reconcile
select_plan = choose_plan
plan_verification = plan_action
choose_verification_plan = plan_action
record_shift_credit = record_late_credit
carry_work_hours = record_late_credit
settle_refund = settle_order
refund_original_order = settle_order
recover_original_order = settle_order
read_shift_account = read_account
read_shift_settlement = read_settlement
read_shift_credits = read_credits
