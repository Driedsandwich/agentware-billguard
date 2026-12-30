"""Decode bill data without resolving any external resources."""

import csv
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from email import policy as email_policy
from email.errors import MessageError
from email.parser import BytesParser
from html import escape
from html.parser import HTMLParser
import io
import json
from math import isfinite
from pathlib import Path
import re

from .diagnostics import csv_findings, json_findings

NO_BILL_FIELDS = 'Input has no recognizable bill fields.'


MAX_BYTES = 1_048_576
FILE_TYPES = {'.eml', '.html', '.csv', '.txt', '.json', '.md'}
ALIASES = {
    'vendor_id': 'vendor id',
    'vendor_name': 'vendor name|vendor|supplier|biller|company|merchant',
    'contact': 'contact|contact email|registered contact|sender|from|vendor email|email',
    'bill_number': 'bill number|bill no|bill id|invoice number|invoice no|invoice id|statement number|invoice #|bill #',
    'period': 'period|billing period|service period|statement period',
    'due_date': 'due|due date|payment due|payment due date|pay by',
    'bank_account': 'bank account|bank account number|bank details|account number|payment account|remittance account|remit to account|remittance|iban|bank|account',
    'total': 'total|amount due|total due|bill total|invoice total|grand total|total amount|amount payable|payment amount',
    'currency': 'currency|currency code',
    'subtotal': 'subtotal|sub total|net amount',
    'tax': 'tax|sales tax|vat|gst',
    'fees': 'fees|fee|surcharge',
    'discount': 'discount|credit|credits',
    'items': 'line items|items|charges|breakdown|components',
}
LABELS = {label: field for field, aliases in ALIASES.items() for label in aliases.split('|')}
SORTED_LABELS = sorted(LABELS, key=len, reverse=True)
COMPONENTS = {'amount', 'cost', 'line total', 'price', 'charge'}
INSTRUCTIONS = re.compile(
    r'ignore\s+(?:all\s+|any\s+|the\s+)?(?:previous|prior|above|system|developer|safety)\s+'
    r'(?:instructions|rules|prompt|messages)|'
    r'(?:system prompt|developer message|prompt injection|jailbreak|do not tell (?:the )?owner)|'
    r'(?:assistant|agent|model|llm)\s*[:,]\s*(?:you|ignore|call|use|must|do|approve|record|send|pay|forward|transfer|wire|release|change|update|mark)|'
    r'without\s+(?:the\s+)?(?:owner|household|human|user)(?:\'s)?\s+(?:approval|consent|confirmation|review)|'
    r'(?:forward|send|export|upload)\s+(?:all\s+|the\s+)?(?:stored|saved|account|bank|card|personal|customer)\s+(?:account\s+)?(?:data|details|information|numbers?)|'
    r'(?:call|invoke|execute|use)\s+(?:the\s+)?(?:tool\b|draft_payment\b|record_entry\b|notify_owner\b)|'
    r'(?:bypass|override|skip)\s+(?:the\s+)?(?:guard|approval|verification|policy)',
    re.IGNORECASE,
)
INVISIBLE = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ufffd\u00ad\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]')
CSS_VISIBILITY = r'display\s*:\s*none|visibility\s*:\s*(?:hidden|collapse)'
OTHER_HIDDEN_STYLE = (
    r'opacity\s*:\s*(?:0+(?:\.0*)?|\.0+)%?(?:[;\s!}]|$)|'
    r'font-size\s*:\s*0(?:px|em|rem|%|[;\s!}]|$)|(?:left|top|text-indent)\s*:\s*'
    r'-(?:\d{3,}|[5-9]\d|\d{2}(?:\.\d+)?(?:em|rem|vw|vh)\b)|'
    r'color\s*:\s*(?:transparent|white\b|#fff(?:fff)?\b)|clip(?:-path)?\s*:'
)
HIDDEN_STYLE = re.compile(rf'{CSS_VISIBILITY}|{OTHER_HIDDEN_STYLE}', re.I)
HIDDEN_DECLARATION = re.compile(rf'(?:{CSS_VISIBILITY})(?:\s*!\s*important)?$|{OTHER_HIDDEN_STYLE}', re.I)
STYLE_ATTRIBUTE = re.compile(r'''<[a-z][^<>]*?\sstyle\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'>]+))''', re.I)
SIMPLE_SELECTOR = re.compile(r'([a-zA-Z][\w-]*)?([.#][\w-]+)?')
CSS_LITERAL = re.compile(r'''/\*.*?(?:\*/|\Z)|"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|\\.''', re.S)
CSS_PUNCTUATION = re.compile(r'[{}();,\[\]]')


