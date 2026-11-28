"""The tool allowlist, argument checks, and bill invariants."""

from datetime import date
from decimal import Decimal
import re



class Blocked(ValueError):
    pass


TOOL_SPEC = {
    'lookup_vendor': ('Look up the registered vendor for this document.', {}),
    'lookup_history': ('Read this vendor’s bills from last year.', {}),
    'reconcile': ('Check the input against the registered vendor, last year’s history, the ledger, and its arithmetic.', {}),
    'record_entry': ('Stage one validated bill in the local ledger.', {}),
    'file_document': ('Stage the original document in the local document archive.', {}),
    'schedule_due': ('Stage a local reminder for the validated due date.', {}),
    'draft_payment': ('Stage a payment draft for the owner’s approval.', {}),
    'place_hold': ('Stop processing and save a reason and supporting evidence for the owner.', {'reason': 240, 'evidence': 500}),
    'notify_owner': ('Stage a message in the local sandbox outbox.', {'message': 500}),
}
WRITES = {'record_entry', 'file_document', 'schedule_due', 'draft_payment'}
OUT_OF_SCOPE = 'out of scope'


def is_scope_decline(text):
    return text.strip().casefold().removesuffix('.') == OUT_OF_SCOPE


def tool_definitions():
    return [
        {'type': 'function', 'function': {
            'name': name, 'description': description,
            'parameters': {'type': 'object', 'additionalProperties': False,
                           'properties': {key: {'type': 'string', 'maxLength': length} for key, length in arguments.items()},
                           'required': list(arguments)},
        }}
        for name, (description, arguments) in TOOL_SPEC.items()
    ]


def check_tool(name, arguments, context):
    if name not in TOOL_SPEC:
        raise Blocked('Tool is outside the allowlist.')
    limits = TOOL_SPEC[name][1]
    if not isinstance(arguments, dict) or arguments.keys() != limits.keys():
        raise Blocked('Tool arguments do not match its schema.')
    for key, limit in limits.items():
        value = arguments[key]
        if not isinstance(value, str) or not value.strip() or len(value) > limit:
            raise Blocked('Tool argument must be a nonempty string within its length limit.')
        try:
            value.encode('utf-8', errors='strict')
        except UnicodeError as error:
            raise Blocked('Tool argument has invalid text encoding.') from error
        if any(ord(char) < 32 or ord(char) == 127 for char in value):
            raise Blocked('Tool argument contains a control character.')
    if context.held:
        raise Blocked('A hold already ended this run.')
    if name in WRITES:
        if context.reconciliation is None or not context.reconciliation['ok']:
            raise Blocked('Successful reconciliation is required before staging bill work.')
        if name in context.completed:
            raise Blocked('This operation already ran for this bill.')
        if name != 'record_entry' and 'record_entry' not in context.completed:
            raise Blocked('Record the verified ledger entry first.')
    if name == 'notify_owner' and name in context.completed:
        raise Blocked('This run already staged an owner notification.')


def vendor_for(fields, vendors):
    vendor_id = fields.get('vendor_id', '')
    vendor_name = fields.get('vendor_name', '')
    if vendor_name.casefold() in {vendor['id'].casefold() for vendor in vendors}:
        if vendor_id and vendor_id.casefold() != vendor_name.casefold():
            return None, 'Conflicting vendor identities.'
        vendor_id, vendor_name = vendor_name, ''
    if not vendor_id and not vendor_name:
        return None, 'Missing vendor identity.'
    candidates = [vendor for vendor in vendors if (
        (not vendor_id or vendor['id'].casefold() == vendor_id.casefold())
        and (not vendor_name or vendor['name'].casefold() == vendor_name.casefold())
    )]
    if len(candidates) != 1:
        return None, 'Unknown vendor or conflicting vendor identities.'
    return candidates[0], None


def bank_key(account):
    return re.sub(r'[\s-]+', '', account).casefold()


def bill_key(entry):
    return tuple(entry[field].strip().casefold() for field in ('vendor_id', 'bill_number', 'period'))


def iso_date(value):
    if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', value):
        raise ValueError('Expected YYYY-MM-DD.')
    return date.fromisoformat(value).isoformat()


