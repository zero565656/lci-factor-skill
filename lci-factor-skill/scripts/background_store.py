"""Build the local background database from ecoinvent 3.9.1 source records."""

import argparse
from collections import defaultdict
from contextlib import closing
import csv
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import unicodedata
from uuid import UUID


VERSION = '3.9.1'
SCHEMA_VERSION = '1'
UNIT = 'kg CO₂ eq'
DOC_URL = re.compile(r'https://v391\.ecoquery\.ecoinvent\.org/Details/(?:LCI|UPR)/'
                     r'[0-9a-f-]{36}/[0-9a-f-]{36}', re.IGNORECASE)
LEGACY_LABEL = re.compile(r'\s*\|\s*cutoff\s*,\s*([US])\s*$', re.IGNORECASE)
TOKEN = re.compile(r'[\u3400-\u4dbf\u4e00-\u9fff]+|[^\W_\u3400-\u4dbf\u4e00-\u9fff]+')
SCHEMA = '''
    CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL);
    CREATE TABLE products(product_id TEXT PRIMARY KEY,name TEXT NOT NULL,name_zh TEXT,aliases TEXT NOT NULL);
    CREATE VIRTUAL TABLE product_search USING fts5(product_id UNINDEXED,terms);
    CREATE TABLE processes(
        process_id TEXT PRIMARY KEY,product_id TEXT NOT NULL REFERENCES products(product_id),
        native_process_id TEXT,native_product_id TEXT,name TEXT NOT NULL,region TEXT,technology TEXT,
        year INTEGER,system_model TEXT NOT NULL,version TEXT NOT NULL,reference_unit TEXT,source_url TEXT,
        description TEXT,process_type TEXT,source TEXT,source_row TEXT,native_source TEXT,metadata_source_url TEXT,
        reference_quantity REAL
    );
    CREATE INDEX process_product_idx ON processes(product_id);
    CREATE UNIQUE INDEX native_process_idx ON processes(native_process_id,native_product_id,version,system_model);
    CREATE TABLE process_sources(
        process_id TEXT NOT NULL REFERENCES processes(process_id),source_url TEXT,process_type TEXT,
        source TEXT,source_row TEXT,native_source TEXT
    );
    CREATE TABLE factors(
        process_id TEXT PRIMARY KEY REFERENCES processes(process_id),gwp100 REAL,gwp500 REAL,
        reference_quantity REAL NOT NULL,reference_unit TEXT NOT NULL,numerator_unit TEXT NOT NULL,
        gwp100_name TEXT NOT NULL,gwp500_name TEXT NOT NULL,source TEXT NOT NULL,source_row TEXT NOT NULL
    );
'''
PROCESS_FIELDS = (
    'process_id', 'product_id', 'native_process_id', 'native_product_id', 'name', 'region', 'technology',
    'year', 'system_model', 'version', 'reference_unit', 'source_url', 'description', 'process_type',
    'source', 'source_row', 'native_source', 'metadata_source_url', 'reference_quantity',
)


def clean(text):
    return str(text).strip() if text is not None else ''


def normalize(text):
    return ' '.join(unicodedata.normalize('NFKC', clean(text)).casefold().split())


def tokenize(text):
    """Word tokens for Latin names; adjacent bigrams for multi-character Chinese names."""
    result = []
    for token in TOKEN.findall(normalize(text)):
        if len(token) > 1 and '\u3400' <= token[0] <= '\u9fff':
            result.extend(token[index:index + 2] for index in range(len(token) - 1))
        else:
            result.append(token)
    return ' '.join(result)


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode('utf-8')).hexdigest()


def _model(value):
    key = re.sub(r'[^a-z]', '', normalize(value))
    aliases = {
        'cutoff': 'Cut-off', 'allocationcutoffbyclassification': 'Cut-off',
        'apos': 'APOS', 'allocationatthepointofsubstitution': 'APOS',
        'consequential': 'Consequential', 'substitutionconsequentiallongterm': 'Consequential',
    }
    try:
        return aliases[key]
    except KeyError as exc:
        raise ValueError(f'Unrecognized ecoinvent system model: {value!r}') from exc


def _identity(record):
    version, system = clean(record.get('version')), _model(record.get('system_model'))
    if version != VERSION:
        raise ValueError(f'Only ecoinvent {VERSION} is supported, received {version!r}')
    process, product = clean(record.get('native_process_id')), clean(record.get('native_product_id'))
    native = (str(UUID(process)), str(UUID(product))) if process or product else (None, None)
    return (*native, version, system)