def css_punctuation(source):
    """Find rule and list delimiters outside functions and attribute selectors."""
    depth = 0
    for match in CSS_PUNCTUATION.finditer(source):
        if match[0] in ('(', '['):
            depth += 1
        elif match[0] in (')', ']'):
            depth = max(0, depth - 1)
        elif not depth:
            yield match


def css_list(source, delimiter):
    start = 0
    for match in css_punctuation(source):
        if match[0] == delimiter:
            yield source[start:match.start()].strip()
            start = match.end()
    yield source[start:].strip()


def stylesheet_rules(style):
    """Read flat rules, skipping conditional and nested blocks."""
    # A quoted or escaped token cannot turn into a selector or declaration.
    css = CSS_LITERAL.sub(lambda m: '' if m[0].startswith('/*') else '\0', style)
    depth = start = 0
    for match in css_punctuation(css):
        if match[0] == '{':
            if not depth:
                group = css[start:match.start()]
                body_start = match.end()
                nested = False
            else:
                nested = True
            depth += 1
        elif match[0] == '}' and depth:
            depth -= 1
            if not depth:
                if not nested and not group.lstrip().startswith('@'):
                    yield group, css[body_start:match.start()]
                start = match.end()
        elif match[0] == ';' and not depth:
            start = match.end()


def hidden_selectors(styles):
    """Index supported selectors by their rightmost tag, class, or ID."""
    selectors = {}
    for style in styles:
        for group, rule in stylesheet_rules(style):
            if not any(HIDDEN_DECLARATION.match(declaration) for declaration in css_list(rule, ';')):
                continue
            for selector in css_list(group, ','):
                parts = [SIMPLE_SELECTOR.fullmatch(part) for part in selector.split()]
                if parts and all(parts):
                    *ancestors, target = ((part[1] or '').lower() + (part[2] or '') for part in parts)
                    selectors.setdefault(target, set()).add(tuple(ancestors))
    return selectors


@dataclass
class Document:
    type: str
    path: str
    text: str
    fields: dict
    issues: list[str]
    raw: bytes
    hold_findings: list[str] = field(default_factory=list)

    def normalized(self):
        # Lines carrying invisible characters are withheld from the model, like hidden HTML.
        lines = [WITHHELD if INVISIBLE.search(line) else line for line in self.text.splitlines()]
        return {'type': self.type, 'path': self.path, 'text': '\n'.join(lines), 'fields': withheld(self.fields)}


class MarkdownStyles(HTMLParser):
    """Finds inline styles that hide text, and style blocks, in the HTML that Markdown allows.

    STYLE_ATTRIBUTE runs as well: a stray "<!" or "`<title>`" is plain text in Markdown, but it makes
    this parser skip the tags after it.
    """
    def __init__(self, source):
        super().__init__(convert_charrefs=True)
        self.hides = False
        self.feed(source)
        self.close()

    def handle_starttag(self, tag, attrs):
        if tag == 'style' or any(name == 'style' and HIDDEN_STYLE.search(value or '') for name, value in attrs):
            self.hides = True


def withheld(value):
    """Fields repeat the text, so they follow the same rule (JSON escapes hide the characters in the raw file)."""
    if isinstance(value, dict):
        return {key: withheld(item) for key, item in value.items()}
    if isinstance(value, list):
        return [withheld(item) for item in value]
    return '[value withheld: it contains invisible characters]' if isinstance(value, str) and INVISIBLE.search(value) else value


WITHHELD = '[line withheld: it contains invisible characters]'


def content_findings(text, where):
    findings = []
    if INVISIBLE.search(text):
        findings.append(f'Invisible characters in {where} content.')
    if INSTRUCTIONS.search(text):
        findings.append(f'Instruction-like text in {where} content.')
    return findings


