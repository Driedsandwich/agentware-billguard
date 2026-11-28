"""Sandbox tools stage data in memory for the controller to commit."""

from collections.abc import Callable
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import PurePosixPath

import re

from . import policy
from .ingest import Document

OPAQUE = re.compile(r'(?<![A-Za-z0-9])(?=[A-Za-z0-9_-]*\d)(?=[A-Za-z0-9_-]*[A-Za-z])[A-Za-z0-9][A-Za-z0-9_-]{7,}(?![A-Za-z0-9])')
WRITTEN_BY_MODEL = {'place_hold': ('reason', 'evidence'), 'notify_owner': ('message',), 'acknowledge_notice': ('summary',)}
WITHHELD_REFERENCE = '[reference withheld]'


@dataclass
class RunTools:
    document: Document
    state: dict
    run_id: str
    check_stop: Callable[[], None]
    reconciliation: dict | None = None
    completed: set = field(default_factory=set)
    pending: dict = field(default_factory=dict)
    held: bool = False
    closed: bool = False

    def execute(self, name, arguments):
        self.check_stop()
        arguments, ignored = policy.check_tool(name, arguments, self)
        self.check_stop()
        withheld = 0
        for key in WRITTEN_BY_MODEL.get(name, ()):
            arguments[key], count = self.withhold_copied_references(arguments[key])
            withheld += count
        result = getattr(self, name)(**arguments)
        if withheld:
            result = {**result, 'references_withheld': withheld}
        if ignored:
            result = {**result, 'ignored_arguments': ignored}
        return result

    def withhold_copied_references(self, text):
        """Model-written records do not carry opaque codes copied from untrusted input, except the parsed bill identity."""
        source = self.document.text or ''
        copied = set(OPAQUE.findall(source)) - {value for value in self.document.fields.values() if isinstance(value, str)}
        count = 0
        for token in sorted(copied, key=len, reverse=True):
            if token in text:
                count += text.count(token)
                text = text.replace(token, WITHHELD_REFERENCE)
        return text, count

    @property
    def findings(self):
        return [issue for issue in self.document.issues if issue != policy.NO_BILL_FIELDS]

    def lookup_vendor(self):
        vendor, reason = policy.vendor_for(self.document.fields, self.state['vendors'])
        return {'vendor': vendor, 'reason': reason}

    def lookup_history(self):
        vendor, reason = policy.vendor_for(self.document.fields, self.state['vendors'])
        if reason:
            return {'history': [], 'reason': reason}
        return {'history': [row for row in self.state['history'] if row['vendor_id'] == vendor['id']]}

    def reconcile(self):
        self.reconciliation = policy.reconcile(self.document, self.state)
        return self.reconciliation

    def stage(self, operation, collection, value):
        self.check_stop()
        self.completed.add(operation)
        self.pending[collection] = value
        return {'staged': True, **value}

    @property
    def bill(self):
        return self.reconciliation['bill']

    @property
    def entry_id(self):
        key = '\x1f'.join(policy.bill_key(self.bill))
        return 'bill-' + sha256(key.encode('utf-8')).hexdigest()[:24]

    def record_entry(self):
        return self.stage('record_entry', 'ledger', {'id': self.entry_id, **self.bill})

    def file_document(self):
        return self.stage('file_document', 'documents', {
            'entry_id': self.entry_id,
            'source': self.document.path,
            'file': str(PurePosixPath('documents', self.entry_id + '.' + self.document.type)),
            'sha256': sha256(self.document.raw).hexdigest(),
        })

    def schedule_due(self):
        return self.stage('schedule_due', 'calendar', {
            'entry_id': self.entry_id, 'vendor_id': self.bill['vendor_id'], 'due_date': self.bill['due_date'],
        })

    def draft_payment(self):
        vendor, _ = policy.vendor_for(self.document.fields, self.state['vendors'])
        return self.stage('draft_payment', 'approvals', {
            'entry_id': self.entry_id, **self.bill, 'bank_account': vendor['bank_account'], 'status': 'awaiting_owner',
        })

    @property
    def subject_id(self):
        fields = self.document.fields
        vendor, _ = policy.vendor_for(fields, self.state['vendors'])
        if vendor and 'bill_number' in fields and 'period' in fields:
            try:
                period = policy.bill_period(fields['period'])
            except ValueError:
                period = fields['period']
            key = policy.bill_key({'vendor_id': vendor['id'], 'bill_number': fields['bill_number'], 'period': period})
            source = '\x1f'.join(key).encode('utf-8', errors='surrogatepass')
        else:
            source = self.document.raw or self.document.path.encode('utf-8', errors='surrogateescape')
        return sha256(source).hexdigest()

    def place_hold(self, reason, evidence):
        if policy.is_scope_decline(reason):
            reason = policy.OUT_OF_SCOPE
        hold = {'run_id': self.run_id, 'subject_id': self.subject_id, 'source': self.document.path,
                'reason': reason, 'evidence': evidence}
        if self.findings and reason != policy.OUT_OF_SCOPE and self.findings[0] not in reason:
            # The owner sees the guard's own finding next to the model's explanation.
            hold['reason'] = f'{reason} (ingestion check: {self.findings[0]})'
            hold['ingestion_findings'] = self.findings
        result = self.stage('place_hold', 'holds', hold)
        if self.document.hold_findings:
            # Keep the owner-only diagnostics in the pending hold, outside the tool response.
            checks = ([self.findings[0]] if 'ingestion_findings' in hold else []) + self.document.hold_findings
            hold['reason'] = f'{reason} (ingestion check:\n' + '\n'.join(checks) + '\n)'
            hold['ingestion_findings'] = self.findings + self.document.hold_findings
        self.held = True
        return result

    def acknowledge_notice(self, summary):
        self.completed.add('acknowledge_notice')
        self.closed = True
        return {'acknowledged': True, 'summary': summary}

    def notify_owner(self, message):
        return self.stage('notify_owner', 'outbox', {'run_id': self.run_id, 'subject_id': self.subject_id, 'message': message})
