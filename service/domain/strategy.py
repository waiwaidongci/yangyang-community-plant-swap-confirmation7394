"""Decision inputs, operator previews, and the service-specific policy."""
import unicodedata
from . import events
from .editions import identifier, identifiers, integer, switch


def text(value, label, limit=120):
    if not isinstance(value, str):
        raise ValueError(f'{label} must be text')
    clean = ' '.join(unicodedata.normalize('NFKC', value).strip().casefold().split())
    if not 1 <= len(clean) <= limit:
        raise ValueError(f'{label} must contain 1–{limit} characters')
    return clean


def integer_field(record, key, maximum, minimum=0):
    return integer(record[key], key, minimum, maximum)


def window(data):
    start = integer_field(data, 'from', 86400)
    end = integer_field(data, 'until', 86400)
    if start >= end:
        raise ValueError('until must follow from')
    return start, end


def settings(data):
    return {'holdout_bp': integer(data.get('holdout_bp', 0), 'holdout_bp', 0, 10000),
            'min_sample': integer(data.get('min_sample', 3), 'min_sample', 1, 500),
            'budget': integer(data.get('budget', 180), 'budget', 1, 3600),
            'scope_floor': integer(data.get('scope_floor', 2), 'scope_floor', 1, 30)}


def assignment_key(request):
    ctx = request['input']
    return request['scope'] + ':' + ctx.get('subject', request['receipt'])


def segment(request):
    return request['segment']


def lease(request, assignment, current):
    return None


def choice(key, score, reason, **details):
    return {'key': key, 'score': round(score, 5), 'reason': reason, **details}


def score_order(options):
    return sorted(options, key=lambda row: (-row['score'], row['key']))


def key_and_label(data):
    return {'key': identifier(data['key'], 'key'), 'label': text(data['label'], 'label')}


def preview(data):
    """Compare inputs without recording real exposures or traffic leases."""
    context_values = context(data['context'])
    options = data['entries']
    if not isinstance(options, list) or not 1 <= len(options) <= 40:
        raise ValueError('entries must contain 1–40 candidate objects')
    candidates, observation_states = {}, {}
    for item in options:
        if not isinstance(item, dict):
            raise ValueError('Each entry must be an object')
        normalized = option(item)
        key = normalized['key']
        if key in candidates:
            raise ValueError('Candidate key is duplicated')
        candidates[key] = normalized
        proposed = item.get('frame')
        if proposed is None:
            observation_states[key] = {'state': 'missing', 'values': {}}
            continue
        if not isinstance(proposed, dict) or not isinstance(proposed.get('payload'), dict):
            raise ValueError('A frame needs a schema version and payload')
        schema = integer(proposed['schema'], 'schema', 1, 99)
        try:
            values = observation(schema, proposed['payload'])
        except (KeyError, TypeError, ValueError):
            observation_states[key] = {'state': 'invalid', 'values': {}}
        else:
            observation_states[key] = {'state': 'fresh', 'values': values, 'schema': schema}
    baseline = identifier(data['baseline'], 'baseline')
    if baseline not in candidates:
        raise ValueError('baseline must identify a candidate')
    config = {'settings': settings(data), 'baseline': baseline, 'entries': candidates}
    order = select(config, context_values, observation_states, {}, integer(data.get('bucket', 0), 'bucket', 0, 9999))
    return {'results': order, 'missing': sorted(set(candidates) - {item['key'] for item in order}),
            'states': {key: frame['state'] for key, frame in observation_states.items()}}


LABELS = ('swap_confirmed', 'invite_expired', 'counterpart_declined')
WINDOW = 3600
SHADOW = False
#: Cumulative funnel counters whose totals may never fall across the tickets
#: of one shift (the five-household-then-three report is a rewind of these).
CUMULATIVE_FIELDS = ('sent', 'opened', 'confirmed')
ACTIONS = dict(stage='stage-plant-swap-windows', publish='publish-swap-windows', bind='bind-swap-roster',
               observe='ingest-swap-funnel', decide='rank-plant-swap-windows', feedback='record-plant-swap-outcome')


def option(data):
    start,end = window(data)
    return {**key_and_label(data), 'kinds': identifiers(data['kinds'], 'kinds'), 'offers': identifiers(data['offers'], 'offers'),
            'from': start, 'until': end, 'districts': identifiers(data['districts'], 'districts'),
            'minimum': integer_field(data, 'minimum', 40, 1)}


def observation(schema, data):
    fields = ('sent','opened','confirmed','remaining')
    if schema not in (1,2):
        raise ValueError('Unsupported swap funnel version')
    result = {key: integer_field(data,key,10000) for key in fields}
    result['pending'] = integer_field(data,'pending',10000) if schema == 2 else 0
    return result


def context(data):
    start,end = window(data)
    return {'segment': identifier(data['district'], 'district'), 'wanted': identifier(data['wanted'], 'wanted'),
            'offered': identifier(data['offered'], 'offered'), 'amount': integer_field(data,'amount',40,1),
            'from': start, 'until': end}


def invariant(item, frame, request):
    if frame['state'] != 'fresh':
        return ['funnel_unavailable']
    counts = frame['values']
    codes = []
    if not counts['sent'] >= counts['opened'] >= counts['confirmed']:
        codes.append('funnel_order')
    if counts['sent'] < counts['confirmed'] + counts['pending']:
        codes.append('pending_overlap')
    if counts['remaining'] < counts['pending']:
        codes.append('roster_oversubscribed')
    return codes


def cumulative_regressions(values, prior_max, fields=CUMULATIVE_FIELDS):
    """Compare the newest ticket against the largest earlier cumulative totals.

    A cumulative counter reported below the best original ticket of the same
    shift is a rewind (e.g. five confirmed exchanges followed by a report of
    three). Returns structured regression rows; the caller maps them onto the
    shared ``funnel_order`` cause code.
    """
    regressions = []
    for field in fields:
        current = values.get(field)
        previous = prior_max.get(field)
        if type(current) is int and type(previous) is int and current < previous:
            regressions.append({'code': 'cumulative_regression', 'field': field,
                                'current': current, 'previous_max': previous})
    return regressions


def qualified(row, request, frame, extra_codes=None):
    if request['segment'] not in row['districts'] or request['wanted'] not in row['offers'] or request['offered'] not in row['kinds']:
        return False
    if not row['from'] <= request['from'] < request['until'] <= row['until']:
        return False
    codes = invariant(row, frame, request)
    for code in extra_codes or ():
        if code not in codes:
            codes.append(code)
    if codes:
        return False
    counts = frame['values']
    return counts['remaining'] - counts['pending'] >= max(request['amount'], row['minimum'])


def select(active, ask, sources, history, bucket, conservation=None):
    ranked = []
    for key, row in active['entries'].items():
        extra = (conservation or {}).get(key, [])
        if not qualified(row, ask, sources[key], extra):
            continue
        model, n = events.segment_rate(history.get(key, {}), ask['segment'], LABELS)
        values = sources[key]['values']
        conversion = (values['confirmed'] + 2) / (values['sent'] + 5)
        open_share = (values['opened'] + 1) / (values['sent'] + 2)
        rank = 55 * model + 30 * conversion + 15 * open_share
        ranked.append(choice(key, rank, 'window_confirmed', conversion=round(conversion,5), attributed=n,
                             remaining=values['remaining']-values['pending']))
    return score_order(ranked)