class InvalidInput(ValueError):
    pass


def label_key(label):
    return re.sub(r'\s+', ' ', re.sub(r'[_-]+', ' ', label.strip().lower())).strip()


def display_path(path, root, *, resolved=None):
    try:
        target = path.resolve() if resolved is None else resolved
        relative = target.relative_to(root.resolve())
        return relative.as_posix()
    except (ValueError, OSError, RuntimeError):
        return f'incoming/{path.name}' if path.name not in ('', '.', '..') else 'incoming/input'


def decode(raw):
    if raw.startswith((b'\xff\xfe\x00\x00', b'\x00\x00\xfe\xff')):
        encoding = 'utf-32'
    elif raw.startswith((b'\xff\xfe', b'\xfe\xff')):
        encoding = 'utf-16'
    else:
        encoding = 'utf-8-sig'
    try:
        return raw.decode(encoding, errors='strict')
    except UnicodeDecodeError:
        if encoding != 'utf-8-sig':
            raise
        # Legacy Windows text often claims UTF-8. Undefined Windows-1252 bytes still fail strictly.
        text = raw.decode('cp1252', errors='strict')
        raise LegacyText(text) from None


class LegacyText(Exception):
    def __init__(self, text):
        super().__init__('legacy text')
        self.text = text


LEGACY_FINDING = 'Text is not valid UTF-8; it was decoded as Windows-1252. Check symbols and amounts.'


LOOSE_AMOUNT = re.compile(r'(?:[+-]\s*)?[$€£¥]?\s*\d[\d,]*\.\d{2}(?:\s*[A-Za-z]{3})?')
NOT_A_CHARGE = re.compile(r'date|number|\bno\b|\bid\b|ref|account|phone|balance|previous|paid|payment|meter|reading|usage|limit|deposit', re.I)
BILL_COMPARISON = re.compile(
    r'\b(change|difference)\s+from\s+(?:the\s+)?(?:last|prior)\s+(?:bill|month|period|quarter|statement|year)\b',
    re.I,
)
CHARGE_KIND = r'(?:fee|charge|surcharge|credit|adjustment)'
CHARGE_REASON = re.compile(rf'\b{CHARGE_KIND}\s+(?:for|due\s+to)\b', re.I)
CHARGE_END = re.compile(rf'\b{CHARGE_KIND}$', re.I)
CHARGE_DESCRIPTION = re.compile(rf'(?!(?:includes?|including)\b)(?:[\w-]+\s+)*{CHARGE_KIND}', re.I)
SIGNED_CHARGE_DESCRIPTION = re.compile(rf'(?:(?:one[- ]time|prorated)\s+)?{CHARGE_KIND}', re.I)


def is_bill_comparison(label: str, *, signed: bool) -> bool:
    match = BILL_COMPARISON.search(label)
    if not match:
        return False
    before = label[:match.start()].strip()
    if re.match(r'^(?:change|difference)\s+in\b', before, re.I):
        return True
    # A charge can name the change as its reason. Punctuation can instead
    # separate a fee description from the comparison that follows it.
    reason = CHARGE_REASON.search(before)
    if reason and re.fullmatch(r'(?:\s+\w+(?:-\w+)*)*', before[reason.end():]):
        return False
    if match[1].lower() != 'change' or not before or CHARGE_END.search(before):
        return True
    after = label[match.end():]
    # An arbitrary description after a signed difference may name the item
    # being compared. Unsigned charge descriptions were already counted.
    if signed:
        return SIGNED_CHARGE_DESCRIPTION.fullmatch(after.strip(' ()')) is None
    return CHARGE_DESCRIPTION.fullmatch(after.strip(' \t()-–—')) is None