def _row_stream(path):
    with path.open(encoding='utf-8-sig') as stream:
        for index, line in enumerate(stream, 1):
            if not line.strip():
                continue
            raw = json.loads(line)
            if not isinstance(raw, dict):
                raise ValueError(f'{path.name}:{index}: expected a process object')
            if len(raw) == 1 and isinstance(next(iter(raw.values())), dict):
                label, record = next(iter(raw.items()))
                yield index, label, record
            else:
                yield index, None, raw


def _legacy_metadata(label, raw):
    if not label:
        return None
    kind = LEGACY_LABEL.search(label)
    description = clean(raw.get('description'))
    link = DOC_URL.search(description)
    product = clean(raw.get('product_name'))
    if not kind or not link or not product:
        return None
    name = label.split('|', maxsplit=1)[0].strip()
    translations = clean(raw.get('synonyms')).split('|')
    return dict(name=name, product_name=product, name_zh=translations[-1].strip(),
                region=clean(raw.get('geography')), source_url=link.group(), system_model='Cut-off',
                version=VERSION, description=description, technology=clean(raw.get('technology')),
                process_type=clean(raw.get('process_type')) or kind[1].upper())


def _year(value):
    text = clean(value)
    if re.fullmatch(r'[0-9]{4}', text) and 1900 < int(text) <= 2100:
        return int(text)
    return None


def _number(value, *, nonzero=False):
    if clean(value) == '' and not nonzero:
        return None
    result = float(clean(value))
    if not math.isfinite(result) or (nonzero and result == 0):
        raise ValueError(f'Invalid factor quantity {value!r}')
    return result


def _csv_records(path):
    with path.open(encoding='utf-8-sig', newline='') as stream:
        yield from enumerate(csv.DictReader(stream), 2)


def _enrichment_key(record):
    return (normalize(record.get('name')), normalize(record.get('product_name')),
            normalize(record.get('region')), record.get('system_model'))


def _legacy_enrichments(path):
    candidates, translations = defaultdict(lambda: defaultdict(list)), defaultdict(set)
    if path:
        for _, label, raw in _row_stream(path):
            record = _legacy_metadata(label, raw)
            if not record:
                continue
            if record['name_zh']:
                translations[normalize(record['product_name'])].add(record['name_zh'])
            key = _enrichment_key(record)
            kind = LEGACY_LABEL.search(label)[1].upper()
            matches = candidates[key][kind]
            if len(matches) < 2:
                matches.append(record)
    processes = {}
    for key, ranked in candidates.items():
        # Prefer the cumulative LCI description for a cumulative LCIA record.
        matches = ranked.get('S') or ranked['U']
        if len(matches) == 1:
            processes[key] = matches[0]
    return processes, translations


def _process_map(path):
    mapping = {}
    if path:
        for index, row in _csv_records(path):
            legacy, source = clean(row.get('process_id')), clean(row.get('source'))
            identity = _identity(row)
            if not legacy or not source or not identity[0] or legacy in mapping:
                raise ValueError(f'{path.name}:{index}: missing or duplicate audited crosswalk record')
            mapping[legacy] = row
    return mapping


def _keyword_aliases(path):
    result = defaultdict(set)
    if path:
        aliases = json.loads(path.read_text(encoding='utf-8-sig'))
        if not isinstance(aliases, dict):
            raise ValueError('Aliases must map a synonym to a canonical product name')
        for alias, name in aliases.items():
            if isinstance(name, str) and normalize(name) and normalize(alias) != normalize(name):
                result[normalize(name)].add(alias.strip())
    return result


