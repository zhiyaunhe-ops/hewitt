"""Independently reopen an exported OOXML workbook and compare a declared range."""
import math
import posixpath
import re
import xml.etree.ElementTree as ET
import zlib
from pathlib import Path
from zipfile import BadZipFile, ZipFile


def coordinate(address):
    match = re.fullmatch(r'\$?([A-Za-z]{1,3})\$?([1-9][0-9]{0,6})', address)
    if not match:
        raise ValueError('Expected an A1 cell address')
    column = 0
    for letter in match[1].upper():
        column = 26 * column + ord(letter) - 64
    row = int(match[2])
    if column > 16384 or row > 1048576:
        raise ValueError('Cell address exceeds the Excel worksheet bounds')
    return row, column


def bounds(address):
    start, separator, end = address.partition(':')
    top, left = coordinate(start)
    bottom, right = coordinate(end) if separator else (top, left)
    if top > bottom or left > right:
        raise ValueError('Expected a top-left to bottom-right Excel range')
    return top, left, bottom, right


def normalize_range(spec):
    sheet, address, expected = spec.get('sheet'), spec.get('range'), spec.get('expected')
    if not isinstance(sheet, str) or not sheet or not isinstance(address, str):
        raise ValueError('xlsx_range requires a named sheet and an A1 range')
    top, left, bottom, right = bounds(address)
    if (not isinstance(expected, list) or len(expected) != bottom - top + 1 or
            any(not isinstance(row, list) or len(row) != right - left + 1 for row in expected)):
        raise ValueError('xlsx_range expected must be a row-major matrix matching the range')
    if any(value is not None and type(value) not in (bool, int, float, str)
           or type(value) is float and not math.isfinite(value) for row in expected for value in row):
        raise ValueError('xlsx_range expected cells must be finite JSON scalars')
    return {'sheet': sheet, 'range': address.upper(), 'expected': expected}


def rich_text(element):
    pieces = []
    for child in element:
        if child.tag.endswith('}t'):
            pieces.append(child.text or '')
        elif child.tag.endswith('}r'):
            pieces.extend(node.text or '' for node in child.findall('{*}t'))
    return ''.join(pieces)


def cell_value(cell, strings):
    formula = cell.find('{*}f')
    if formula is not None:
        if formula.text is None:
            raise NotImplementedError('A derived formula without stored formula text requires inspection')
        return '=' + formula.text
    kind = cell.get('t', 'n')
    if kind == 'inlineStr':
        inline = cell.find('{*}is')
        return rich_text(inline) if inline is not None else None
    value = cell.findtext('{*}v')
    if value is None or value == '' and kind in ('s', 'b', 'n'):
        return None
    if kind == 's':
        index = int(value)
        if index < 0:
            raise ValueError('Invalid shared string index')
        return strings[index]
    if kind == 'b':
        return {'1': True, '0': False}[value]
    if kind == 'n':
        number = float(value)
        if not math.isfinite(number):
            raise ValueError('Nonfinite numeric cell')
        return int(value) if re.fullmatch(r'[+-]?\d+', value) else number
    if kind in ('str', 'd', 'e'):
        return value
    raise NotImplementedError(f'Unsupported stored cell type {kind}')


def part_path(parent, target):
    return posixpath.normpath(posixpath.join(posixpath.dirname(parent), target)).lstrip('/')