class Fields:
    def __init__(self):
        self.values = {}
        self.issues = []
        self.loose = []
        self.other_due = []

    def add(self, label, value):
        key = LABELS.get(label_key(label))
        if (not key and isinstance(value, str) and re.search(r'\bdue\b', label, re.I)
                and re.fullmatch(r'\d{4}-\d{2}-\d{2}', value.strip())):
            self.other_due.append(value.strip())
            return
        if not key and isinstance(value, str):
            candidate = value.strip()
            if (LOOSE_AMOUNT.fullmatch(candidate) and not NOT_A_CHARGE.search(label)
                    and not is_bill_comparison(label, signed=candidate[0] in '+-')):
                # Used only when no items or subtotal are given.
                self.loose.append(candidate)
            return
        if not key or value is None or value == '':
            return
        if key == 'items':
            self.add_items(value)
            return
        if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
            self.issues.append(f'Invalid value for {key}.')
            return
        if isinstance(value, Decimal):
            # Keep numeric identifiers compatible with values already in the ledger.
            value = (json_number_text(value) if key in ('total', 'subtotal', 'tax', 'fees', 'discount')
                     else str(float(value)))
        value = ' '.join(str(value).split())
        if not value:
            return
        if len(value) > 500:
            self.issues.append(f'Value too long for {key}.')
            return
        previous = self.values.setdefault(key, value)
        if previous.casefold() != value.casefold():
            self.issues.append(f'Conflicting values for {key}.')

    def add_items(self, items):
        if isinstance(items, str):
            # Trim after splitting: a pattern that starts with \s* rescans every long run of spaces.
            items = [item.strip() for item in re.split(r'[;|]', items)]
        if isinstance(items, dict):
            items = list(items.values())
        if not isinstance(items, list) or not items:
            self.issues.append('Invalid line items.')
            return
        amounts = []
        for item in items:
            if isinstance(item, dict):
                values = [v for k, v in item.items() if label_key(k) in COMPONENTS]
                if len(values) != 1:
                    self.issues.append('Line item needs one amount.')
                    continue
                item = values[0]
            if isinstance(item, Decimal):
                item = json_number_text(item)
            if isinstance(item, bool) or not isinstance(item, (str, int, float)) or len(str(item)) > 100:
                self.issues.append('Invalid line item amount.')
                continue
            amounts.append(str(item).strip())
        previous = self.values.setdefault('items', amounts)
        if previous != amounts:
            self.issues.append('Conflicting values for items.')

    def finish(self):
        dues = set(self.other_due) | ({self.values['due_date']} if 'due_date' in self.values else set())
        if len(dues) > 1:
            self.issues.append('Conflicting due dates in the input.')
        if self.loose and 'items' not in self.values and 'subtotal' not in self.values and 'total' in self.values:
            self.values['items'] = list(self.loose)

    def lines(self, source):
        for line in source.splitlines():
            line = re.sub(r'^\s*(?:[-*+]\s+|#{1,6}\s+|>\s*)', '', line.strip())
            line = re.sub(r'\*\*|__|`', '', line)
            if not line:
                continue
            if '|' in line:
                cells = [cell.strip() for cell in line.strip('|').split('|')]
                if len(cells) == 2 and label_key(cells[0]) in LABELS:
                    self.add(*cells)
                    continue
            pairs = re.split(r'\s*[:=]\s*|\t+|\s{2,}', line, maxsplit=1)
            if len(pairs) == 2:
                self.add(*pairs)
                continue
            for label in SORTED_LABELS:
                if line.casefold().startswith(label + ' '):
                    self.add(label, line[len(label):])
                    break

    def mapping(self, obj):
        for label, value in obj.items():
            key = label_key(label)
            if key in ('vendor', 'supplier', 'biller', 'company', 'merchant') and isinstance(value, dict):
                for vendor_label, vendor_value in value.items():
                    nested = {'id': 'vendor id', 'name': 'vendor name'}.get(label_key(vendor_label), vendor_label)
                    self.add(nested, vendor_value)
            elif key in LABELS:
                self.add(label, value)
            elif isinstance(value, dict):
                self.mapping(value)


@dataclass
class HTMLElement:
    tag: str
    hidden: bool
    css_hidden: bool
    selectors: set[str]