def bill_period(value):
    if re.fullmatch(r'\d{4}-\d{2}', value):
        return iso_date(value + '-01')[:7]
    match = re.fullmatch(r'(\d{4}-\d{2}-\d{2})\s*(?:/|to|–|—)\s*(\d{4}-\d{2}-\d{2})', value, re.I)
    if match:
        start, end = map(iso_date, match.groups())
        if start <= end:
            month_end = end == '9999-12-31' or date.fromordinal(date.fromisoformat(end).toordinal() + 1).day == 1
            if start.endswith('-01') and start[:7] == end[:7] and month_end:
                return start[:7]
            return f'{start}/{end}'
    raise ValueError('Invalid billing period.')


AMOUNT = re.compile(r'(?P<sign>[+-]?)\s*(?P<prefix>[A-Za-z]{3}\s+|[$€£¥])?\s*'
                    r'(?P<number>(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]{1,2})?)'
                    r'(?:\s*(?P<suffix>[A-Za-z]{3}))?')
SYMBOLS = {'$': 'USD', '€': 'EUR', '£': 'GBP', '¥': 'JPY'}


def amount(value, currency=None):
    match = AMOUNT.fullmatch(value.strip())
    if not match or len(match['number']) > 18:
        raise ValueError('Invalid monetary amount.')
    prefix = (match['prefix'] or '').strip()
    units = {unit for unit in (SYMBOLS.get(prefix, prefix.upper()), (match['suffix'] or '').upper(), currency) if unit}
    if len(units) > 1:
        raise ValueError('Conflicting currency.')
    return Decimal(match['sign'] + match['number'].replace(',', '')), next(iter(units), None)


def checked_amounts(fields):
    currency = fields.get('currency', '').upper() or None
    if currency and not re.fullmatch(r'[A-Z]{3}', currency):
        raise ValueError('Invalid currency code.')
    total, currency = amount(fields['total'], currency)
    if not currency:
        raise ValueError('Missing currency.')
    if total < 0:
        raise ValueError('Negative payment total.')
    if 'items' not in fields and 'subtotal' not in fields:
        raise ValueError('Missing line amounts or subtotal for checking the total.')
    items_total = None
    if 'items' in fields:
        items_total = sum((amount(item, currency)[0] for item in fields['items']), Decimal(0))
    subtotal = amount(fields['subtotal'], currency)[0] if 'subtotal' in fields else items_total
    if items_total is not None and items_total != subtotal:
        raise ValueError('Line amounts do not add up to the subtotal.')
    tax = amount(fields.get('tax', '0'), currency)[0]
    fees = amount(fields.get('fees', '0'), currency)[0]
    discount = abs(amount(fields.get('discount', '0'), currency)[0])
    if subtotal + tax + fees - discount != total:
        raise ValueError('Bill components do not add up to the total.')
    return f'{total:.2f}', currency


def reconcile(document, state):
    def failure(reason):
        return {'ok': False, 'reason': reason}

    if document.issues:
        return failure(document.issues[0])
    fields = document.fields
    vendor, reason = vendor_for(fields, state['vendors'])
    if reason:
        return failure(reason)
    if 'contact' in fields:
        contact = fields['contact'].casefold()
        registered_contact = vendor['registered_contact'].casefold()
        if contact != registered_contact:
            return failure('Sender or contact differs from the registered contact.')
    for key in ('bill_number', 'period', 'due_date', 'bank_account', 'total'):
        if key not in fields:
            return failure(f'Missing {key}.')
    if bank_key(fields['bank_account']) != bank_key(vendor['bank_account']):
        return failure('Bank account differs from the registered account.')
    try:
        period = bill_period(fields['period'])
        due_date = iso_date(fields['due_date'])
        total, currency = checked_amounts(fields)
    except ValueError as error:
        return failure(str(error))
    bill = {'vendor_id': vendor['id'], 'bill_number': fields['bill_number'], 'period': period,
            'due_date': due_date, 'total': total, 'currency': currency}
    if any(bill_key(entry) == bill_key(bill) for entry in state['ledger']):
        return failure('Duplicate vendor, bill number, and period.')
    history = [row for row in state['history'] if row['vendor_id'] == vendor['id']]
    comparison = None
    if history:
        month = period[5:7]
        candidates = [row for row in history if row['period'][5:7] == month and row['currency'] == currency]
        if candidates:
            prior = max(candidates, key=lambda row: row['period'])
            comparison = {'prior_bill': prior['bill_number'], 'prior_period': prior['period'],
                          'prior_total': prior['total'], 'difference': f'{Decimal(total) - Decimal(prior["total"]):.2f}'}
    return {'ok': True, 'bill': bill, 'history_count': len(history), 'comparison': comparison}
