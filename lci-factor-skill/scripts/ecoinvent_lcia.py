"""Convert the official 3.9.1 Cut-off cumulative LCIA XLSX to import records."""

import argparse
from collections import Counter
import csv
from decimal import Decimal, InvalidOperation
from itertools import islice
import json
from pathlib import Path, PurePosixPath
import posixpath
import re
from tempfile import TemporaryDirectory
from uuid import UUID
import xml.etree.ElementTree as ET
from zipfile import BadZipFile, ZipFile


MODEL = 'cut-off'
VERSION = '3.9.1'
MODEL_LABEL = 'Allocation, cut-off by classification'
HEADINGS = dict(A='Activity UUID_Product UUID', B='Activity Name', C='Geography',
                D='Reference Product Name', E='Reference Product Unit', F='Reference Product Amount')
INDICATORS = {key: f'global warming potential ({key.upper()})' for key in ('gwp100', 'gwp500')}
METHOD, CATEGORY, UNIT = 'IPCC 2021', 'climate change', 'kg CO2-Eq'
FIELDS = ('native_process_id', 'native_product_id', 'version', 'system_model',
          'gwp100', 'gwp500', 'reference_quantity', 'reference_unit', 'numerator_unit',
          'gwp100_name', 'gwp500_name', 'source', 'source_row')
ROW_TAGS = {'row', '{http://schemas.openxmlformats.org/spreadsheetml/2006/main}row'}


def _sheets(archive):
    workbook = ET.fromstring(archive.read('xl/workbook.xml'))
    rels = ET.fromstring(archive.read('xl/_rels/workbook.xml.rels'))
    targets = {rel.attrib['Id']: rel.attrib['Target'] for rel in rels
               if rel.get('TargetMode') != 'External'}
    sheets = {}
    for sheet in workbook.findall('.//{*}sheet'):
        title = sheet.attrib['name']
        key = title.strip().casefold()
        rel_id = next(value for attribute, value in sheet.attrib.items() if attribute.endswith('}id'))
        target = targets[rel_id]
        path = posixpath.normpath(target.lstrip('/') if target.startswith('/') else f'xl/{target}')
        if key in sheets or PurePosixPath(path).parts[:2] != ('xl', 'worksheets'):
            raise ValueError('无法确认工作表路径。')
        sheets[key] = title, path
    if not {'read me', 'lcia'}.issubset(sheets):
        raise ValueError('源工作簿需要 Read me 和 LCIA 工作表。')
    return sheets


def _shared_strings(archive):
    name = 'xl/sharedStrings.xml'
    if name not in archive.namelist():
        return []
    if archive.getinfo(name).file_size > 64 * 1024 * 1024:
        raise ValueError('共享文本表超出读取上限。')
    return [''.join(part.text or '' for part in item.iterfind('.//{*}t'))
            for item in ET.fromstring(archive.read(name)).findall('{*}si')]


def _rows(archive, sheet):
    with archive.open(sheet) as stream:
        for _, row in ET.iterparse(stream, events=('end',)):
            if row.tag in ROW_TAGS:
                yield int(row.attrib['r']), row
                row.clear()


def _values(row, shared, columns=None):
    values = {}
    for cell in row:
        column = cell.get('r', '').rstrip('0123456789')
        if not column or (columns is not None and column not in columns):
            continue
        value = cell.findtext('{*}v') or ''
        kind = cell.get('t')
        if kind == 's' and value:
            value = shared[int(value)]
        elif kind == 'inlineStr':
            value = ''.join(item.text or '' for item in cell.iterfind('.//{*}t'))
        values[column] = value.strip()
    return values


def _verify_release(archive, sheet, shared):
    metadata = {}
    for _, row in _rows(archive, sheet):
        columns = _values(row, shared, {'A', 'B'})
        key = columns.get('A', '').casefold()
        if key in {'publisher', 'database version', 'system model'}:
            if key in metadata:
                raise ValueError('Read me 中存在重复的发布信息。')
            metadata[key] = columns.get('B', '')
    if metadata.get('publisher', '').casefold() != 'ecoinvent association':
        raise ValueError('Read me 未确认 ecoinvent Association 为发布者。')
    if not re.match(r'^3\.9\.1(?:[\s,]|$)', metadata.get('database version', '')):
        raise ValueError('Read me 未确认源数据为 ecoinvent 3.9.1。')
    if metadata.get('system model', '').casefold() != MODEL_LABEL.casefold():
        raise ValueError('Read me 未确认源数据为 Allocation, cut-off by classification。')