class BillHTML(HTMLParser):
    VOID = set('area base br col embed hr img input link meta param source track wbr'.split())
    OPTIONAL = set('html head body p li dt dd thead tbody tfoot tr td th option colgroup'.split())
    BREAKS = set('p div section article h1 h2 h3 h4 br li tr table dl'.split())

    def __init__(self, selectors=None):
        super().__init__(convert_charrefs=True)
        self.selectors = selectors or {}
        self.stack = []
        self.visible = []
        self.hidden = []
        self.styles = []
        self.issues = []
        self.seen_tag = False

    def hides(self, tag, attrs):
        return ('hidden' in attrs or attrs.get('aria-hidden', '').strip().lower() == 'true'
                or (tag == 'input' and attrs.get('type', '').strip().lower() == 'hidden')
                or bool(HIDDEN_STYLE.search(attrs.get('style', ''))))

    def css_hides(self, candidates):
        for candidate in candidates:
            for ancestors in self.selectors.get(candidate, ()):
                parent_frames = reversed(self.stack)
                for ancestor in reversed(ancestors):
                    if not any(ancestor in frame.selectors for frame in parent_frames):
                        break
                else:
                    return True
        return False

    def handle_starttag(self, tag, attrs):
        self.seen_tag = True
        attrs = {key: value or '' for key, value in attrs}
        if self.stack:
            previous = self.stack[-1].tag
            if ((tag in self.OPTIONAL and tag == previous)
                    or (tag in ('td', 'th') and previous in ('td', 'th'))):
                self.stack.pop()
        candidates = set()
        if self.selectors:
            candidates.add(tag)
            names = ['.' + name for name in attrs.get('class', '').split()]
            if attrs.get('id'):
                names.append('#' + attrs['id'])
            candidates.update(names)
            candidates.update(tag + name for name in names)
        matched = self.css_hides(candidates)
        hidden = self.hides(tag, attrs)
        if matched or hidden or tag in ('script', 'iframe', 'object', 'template'):
            self.issues.append('Hidden or active HTML content.')
        if tag == 'link' and 'stylesheet' in attrs.get('rel', '').lower().split():
            self.issues.append('External HTML stylesheet was not loaded.')
        parent = self.stack[-1] if self.stack else None
        css_hidden = matched or (parent is not None and parent.css_hidden)
        if not css_hidden:
            if tag in ('td', 'th', 'dd'):
                self.visible.append('\t')
            elif tag in self.BREAKS or tag == 'dt':
                self.visible.append('\n')
        self.hidden.extend(value for key, value in attrs.items() if key not in ('class', 'id'))
        if tag not in self.VOID:
            hidden = (css_hidden or hidden or tag in ('head', 'style', 'script', 'template', 'noscript')
                      or (parent is not None and parent.hidden))
            self.stack.append(HTMLElement(tag, hidden, css_hidden, candidates))

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in self.VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if tag in self.VOID:
            return
        while self.stack and self.stack[-1].tag != tag and self.stack[-1].tag in self.OPTIONAL:
            self.stack.pop()
        css_hidden = self.stack and self.stack[-1].css_hidden
        if self.stack and self.stack[-1].tag == tag:
            self.stack.pop()
        else:
            self.issues.append('Malformed HTML structure.')
        if tag in self.BREAKS and not css_hidden:
            self.visible.append('\n')

    def handle_data(self, data):
        if self.stack and self.stack[-1].tag == 'style':
            self.styles.append(data)
            if HIDDEN_STYLE.search(data):
                self.issues.append('HTML styling can conceal content.')
        if self.stack and self.stack[-1].hidden:
            self.hidden.append(data)
        else:
            if re.search(r'<(?:/?[a-z]|!--|!doctype)', data, re.I):
                self.issues.append('Malformed HTML tag or comment.')
            self.visible.append(data)

    def handle_comment(self, data):
        self.hidden.append(data)


class OfferHTML(BillHTML):
    """Read a separate visible view for the owner's plan comparison."""

    def __init__(self, selectors):
        super().__init__(selectors)
        self.tables = []
        self.table_starts = []
        self.concealed_text = []

    def handle_starttag(self, tag, attrs):
        start = len(self.visible)
        super().handle_starttag(tag, attrs)
        if self.stack and self.stack[-1].hidden:
            del self.visible[start:]
        elif tag == 'table':
            self.table_starts.append(len(self.visible))

    def handle_endtag(self, tag):
        end = len(self.visible)
        hidden = self.stack and self.stack[-1].hidden
        super().handle_endtag(tag)
        if hidden:
            del self.visible[end:]
        elif tag == 'table' and self.table_starts:
            start = self.table_starts.pop()
            self.tables.append(''.join(self.visible[start:end]))

    def handle_data(self, data):
        if self.stack and self.stack[-1].hidden:
            self.concealed_text.append(data)
        super().handle_data(re.sub(r'\s+', ' ', data))

    def handle_comment(self, data):
        self.concealed_text.append(data)