def read_range(book, spec):
    corrupt = book.testzip()
    if corrupt:
        raise BadZipFile(f'Invalid CRC in {corrupt}')
    types = ET.fromstring(book.read('[Content_Types].xml'))
    content_types = {part.get('PartName', '').lstrip('/'): part.get('ContentType', '')
                     for part in types.findall('{*}Override')}
    defaults = {part.get('Extension', '').lower(): part.get('ContentType', '') for part in types.findall('{*}Default')}

    def mime(path):
        return content_types.get(path, defaults.get(path.rpartition('.')[2].lower(), ''))

    root_rels = ET.fromstring(book.read('_rels/.rels'))
    office = next((rel for rel in root_rels if rel.get('Type', '').endswith('/officeDocument')), None)
    if office is None:
        raise ValueError('Missing workbook relationship')
    workbook_path = part_path('', office.attrib['Target'])
    workbook_type = mime(workbook_path)
    if 'spreadsheetml' not in workbook_type and 'ms-excel' not in workbook_type:
        raise ValueError('Missing Excel workbook content type')
    workbook = ET.fromstring(book.read(workbook_path))
    sheets = workbook.find('{*}sheets')
    if sheets is None or not len(sheets):
        raise ValueError('Missing workbook sheets')
    sheet = next((sheet for sheet in sheets if sheet.get('name') == spec['sheet']), None)
    if sheet is None:
        raise LookupError(f"Expected sheet {spec['sheet']!r} is missing")
    sheet_id = next((value for key, value in sheet.attrib.items() if key.endswith('}id')), None)
    rel_path = posixpath.join(posixpath.dirname(workbook_path), '_rels', posixpath.basename(workbook_path) + '.rels')
    relations = ET.fromstring(book.read(rel_path))
    worksheet = next((rel for rel in relations if rel.get('Id') == sheet_id), None)
    if worksheet is None:
        raise ValueError('Missing worksheet relationship')
    if not worksheet.get('Type', '').endswith('/worksheet'):
        raise LookupError('Expected sheet is not a worksheet')
    shared = next((rel for rel in relations if rel.get('Type', '').endswith('/sharedStrings')), None)
    strings = []
    if shared is not None:
        table = ET.fromstring(book.read(part_path(workbook_path, shared.attrib['Target'])))
        strings = [rich_text(node) for node in table.findall('{*}si')]
    sheet_path = part_path(workbook_path, worksheet.attrib['Target'])
    if not mime(sheet_path).endswith('.worksheet+xml'):
        raise ValueError('Missing worksheet content type')
    xml = ET.fromstring(book.read(sheet_path))
    data = xml.find('{*}sheetData')
    if data is None:
        raise ValueError('Missing worksheet cell data')
    top, left, bottom, right = bounds(spec['range'])
    values = [[None] * (right - left + 1) for _ in range(bottom - top + 1)]
    row_number = 0
    for row in data.findall('{*}row'):
        row_number = int(row.get('r', row_number + 1))
        if not top <= row_number <= bottom:
            continue
        column = 0
        for cell in row.findall('{*}c'):
            if cell.get('r'):
                cell_row, column = coordinate(cell.get('r'))
                if cell_row != row_number:
                    raise ValueError('Cell address conflicts with its worksheet row')
            else:
                column += 1
            if left <= column <= right:
                values[row_number - top][column - left] = cell_value(cell, strings)
    return values


def check_range(spec):
    check = {key: spec[key] for key in ('type', 'sheet', 'range', 'expected')}
    check.update(source=spec['path'], passed=False)
    try:
        with ZipFile(Path(spec['path'])) as book:
            observed = read_range(book, spec)
        check['observed'] = observed
        check['passed'] = all(a == b and isinstance(a, bool) == isinstance(b, bool)
                              for row_a, row_b in zip(observed, spec['expected']) for a, b in zip(row_a, row_b))
        status = 'valid' if check['passed'] else 'mismatch'
    except FileNotFoundError as exc:
        status, check['error'] = 'missing', str(exc)
    except (KeyError, IndexError, BadZipFile, ET.ParseError, ValueError, TypeError, EOFError, zlib.error) as exc:
        status, check['error'] = 'damaged', str(exc)
    except LookupError as exc:
        status, check['error'] = 'mismatch', str(exc)
    except (OSError, RuntimeError) as exc:
        status, check['error'] = 'unknown', str(exc)
    check['artifact_status'] = status
    check['next_action'] = {'valid': 'keep', 'unknown': 'inspect'}.get(status, 'retry_export')
    return check


def retry_hold(checks):
    """An item retry replays all outputs. Aggregate individual range checks per file."""
    by_file = {}
    for check in checks:
        if check.get('type') == 'xlsx_range':
            by_file.setdefault(check['source'], set()).add(check['next_action'])
    for path, actions in by_file.items():
        if 'inspect' in actions:
            return f'Workbook readback is inconclusive: {path}. Inspect the saved file before retrying.'
        if actions == {'keep'}:
            return f'Workbook already verifies: {path}. Keep this export and resolve verified work or retry only affected files.'
    return None
