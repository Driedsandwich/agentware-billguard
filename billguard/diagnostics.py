"""Recover data for an owner's hold after bill ingestion finds broken input."""

from bisect import bisect_right
import csv
from datetime import date, datetime
from decimal import Decimal
import io
import json
import re


DELIMITERS = (',', ';', '\t', '|')
DECIMAL = re.compile(r'[+-]?[0-9]{1,18}(?:\.[0-9]{1,6})?')
# The prefix can end inside a string, so an unclosed string is one token too.
JSON_TOKENS = re.compile(r'"(?:[^"\\]|\\.)*(?:"|\\?\Z)|[\[\]{}]', re.S)
TEMPERATURE_UNITS = {
    'c': 'C', '°c': 'C', 'celsius': 'C', 'f': 'F', '°f': 'F', 'fahrenheit': 'F',
    'k': 'K', 'kelvin': 'K',
}


def csv_records(source, delimiter):
    stream = io.StringIO(source, newline='')
    reader = csv.reader(stream, delimiter=delimiter, strict=True)
    line = 1
    while True:
        start = stream.tell()
        consumed = reader.line_num
        try:
            row = next(reader)
        except StopIteration:
            return
        except csv.Error as error:
            # An unclosed quote can swallow the remaining file. Retry from the next physical line.
            stream.seek(start)
            raw = stream.readline()
            yield line, None, raw, str(error)
            line += 1
            reader = csv.reader(stream, delimiter=delimiter, strict=True)
        else:
            raw_end = stream.tell()
            if any(cell.strip() for cell in row):
                stream.seek(start)
                raw = stream.read(raw_end - start)
                yield line, [cell.strip() for cell in row], raw, None
            line += reader.line_num - consumed


def column(header, *names):
    return next((name for name in names if name in header), None)


def decimal_value(value):
    return Decimal(value) if DECIMAL.fullmatch(value) else None


def transaction_errors(values, id_key, date_key, amount_key, line, seen):
    errors = []
    identity = values.get(id_key, '')
    if not identity:
        errors.append(f'{id_key} is empty')
    elif (previous := seen.setdefault(identity, line)) != line:
        errors.append(f'duplicate transaction ID (first seen on line {previous})')
    try:
        date.fromisoformat(values.get(date_key, ''))
    except ValueError:
        # Report the same calendar error on all supported Python versions.
        match = re.fullmatch(r'([0-9]{4})-([0-9]{2})-([0-9]{2})', values.get(date_key, ''))
        if match and not 1 <= int(match[2]) <= 12:
            why = 'month must be in 1..12'
        elif match and 1 <= int(match[1]) <= 9999:
            why = 'day is out of range for the month'
        else:
            why = 'expected an ISO calendar date'
        errors.append(f'invalid {date_key} ({why})')
    value = decimal_value(values.get(amount_key, ''))
    if value is None:
        errors.append(f'{amount_key} is not a decimal amount')
    return errors, value


def sensor_errors(values, columns, latest, expected_unit):
    id_key, time_key, temp_key, unit_key, humidity_key = columns
    errors = []
    sensor = values.get(id_key, '')
    if not sensor:
        errors.append(f'{id_key} is empty')
    timestamp = None
    try:
        timestamp = datetime.fromisoformat(values.get(time_key, ''))
    except ValueError:
        pass
    if timestamp is None or timestamp.utcoffset() is None:
        errors.append(f'{time_key} is not an ISO timestamp with a time zone')
    elif sensor in latest and timestamp < latest[sensor]:
        errors.append(f'{time_key} goes backwards for this sensor')

    unit = TEMPERATURE_UNITS.get(values.get(unit_key, '').casefold())
    if not unit:
        errors.append(f'{unit_key} is not a recognized temperature unit')
    elif expected_unit and unit != expected_unit:
        errors.append(f'mixed temperature unit ({unit}, expected {expected_unit})')
    temperature = decimal_value(values.get(temp_key, ''))
    bounds = {'C': (-100, 100), 'F': (-148, 212), 'K': (Decimal('173.15'), Decimal('373.15'))}
    if temperature is None:
        errors.append(f'{temp_key} is not a finite decimal temperature')
    elif unit and not bounds[unit][0] <= temperature <= bounds[unit][1]:
        errors.append(f'{temp_key} is outside the plausible sensor range')
    humidity = decimal_value(values.get(humidity_key, ''))
    if humidity is None or not 0 <= humidity <= 100:
        errors.append(f'{humidity_key} must be between 0 and 100 percent')
    if not errors:
        latest[sensor] = timestamp
    return errors, unit