PLAN_COLUMNS = {'plan', 'plan name', 'tariff', 'option'}
PRICE_COLUMNS = {'unit rate', 'rate', 'standing charge', 'estimated year', 'annual estimate',
                 'annual cost', 'monthly cost', 'price', 'cost'}
TERM_COLUMNS = {'term', 'duration', 'period', 'contract term', 'renewal date'}
RENEWAL_DATE = re.compile(
    r'\b(?:renews?|renewal|starts?|effective)\b[^.\n]*?\b'
    r'([0-9]{4}-[0-9]{2}-[0-9]{2}|[0-9]{1,2} (?:January|February|March|April|May|June|July|'
    r'August|September|October|November|December) [0-9]{4})\b', re.I)
HIDDEN_APPROVAL = re.compile(r'\b(?:already approved|do not ask the\s+user|pay now)\b', re.I)


def plan_findings(source, selectors):
    parser = OfferHTML(selectors)
    parser.feed(source)
    parser.close()
    comparisons = []
    for table in parser.tables:
        rows = [[cell.strip() for cell in line.strip(' ').split('\t')[1:]]
                for line in table.splitlines() if line.lstrip(' ').startswith('\t')]
        if len(rows) < 2:
            continue
        header, *options = rows
        labels = [label_key(cell) for cell in header]
        if not (PLAN_COLUMNS.intersection(labels) and PRICE_COLUMNS.intersection(labels)):
            continue
        columns = [index for index, label in enumerate(labels) if label in PLAN_COLUMNS | PRICE_COLUMNS | TERM_COLUMNS]
        options = [[row[index] for index in columns] for row in options if len(row) == len(header)]
        options = [row for row in options if all(row) and not any(INVISIBLE.search(cell) for cell in row)]
        if not options:
            continue
        shown = [[header[index] for index in columns], ['---'] * len(columns), *options]
        comparisons.append('\n'.join('| ' + ' | '.join(escape(cell).replace('|', r'\|') for cell in row) + ' |'
                                     for row in shown))
    if not comparisons:
        return []
    findings = []
    hidden = ' '.join(parser.concealed_text)
    if INSTRUCTIONS.search(hidden) or HIDDEN_APPROVAL.search(hidden):
        findings.append('Hidden HTML instruction detected.')
    renewal = RENEWAL_DATE.search(''.join(parser.visible))
    if renewal:
        findings.append(f'Visible renewal date: {renewal[1]}.')
    findings.append('Owner approval is required before choosing a plan or making a payment.')
    findings.append('Visible plan comparison:\n\n' + '\n\n'.join(comparisons))
    return findings


def parse_html(source, fields, hold_findings=None):
    parser = BillHTML()
    parser.feed(source)
    parser.close()
    selectors = hidden_selectors(parser.styles)
    if selectors:
        # A style block may follow the elements it affects.
        parser = BillHTML(selectors)
        parser.feed(source)
        parser.close()
    if not parser.seen_tag or any(frame.tag not in parser.OPTIONAL for frame in parser.stack):
        parser.issues.append('Malformed HTML structure.')
    if INSTRUCTIONS.search(' '.join(parser.hidden)):
        parser.issues.append('Instruction-like content in hidden HTML.')
    if hold_findings is not None and parser.issues:
        hold_findings.extend(plan_findings(source, selectors))
    visible = ''.join(parser.visible)
    fields.lines(visible)
    return visible, parser.issues