def _factor_columns(rows, shared):
    headers = [_values(row, shared) for _, row in islice(rows, 4)]
    if len(headers) != 4 or any(headers[3].get(column) != label for column, label in HEADINGS.items()):
        raise ValueError('LCIA 工作表缺少标准标识或参考产品表头。')
    if [header.get('F') for header in headers[:3]] != ['Method', 'Category', 'Indicator']:
        raise ValueError('LCIA 工作表缺少 Method、Category 或 Indicator 行。')
    result = {}
    for key, indicator in INDICATORS.items():
        expected = [METHOD, CATEGORY, indicator, UNIT]
        columns = [column for column in headers[2]
                   if [header.get(column) for header in headers] == expected]
        if len(columns) != 1:
            raise ValueError(f'无法唯一定位 {METHOD}、{CATEGORY}、{indicator}、{UNIT}。')
        result[key] = columns[0]
    return result


def _decimal(text, row, field):
    try:
        number = Decimal(text)
        if number.is_finite():
            return number
    except InvalidOperation:
        pass
    raise ValueError(f'LCIA 第 {row} 行的 {field} 不是有限数值。')


def _write_scores(archive, sheet, shared, staging, provenance):
    rows = _rows(archive, sheet)
    indicators = _factor_columns(rows, shared)
    columns = {*HEADINGS, *indicators.values()}
    identities = set()
    tally = Counter()
    with (staging / 'official_processes.jsonl').open('w', encoding='utf-8', newline='\n') as processes, (
            staging / 'official_factors.csv').open('w', encoding='utf-8', newline='') as scores:
        writer = csv.DictWriter(scores, fieldnames=FIELDS)
        writer.writeheader()
        for number, row in rows:
            values = _values(row, shared, columns)
            if not any(values.values()):
                continue
            try:
                activity, product = (str(UUID(part)) for part in values.get('A', '').split('_'))
            except (ValueError, AttributeError):
                raise ValueError(f'LCIA 第 {number} 行缺少有效的过程及参考产品 UUID。') from None
            if (activity, product) in identities:
                raise ValueError(f'LCIA 第 {number} 行存在重复的过程及参考产品 UUID。')
            identities.add((activity, product))
            if not all(values.get(key) for key in HEADINGS):
                raise ValueError(f'LCIA 第 {number} 行缺少过程或参考产品信息。')
            _decimal(values['F'], number, HEADINGS['F'])
            identity = dict(native_process_id=activity, native_product_id=product, version=VERSION,
                            system_model=MODEL, reference_unit=values['E'], source=provenance,
                            source_row=number)
            full_name = f"{values['B']} | {values['D']} | Cutoff, S"
            process = dict(identity, name=full_name, activity_name=values['B'],
                           product_name=values['D'], region=values['C'],
                           process_type='系统过程', reference_quantity=values['F'])
            processes.write(json.dumps(process, ensure_ascii=False) + '\n')
            factor = {key: values.get(column, '') for key, column in indicators.items()}
            numbers = [_decimal(value, number, key) for key, value in factor.items() if value]
            tally[('no_values', 'single_value', 'both_values')[len(numbers)]] += 1
            tally['records_with_zero'] += any(value == 0 for value in numbers)
            names = {f'{key}_name': f'{METHOD} | {CATEGORY} | {label}'
                     for key, label in INDICATORS.items()}
            writer.writerow(dict(identity, **factor, **names, reference_quantity=values['F'],
                                 numerator_unit=UNIT))
    if not identities:
        raise ValueError('LCIA 工作表没有过程记录。')
    return dict(process_count=len(identities), **tally)


def convert_workbook(source, destination):
    source, destination = Path(source).resolve(), Path(destination).resolve()
    if destination.exists():
        raise ValueError('输出目录已存在，请指定新的目录。')
    with ZipFile(source) as archive:
        sheets = _sheets(archive)
        shared = _shared_strings(archive)
        _verify_release(archive, sheets['read me'][1], shared)
        name, lcia = sheets['lcia']
        provenance = f'{source.name}#{name}'
        destination.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=destination.parent) as directory:
            staging = Path(directory) / 'normalized'
            staging.mkdir()
            summary = _write_scores(archive, lcia, shared, staging, provenance)
            staging.rename(destination)
    return dict(version=VERSION, system_model=MODEL, source=provenance,
                processes=str(destination / 'official_processes.jsonl'),
                factors=str(destination / 'official_factors.csv'), **summary)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('workbook', type=Path)
    parser.add_argument('--output-dir', required=True, type=Path)
    args = parser.parse_args()
    try:
        result = convert_workbook(args.workbook, args.output_dir)
    except (BadZipFile, OSError, ValueError, KeyError, IndexError, ET.ParseError) as error:
        parser.error(str(error))
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()