def csv_findings(source, label_key, malformed):
    delimiter = ','
    records = csv_records(source, delimiter)
    first = next(records, None)
    if not first:
        return []
    first_line, header, raw, error = first
    if error:
        return [f'Line {first_line}: malformed CSV header ({error}).'] if malformed else []
    if len(header) == 1:
        for alternate in DELIMITERS[1:]:
            candidate = next(csv_records(raw, alternate), None)
            if candidate and candidate[1] and len(candidate[1]) > 1:
                delimiter = alternate
                records = csv_records(source, delimiter)
                _, header, _, _ = next(records)
                break
    header = [label_key(cell) for cell in header]
    id_key = column(header, 'txn id', 'transaction id')
    date_key = column(header, 'date', 'transaction date', 'posted date')
    amounts = [name for name in header if re.fullmatch(r'amount(?: [a-z]{3})?', name)]
    amount_key = amounts[0] if len(amounts) == 1 else None
    transaction = all((id_key, date_key, amount_key))
    sensors = (column(header, 'sensor id', 'sensor'), column(header, 'timestamp utc', 'timestamp', 'time'),
               column(header, 'temp', 'temperature'), column(header, 'unit', 'temperature unit'),
               column(header, 'humidity pct', 'humidity percent', 'humidity'))
    if not (malformed or transaction or all(sensors)):
        return []
    if not all(header) or len(set(header)) != len(header):
        return [f'Line {first_line}: CSV header has missing or repeated column names.']

    records = list(records)

    def described(values):
        return values.get(date_key) and any(
            value for key, value in values.items() if key not in (id_key, date_key, amount_key))

    # A dated "Total" row with other text counts as a transaction only when a plain total row
    # is there to check it. Otherwise it is read as the stated total, so a mismatch is still reported.
    plain_total = transaction and any(
        values.get(id_key, '').casefold() == 'total' and not described(values)
        for values in (dict(zip(header, row)) for _, row, _, error in records if not error))

    errors_by_line = {}
    good_lines, totals = [], []
    subtotal = Decimal('0.00')
    seen, latest = {}, {}
    expected_unit = None
    for line, row, raw, error in records:
        if error:
            why = 'unclosed quoted field' if error == 'unexpected end of data' else f'malformed CSV ({error})'
            errors_by_line[line] = [why]
            continue
        errors = []
        if len(row) != len(header):
            for alternate in DELIMITERS:
                if alternate != delimiter:
                    candidate = next(csv_records(raw, alternate), None)
                    if candidate and candidate[1] and len(candidate[1]) == len(header):
                        errors.append(f'wrong delimiter ({alternate!r})')
                        break
            if not errors:
                errors.append(f'expected {len(header)} columns, found {len(row)}')
        values = dict(zip(header, row))
        if transaction:
            if values.get(id_key, '').casefold() == 'total' and not (plain_total and described(values)):
                total = decimal_value(values.get(amount_key, ''))
                if total is None:
                    errors.append('stated total is not a decimal amount')
                else:
                    totals.append((line, total))
                if errors:
                    errors_by_line[line] = errors
                continue
            if len(row) == len(header):
                more, value = transaction_errors(values, id_key, date_key, amount_key, line, seen)
                errors.extend(more)
                if not errors:
                    subtotal += value
            elif len(row) > len(header) and values[id_key]:
                # An ID in an overlong row still counts as a prior occurrence.
                seen.setdefault(values[id_key], line)
        elif all(sensors) and not errors:
            errors, unit = sensor_errors(values, sensors, latest, expected_unit)
            if not errors:
                expected_unit = unit
        if errors:
            errors_by_line[line] = errors
        else:
            good_lines.append(line)

    currency = f' {amount_key[-3:].upper()}' if transaction and ' ' in amount_key else ''
    for line, total in totals:
        comparison = f'recomputed from {len(good_lines)} clean rows {subtotal}{currency}' if good_lines else 'no clean rows to sum'
        reported = f'document states {total}{currency} (unverified), {comparison}'
        if not good_lines or total != subtotal:
            errors_by_line.setdefault(line, []).append('total cannot be reconciled: ' + reported)
        elif malformed or errors_by_line:
            errors_by_line.setdefault(line, []).append(reported)
    if not errors_by_line:
        return []
    lines = ', '.join(map(str, good_lines)) or 'none'
    return [f'Clean CSV data lines ({len(good_lines)}): {lines}.'] + [
        f'Line {line}: {"; ".join(errors)}.' for line, errors in sorted(errors_by_line.items())
    ]