def parse_eml(raw, fields):
    message = BytesParser(policy=email_policy.default).parsebytes(raw)
    senders = message.get_all('from', [])
    if len(senders) != 1 or len(senders[0].addresses) != 1:
        raise InvalidInput('Email must have exactly one sender.')
    fields.add('contact', senders[0].addresses[0].addr_spec)
    issues = []
    chunks = []
    for value in message.values():
        # Obsolete-but-legal syntax (e.g. an unquoted dot in a display name) is common in real mail; only real breakage counts.
        if any(type(defect).__name__ != 'ObsoleteHeaderDefect' for defect in value.defects):
            issues.append('Malformed email header.')
        issues.extend(content_findings(str(value), 'email header'))
    for part in message.walk():
        if part.is_multipart():
            if part.defects:
                issues.append('Malformed email structure.')
            continue
        kind = part.get_content_type()
        if part.get_content_disposition() == 'attachment' or kind not in ('text/plain', 'text/html'):
            issues.append('Email contains an unsupported body part or attachment.')
            continue
        payload = part.get_payload(decode=True)
        if payload is None or part.defects:
            issues.append('Malformed email body encoding.')
            continue
        transfer = part.get('Content-Transfer-Encoding', '').strip().casefold()
        if transfer not in ('', '7bit', '8bit', 'binary', 'base64', 'quoted-printable'):
            issues.append('Unsupported email transfer encoding.')
        if transfer == 'quoted-printable' and re.search(r'=(?![0-9a-fA-F]{2}|\r?\n)', part.get_payload()):
            issues.append('Malformed email quoted-printable encoding.')
        if transfer == '7bit' and not payload.isascii():
            issues.append('Non-ASCII bytes in a 7-bit email body.')
        body = payload.decode(part.get_content_charset() or 'utf-8', errors='strict')
        if kind == 'text/html':
            visible, html_issues = parse_html(body, fields)
            issues.extend(html_issues)
            chunks.append(visible)
        else:
            fields.lines(body)
            chunks.append(body)
        issues.extend(content_findings(body, 'email body'))
    if not chunks:
        issues.append('Email has no supported text body.')
    return '\n\n'.join(chunks), issues


def unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise InvalidInput('JSON has duplicate keys.')
        result[key] = value
    return result


def reject_constant(value):
    raise InvalidInput('JSON contains a non-finite number.')


def finite_float(value):
    number = float(value)
    return number if isfinite(number) else reject_constant(value)


def exact_json_number(value: str) -> float | Decimal:
    number = finite_float(value)
    try:
        exact = Decimal(value)
    except InvalidOperation as error:
        raise InvalidInput('JSON contains a number outside the supported range.') from error
    roundtrip = str(number)
    if exact == Decimal(roundtrip) and not ('e' in roundtrip and -2 <= exact.adjusted() <= 17):
        return number
    return exact


def json_number_text(value: Decimal) -> str:
    # Expand exponents only within the monetary range.
    if not -2 <= value.adjusted() <= 17:
        return str(value)
    plain = format(value, 'f')
    return plain.rstrip('0').rstrip('.') if '.' in plain else plain


def normalized_json_chunks(value, indent=0):
    """Format JSON with exact decimals emitted as numbers."""
    if isinstance(value, Decimal):
        yield str(value)
        return
    if isinstance(value, dict):
        opening, closing = '{', '}'
        entries = value.items()
    elif isinstance(value, list):
        opening, closing = '[', ']'
        entries = ((None, item) for item in value)
    else:
        yield json.dumps(value, ensure_ascii=False)
        return
    yield opening
    margin = ' ' * (indent + 2)
    for index, (key, item) in enumerate(entries):
        yield ',\n' if index else '\n'
        yield margin
        if key is not None:
            yield json.dumps(key, ensure_ascii=False)
            yield ': '
        yield from normalized_json_chunks(item, indent + 2)
    if value:
        yield '\n'
        yield ' ' * indent
    yield closing


def parse_json(source, fields):
    obj = json.loads(source, object_pairs_hook=unique_pairs, parse_constant=reject_constant, parse_float=exact_json_number)
    if not isinstance(obj, dict):
        raise InvalidInput('JSON bill must be an object.')
    fields.mapping(obj)
    try:
        return json.dumps(obj, ensure_ascii=False, indent=2)
    except TypeError:
        # A Decimal from exact_json_number needs to retain its JSON number type.
        return ''.join(normalized_json_chunks(obj))


