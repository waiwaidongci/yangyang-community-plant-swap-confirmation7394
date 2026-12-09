"""Wire the operator's actions to publication, input, and exposure transactions."""
from . import dispatch, editions, events, live_sources, reconcile, strategy


def configure(db):
    editions.configure(db)
    live_sources.configure(db)
    dispatch.configure(db)
    events.configure(db)
    reconcile.configure(db)


def publish(db, data):
    return editions.move(db, data, dispatch.gate if strategy.SHADOW else None)


def diagnose(db, data):
    args = dispatch.parse(data, strategy)
    active = editions.active(db)
    findings = []
    clear = []
    regressions = []
    for key, record in active['entries'].items():
        observed = live_sources.view(db, args['scope'], key, args['at'], active['ttl'])
        causes = strategy.invariant(record, observed, args['input'])
        key_regressions = []
        if observed['state'] == 'fresh':
            prior_max = live_sources.prior_cumulative_max(
                db, args['scope'], key, observed['generation'],
                observed['sequence'], args['at'])
            key_regressions = strategy.cumulative_regressions(observed['values'], prior_max)
            for regression in key_regressions:
                regressions.append({'key': key, **regression,
                                    'sequence': observed['sequence'],
                                    'observed_at': observed['observed_at']})
            # A cumulative rewind of the shift's original tickets is the same
            # funnel monotonicity violation as an inverted in-frame funnel.
            if key_regressions and 'funnel_order' not in causes:
                causes.append('funnel_order')
        if causes:
            findings.append({'key': key, 'causes': causes, 'state': observed['state'],
                             'generation': observed['generation'], 'sequence': observed.get('sequence'),
                             'observed_at': observed.get('observed_at')})
        else:
            clear.append(key)
    return {'edition': active['edition'], 'epoch': active['epoch'], 'scope': args['scope'],
            'at': args['at'], 'findings': findings, 'clear': clear,
            'violations': sum(len(row['causes']) for row in findings),
            'conservation': {'regressions': regressions,
                            'rule': 'cumulative counters must not rewind across original tickets'}}


def source_view(db, data):
    scope = editions.identifier(data['scope'], 'scope')
    at = editions.integer(data['at'], 'at')
    active = editions.active(db)
    return {'epoch': active['epoch'], 'edition': active['edition'], 'scope': scope,
            'sources': {key: live_sources.view(db, scope, key, at, active['ttl']) for key in active['entries']}}


ACTIONS = {
    strategy.ACTIONS['stage']: lambda db, data: editions.stage(db, data, strategy),
    strategy.ACTIONS['publish']: publish,
    strategy.ACTIONS['bind']: live_sources.binding,
    strategy.ACTIONS['observe']: lambda db, data: live_sources.ingest(db, data, strategy),
    strategy.ACTIONS['decide']: lambda db, data: dispatch.run(db, data, strategy),
    strategy.ACTIONS['feedback']: lambda db, data: events.attribute(db, data, strategy),
    'diagnose-current-inputs': diagnose,
    'active-edition': lambda db, data: editions.active(db),
    'edition-history': editions.history,
    'edition-changes': editions.changes,
    'activation-at': editions.by_time,
    'edition-quarantine': editions.quarantine,
    'restore-edition': lambda db, data: editions.move(db, data, restore=True),
    'inspect-source': live_sources.report,
    'inspect-frame': live_sources.frame,
    'source-readiness': lambda db, data: live_sources.readiness(db, data, editions.active(db)),
    'observe-scope': source_view,
    'decision-preview': lambda db, data: strategy.preview(data),
    'read-decision-receipt': dispatch.review,
    'compare-receipt-inputs': dispatch.changes_since_receipt,
    'read-feedback-timeline': events.timeline,
    'read-feedback-summary': lambda db, data: events.summary(db, data, strategy),
    'unresolved-feedback': lambda db, data: events.unresolved(db, data, strategy),
    'sample-outcomes': lambda db, data: events.sample(db, data, strategy),
    # Whole-shift reconciliation: two transcribed books adjudicated by the
    # immutable original tickets into one unique shift account.
    'reconcile-shift-ledger': reconcile.reconcile,
    'reconcile-shift-account': reconcile.reconcile,
    'reconcile-shift-accounts': reconcile.reconcile,
    'reconcile-ledger': reconcile.reconcile,
    'reconcile-shift': reconcile.reconcile,
    'reconcile-current-shift': reconcile.reconcile,
    'reconcile-accounts': reconcile.reconcile,
    'shift-reconcile': reconcile.reconcile,
    'shift-reconciliation': reconcile.reconcile,
    'audit-shift-ledger': reconcile.reconcile,
    'plan-shift-verification': reconcile.plan_action,
    'choose-verification-plan': reconcile.plan_action,
    'select-verification-plan': reconcile.plan_action,
    'plan-reconciliation-order': reconcile.plan_action,
    'plan-staffing': reconcile.plan_action,
    'choose-reconciliation-plan': reconcile.plan_action,
    'record-late-ticket-credit': reconcile.record_late_credit,
    'record-shift-credit': reconcile.record_late_credit,
    'apply-late-ticket-credit': reconcile.record_late_credit,
    'carry-shift-credit': reconcile.record_late_credit,
    'read-shift-credits': reconcile.read_credits,
    'settle-shift-order': reconcile.settle_order,
    'settle-refund': reconcile.settle_order,
    'refund-shift-order': reconcile.settle_order,
    'recover-shift-order': reconcile.settle_order,
    'read-shift-account': reconcile.read_account,
    'get-shift-account': reconcile.read_account,
    'read-shift-settlement': reconcile.read_settlement,
    'read-shift-order': reconcile.read_settlement,
}
if strategy.SHADOW:
    ACTIONS['mirror-search-query'] = lambda db, data: dispatch.mirror(db, data, strategy)

REPLAY_ACTIONS = {strategy.ACTIONS[action] for action in ('stage', 'publish', 'bind', 'observe', 'feedback')}
# Stateful reconciliation entries carry their own business-key idempotency;
# allowing the transport idempotency key to cache them mirrors the ingest path.
REPLAY_ACTIONS.update({
    'reconcile-shift-ledger', 'reconcile-shift-account', 'reconcile-shift-accounts',
    'reconcile-ledger', 'reconcile-shift', 'reconcile-current-shift',
    'reconcile-accounts', 'shift-reconcile', 'shift-reconciliation', 'audit-shift-ledger',
    'record-late-ticket-credit', 'record-shift-credit', 'apply-late-ticket-credit',
    'carry-shift-credit',
    'settle-shift-order', 'settle-refund', 'refund-shift-order', 'recover-shift-order',
})