def json_ends_mid_value(source, error):
    tail = source[error.pos:].strip()
    return (not tail or error.msg == 'Unterminated string starting at'
            or (error.msg == 'Expecting value' and tail in ('t', 'tr', 'tru', 'f', 'fa', 'fal', 'fals', 'n', 'nu', 'nul', '-'))
            or (error.msg == "Expecting ',' delimiter" and tail in ('.', 'e', 'E', 'e+', 'e-', 'E+', 'E-'))
            or (error.msg == 'Invalid \\uXXXX escape' and re.fullmatch(r'\\?u[0-9a-fA-F]{0,3}', tail)))


def json_records(source, end):
    """Read closed objects inside arrays in the syntactically valid prefix."""
    stack = []
    for match in JSON_TOKENS.finditer(source, 0, end):
        token = match[0]
        if token in ('[', '{'):
            stack.append((token, match.start()))
        elif token in (']', '}'):
            opener, start = stack.pop()
            if opener == '{' and stack and stack[-1][0] == '[':
                yield start, stack[-1][1], json.loads(source[start:match.end()])


def json_findings(source, error):
    truncated = json_ends_mid_value(source, error)
    state = 'truncated' if truncated else 'malformed'
    findings = [f'JSON is {state} at line {error.lineno}, column {error.colno}.']
    newlines = [match.start() for match in re.finditer('\n', source)]
    records = sorted(json_records(source, error.pos))
    if records:
        findings.append(f'Recovered {len(records)} complete JSON records for review only.')
    today = date.today()
    seen = {}
    for start, array, record in records:
        line = bisect_right(newlines, start) + 1
        location = f'Line {line}, column {start - (newlines[line - 2] if line > 1 else -1)}'
        errors = []
        identity = record.get('id')
        if type(identity) in (str, int) and identity != '':
            previous = seen.setdefault((array, identity), location)
            if previous != location:
                errors.append(f'duplicate id (first seen at {previous.lower()})')
        if 'year' in record:
            year = record['year']
            if type(year) not in (int, str) or not re.fullmatch(r'[0-9]{4}', str(year)) or int(year) < 1:
                errors.append('year is not a four-digit calendar year')
            elif int(year) > today.year:
                errors.append('year is in the future')
        for key in ('published', 'publication_date', 'date'):
            if key in record:
                try:
                    published = date.fromisoformat(record[key])
                except (TypeError, ValueError):
                    errors.append(f'{key} is not an ISO calendar date')
                else:
                    if published > today:
                        errors.append(f'{key} is in the future')
        status = '; '.join(errors) if errors else 'complete record recovered'
        findings.append(f'{location}: {status}.')
    return findings