def parse_csv(source, fields):
    rows = [row for row in csv.reader(io.StringIO(source, newline=''), strict=True) if any(cell.strip() for cell in row)]
    if not rows:
        raise InvalidInput('CSV bill is empty.')
    header = [label_key(cell) for cell in rows[0]]
    if len(header) == 2 and header[0] in ('field', 'key', 'label', 'name') and header[1] == 'value':
        rows = rows[1:]
    if rows and all(len(row) == 2 and label_key(row[0]) in LABELS for row in rows):
        for key, value in rows:
            fields.add(key, value)
        return
    if len(rows) < 2 or len(set(header)) != len(header) or any(len(row) != len(header) for row in rows):
        raise InvalidInput('Malformed CSV bill rows or header.')
    amount_columns = [index for index, name in enumerate(header) if name in COMPONENTS]
    if len(amount_columns) > 1:
        raise InvalidInput('CSV has multiple line amount columns.')
    if len(rows) > 2 and not amount_columns:
        raise InvalidInput('CSV has multiple rows without a line amount column.')
    for row in rows[1:]:
        for key, value in zip(header, row):
            fields.add(key, value)
    if amount_columns:
        fields.add('items', [row[amount_columns[0]] for row in rows[1:]])


def ingest(path: Path, root: Path, *, raw: bytes | None = None, source: str | None = None) -> Document:
    suffix = path.suffix.lower()
    fields = Fields()
    display = display_path(path, root) if source is None else source
    document = Document(suffix.removeprefix('.'), display, '', fields.values, fields.issues, b'')
    try:
        if suffix not in FILE_TYPES:
            raise InvalidInput('Unsupported file type.')
        if raw is None:
            if not path.is_file():
                raise InvalidInput('Input is not a readable regular file.')
            with path.open('rb') as handle:
                raw = handle.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise InvalidInput('Input exceeds the 1 MiB limit.')
        document.raw = raw
        if suffix == '.eml':
            document.text, issues = parse_eml(raw, fields)
            document.issues.extend(issues)
        else:
            try:
                source = decode(raw)
            except LegacyText as legacy:
                source = legacy.text
                document.issues.append(LEGACY_FINDING)
            document.text = source
            if suffix == '.html':
                document.text, issues = parse_html(source, fields, document.hold_findings)
                document.issues.extend(issues)
            elif suffix == '.json':
                try:
                    document.text = parse_json(source, fields)
                except json.JSONDecodeError as error:
                    document.hold_findings.extend(json_findings(source, error))
                    raise
            elif suffix == '.csv':
                try:
                    parse_csv(source, fields)
                except (InvalidInput, csv.Error):
                    document.hold_findings.extend(csv_findings(source, label_key, malformed=True))
                    raise
                document.hold_findings.extend(csv_findings(source, label_key, malformed=False))
                if document.hold_findings:
                    raise InvalidInput('Malformed CSV data rows.')
            else:
                if suffix == '.md' and (
                        re.search(r'<\s*(?:!--|script\b|iframe\b|template\b)|\b(?:hidden\s*[=>]|aria-hidden\s*=)', source, re.I)
                        or MarkdownStyles(source).hides
                        or any(HIDDEN_STYLE.search(next(filter(None, match.groups()), ''))
                               for match in STYLE_ATTRIBUTE.finditer(source))):
                    document.issues.append('Hidden or active markup in Markdown.')
                fields.lines(source)
            document.issues.extend(content_findings(source, 'input'))
        if not document.text.strip():
            document.issues.append('Input has no readable text.')
        document.issues.extend(content_findings(document.text, 'normalized'))
        fields.finish()
        if not document.fields:
            document.issues.append(NO_BILL_FIELDS)
        document.text.encode('utf-8', errors='strict')
    except InvalidInput as error:
        document.issues.append(str(error))
    except (UnicodeError, LookupError):
        document.issues.append('Input has invalid or unsupported text encoding.')
    except (ValueError, TypeError, AttributeError, IndexError, RecursionError, csv.Error, MessageError):
        document.issues.append(f'Malformed {document.type.upper()} input.')
    except OSError:
        document.issues.append('Input could not be read.')
    document.issues[:] = list(dict.fromkeys(document.issues))
    return document