def _import_processes(db, path, aliases, mapping, enrichment, translations):
    products, names = {}, defaultdict(set)
    excluded = 0
    for index, label, raw in _row_stream(path):
        supplied = _legacy_metadata(label, raw) if label else raw
        if supplied is None:
            excluded += 1
            continue
        native_process, native_product, version, system = _identity(supplied)
        name = clean(supplied.get('name') or supplied.get('process_name'))
        product = clean(supplied.get('product_name'))
        uri = clean(supplied.get('source_url'))
        source = clean(supplied.get('source')) or (path.name if uri else '')
        if not name or not product or not source:
            raise ValueError(f'{path.name}:{index}: process name, product and source are required')
        identity = (native_process, native_product, version, system)
        process_id = 'prc-' + _digest(identity if native_process else [label, raw])[:24]
        audit = mapping.pop(process_id, None)
        if audit:
            audited_identity = _identity(audit)
            if audited_identity[2:] != identity[2:] or (native_process and audited_identity != identity):
                raise ValueError(f'{process_id}: crosswalk conflicts with source identity')
            native_process, native_product = audited_identity[:2]
        product_key = normalize(product)
        product_id = 'pdt-' + _digest(product_key)[:24]
        if product_key not in products:
            products[product_key] = product
            db.execute('INSERT INTO products VALUES (?,?,NULL,?)', (product_id, product, '[]'))
        if supplied.get('name_zh'):
            names[product_key].add(clean(supplied['name_zh']))
        aliases[product_key].update(value for value in (supplied.get('aliases') or []) if isinstance(value, str))
        original = enrichment.get(_enrichment_key(dict(supplied, name=name, system_model=system))) or {}
        record = dict(
            process_id=process_id, product_id=product_id, native_process_id=native_process,
            native_product_id=native_product, name=name, region=clean(supplied.get('region')),
            technology=clean(supplied.get('technology') or original.get('technology')),
            year=_year((audit or {}).get('year') or supplied.get('year')), system_model=system, version=version,
            reference_unit=clean((audit or {}).get('reference_unit') or supplied.get('reference_unit')) or None,
            source_url=uri or None, description=clean(supplied.get('description') or original.get('description')),
            process_type=clean(supplied.get('process_type') or original.get('process_type')),
            source=source, source_row=clean(supplied.get('source_row')) or str(index),
            native_source=clean((audit or {}).get('source') or supplied.get('native_source')) or (source if native_process else None),
            metadata_source_url=original.get('source_url'),
            reference_quantity=_number(supplied['reference_quantity'], nonzero=True)
            if clean(supplied.get('reference_quantity')) else None,
        )
        previous = db.execute('SELECT * FROM processes WHERE process_id=? OR '
                              '(native_process_id=? AND native_product_id=? AND version=? AND system_model=?)',
                              (process_id, native_process, native_product, version, system)).fetchone()
        if previous:
            same = ('product_id', 'name', 'region', 'reference_unit', 'reference_quantity')
            if any(previous[key] != record[key] for key in same):
                raise ValueError(f'{path.name}:{index}: ambiguous native process identity')
            process_id = previous['process_id']
        else:
            db.execute(f"INSERT INTO processes VALUES ({','.join('?' for _ in PROCESS_FIELDS)})",
                       [record[field] for field in PROCESS_FIELDS])
        db.execute('INSERT INTO process_sources VALUES (?,?,?,?,?,?)', (process_id, uri or None,
                   record['process_type'], record['source'], record['source_row'], record['native_source']))
    if mapping:
        raise ValueError('Crosswalk references unregistered process IDs')
    for key, name in products.items():
        product_id = 'pdt-' + _digest(key)[:24]
        chinese = sorted(names[key] | translations[key])
        synonyms = sorted(aliases[key] | set(chinese), key=lambda value: (normalize(value), value))
        db.execute('UPDATE products SET name_zh=?, aliases=? WHERE product_id=?',
                   (chinese[0] if chinese else None, json.dumps(synonyms, ensure_ascii=False), product_id))
        db.execute('INSERT INTO product_search VALUES (?,?)', (product_id, tokenize(' '.join([name, *synonyms]))))
    return excluded


def _factor_name(value, horizon):
    text = clean(value)
    pieces = [normalize(part) for part in text.split('|')]
    if (len(pieces) not in (3, 4) or pieces[0] != 'ipcc 2021' or pieces[1] != 'climate change'
            or pieces[2] != f'global warming potential (gwp{horizon})'
            or (len(pieces) == 4 and re.sub(r'[^a-z0-9]', '', pieces[3]) != 'kgco2eq')):
        raise ValueError(f'Expected total climate change IPCC 2021 GWP{horizon} (3.9.1)')
    return text


def _import_factors(db, path):
    if not path:
        return
    for index, row in _csv_records(path):
        identity = _identity(row)
        process = db.execute('SELECT process_id,reference_unit,reference_quantity FROM processes '
                             'WHERE native_process_id=? AND native_product_id=? AND version=? AND system_model=?',
                             identity).fetchone()
        if not process:
            raise ValueError(f'{path.name}:{index}: no verified native activity and product match')
        ref_unit, source = clean(row.get('reference_unit')), clean(row.get('source'))
        ref_amount = _number(row.get('reference_quantity'), nonzero=True)
        numerator = re.sub(r'[^a-z0-9]', '', normalize(row.get('numerator_unit')))
        if (numerator != 'kgco2eq' or not ref_unit or not source
                or (process['reference_unit'] and process['reference_unit'] != ref_unit)
                or (process['reference_quantity'] is not None and process['reference_quantity'] != ref_amount)):
            raise ValueError(f'{path.name}:{index}: missing or inconsistent LCIA reference quantities, units or source')
        gwp100, gwp500 = _number(row.get('gwp100')), _number(row.get('gwp500'))
        names = (_factor_name(row.get('gwp100_name'), '100'), _factor_name(row.get('gwp500_name'), '500'))
        values = (process['process_id'], gwp100, gwp500, ref_amount, ref_unit, UNIT, *names,
                  source, clean(row.get('source_row')) or str(index))
        try:
            db.execute('INSERT INTO factors VALUES (?,?,?,?,?,?,?,?,?,?)', values)
        except sqlite3.IntegrityError as exc:
            raise ValueError(f'{path.name}:{index}: duplicate or ambiguous LCIA factor identity') from exc
        db.execute('UPDATE processes SET reference_unit=?,reference_quantity=? WHERE process_id=?',
                   (ref_unit, ref_amount, process['process_id']))


def _input_provenance(**paths):
    records = {}
    for role, path in paths.items():
        if path:
            with path.open('rb') as stream:
                records[role] = {'file': path.name, 'sha256': hashlib.file_digest(stream, 'sha256').hexdigest()}
    return records


def build_database(path, *, process_path, aliases_path=None, process_map_path=None, factors_path=None,
                   enrich_legacy_path=None, license_note=None):
    """Publish a new database only after every input record and linkage is validated."""
    inputs = _input_provenance(processes=process_path, aliases=aliases_path, crosswalk=process_map_path,
                               factors=factors_path, enrichment=enrich_legacy_path)
    aliases, mapping = _keyword_aliases(aliases_path), _process_map(process_map_path)
    enrichment, translations = _legacy_enrichments(enrich_legacy_path)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=f'.{path.name}-', suffix='.tmp')
    os.close(descriptor)
    scratch = Path(temporary)
    try:
        with closing(sqlite3.connect(scratch)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute('PRAGMA foreign_keys=ON')
            db.executescript(SCHEMA)
            excluded = _import_processes(db, process_path, aliases, mapping, enrichment, translations)
            _import_factors(db, factors_path)
            counts = {f'{key}_count': db.execute(f'SELECT count(*) FROM {table}').fetchone()[0]
                      for key, table in (('product', 'products'), ('process', 'processes'), ('factor', 'factors'))}
            if not counts['process_count']:
                raise ValueError('No verified ecoinvent 3.9.1 process rows were imported')
            counts['excluded_unverified_process_count'] = excluded
            for field in ('gwp100', 'gwp500'):
                counts[f'{field}_count'] = db.execute(f'SELECT count({field}) FROM factors').fetchone()[0]
            metadata = dict(schema_version=SCHEMA_VERSION, dataset_version=VERSION, dataset_name='ecoinvent',
                            dataset_fingerprint=_digest([SCHEMA_VERSION, VERSION, inputs]),
                            factor_status='lcia_imported' if counts['factor_count'] else 'process_only',
                            source_inputs=json.dumps(inputs, ensure_ascii=False),
                            license_note=license_note or 'Local use subject to the ecoinvent data license.', **counts)
            db.executemany('INSERT INTO metadata VALUES (?,?)', [(key, str(value)) for key, value in metadata.items()])
            if db.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
                raise ValueError('SQLite integrity verification failed')
        scratch.replace(path)
    finally:
        scratch.unlink(missing_ok=True)
    return metadata


def open_database(path):
    db = sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True)
    db.row_factory = sqlite3.Row
    try:
        metadata = dict(db.execute('SELECT key,value FROM metadata'))
        if (metadata.get('schema_version') != SCHEMA_VERSION or metadata.get('dataset_version') != VERSION
                or not re.fullmatch(r'[0-9a-f]{64}', metadata.get('dataset_fingerprint', ''))):
            raise ValueError('Expected a compatible ecoinvent 3.9.1 background database')
        db.execute('SELECT 1 FROM product_search LIMIT 0')
    except (ValueError, sqlite3.Error):
        db.close()
        raise
    return db


def main():
    parser = argparse.ArgumentParser(description='从核验后的 ecoinvent 3.9.1 资料建立本地 SQLite 库。')
    parser.add_argument('--database', type=Path, required=True)
    parser.add_argument('--processes', type=Path, required=True, help='官方标准化过程 JSONL 或旧过程快照')
    parser.add_argument('--aliases', type=Path, help='英文同义词到规范产品名的 JSON')
    parser.add_argument('--process-map', type=Path, help='审核后的旧过程 ID 到原生标识 CSV')
    parser.add_argument('--factors', type=Path, help='核验源自累计 LCIA 的标准化因子 CSV')
    parser.add_argument('--enrich-legacy', type=Path, help='补充中文名称与有明确对应的过程描述')
    parser.add_argument('--license-note')
    args = parser.parse_args()
    try:
        metadata = build_database(args.database, process_path=args.processes, aliases_path=args.aliases,
                                  process_map_path=args.process_map, factors_path=args.factors,
                                  enrich_legacy_path=args.enrich_legacy, license_note=args.license_note)
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.exit(2, f'{exc}\n')
    print(json.dumps({'database': str(args.database.resolve()), **metadata}, ensure_ascii=False))


if __name__ == '__main__':
    main()
