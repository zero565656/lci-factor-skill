"""Build and search an optional Jina product-name index."""

import argparse
from base64 import b64decode
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import closing
from dataclasses import dataclass
from hashlib import sha256
from http.client import HTTPException
import json
from itertools import islice
from math import isfinite
import os
from pathlib import Path
import sqlite3
from struct import unpack
import sys
from tempfile import NamedTemporaryFile
from time import sleep
import unicodedata
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from zipfile import BadZipFile, ZipFile
from zlib import error as DecompressionError


BASE_URL = 'https://api.jina.ai/v1'
ENDPOINT = BASE_URL + '/embeddings'
V4_MODEL = 'jina-embeddings-v4'
V5_MODEL = 'jina-embeddings-v5-text-small'
MODEL = V4_MODEL
DIMENSIONS = 2048
SUPPORTED_DIMENSIONS = {V4_MODEL: (128, 256, 512, 1024, 2048), V5_MODEL: (32, 64, 128, 256, 512, 1024)}
ENV_FILE = Path(__file__).resolve().parents[2] / '.env'
SKILL_ENV_FILE = Path(__file__).resolve().parents[1] / '.env'
ASSETS = Path(__file__).resolve().parents[1] / 'assets'
SETTINGS = {'JINA_API_KEY', 'JINA_BASE_URL', 'JINA_EMBEDDING_MODEL', 'JINA_EMBEDDING_DIMENSIONS'}
DOCUMENT_TASK = 'retrieval.passage'
QUERY_TASK = 'retrieval.query'
BATCH_SIZE = 64
MAX_WORKERS = 4


class VectorUnavailable(RuntimeError):
    """A stable status code suitable for a keyword fallback reason."""

    def __init__(self, reason: str, http_status: int | None = None):
        self.reason = reason
        self.http_status = http_status
        super().__init__(reason)


@dataclass(frozen=True)
class EmbeddingOptions:
    model: str = MODEL
    dimensions: int = DIMENSIONS
    endpoint: str = ENDPOINT

    def __post_init__(self):
        if self.endpoint != ENDPOINT:
            raise VectorUnavailable('invalid_endpoint')
        if self.model not in SUPPORTED_DIMENSIONS:
            raise VectorUnavailable('unsupported_model')
        if self.dimensions not in SUPPORTED_DIMENSIONS[self.model]:
            raise VectorUnavailable('invalid_dimensions')


def _default_env_files() -> list[Path]:
    """Candidate .env paths ordered from lowest to highest precedence."""
    candidates = [ENV_FILE, SKILL_ENV_FILE, Path.cwd() / '.env']
    unique, seen = [], set()
    for path in candidates:
        try:
            resolved = path.resolve()
        except OSError:
            resolved = path
        if resolved not in seen:
            seen.add(resolved)
            unique.append(path)
    return unique


def load_settings(dotenv_path: Path | None = None) -> tuple[str | None, EmbeddingOptions]:
    """Read local configuration across standard .env locations, with environment overrides."""
    values = {}
    paths = [dotenv_path] if dotenv_path is not None else _default_env_files()
    for candidate in paths:
        try:
            lines = Path(candidate).read_text(encoding='utf-8-sig').splitlines()
        except FileNotFoundError:
            continue
        except (OSError, UnicodeError):
            raise VectorUnavailable('config_unavailable') from None
        for line in lines:
            key, sep, value = line.partition('=')
            key = key.strip()
            if sep and key in SETTINGS:
                value = value.strip()
                if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                    value = value[1:-1]
                values[key] = value
    values.update({key: os.environ[key].strip() for key in SETTINGS if key in os.environ})
    model = values.get('JINA_EMBEDDING_MODEL') or MODEL
    default_dims = 512 if model == V5_MODEL else DIMENSIONS
    try:
        dimensions = int(values.get('JINA_EMBEDDING_DIMENSIONS') or default_dims)
    except ValueError:
        raise VectorUnavailable('invalid_dimensions') from None
    endpoint = (values.get('JINA_BASE_URL') or BASE_URL).rstrip('/') + '/embeddings'
    return values.get('JINA_API_KEY'), EmbeddingOptions(model, dimensions, endpoint)


def _numpy():
    try:
        import numpy
    except ImportError:
        raise VectorUnavailable('numpy_unavailable') from None
    return numpy


def _key(api_key):
    key = (api_key or '').strip()
    if not key:
        raise VectorUnavailable('missing_key')
    if not key.isascii() or any(char.isspace() for char in key):
        raise VectorUnavailable('invalid_key')
    return key


def _manifest(dataset_fingerprint, options):
    return {'version': 1, 'model': options.model, 'dimensions': options.dimensions,
            'document_task': DOCUMENT_TASK, 'query_task': QUERY_TASK,
            'normalization': 'l2', 'dataset_fingerprint': dataset_fingerprint}


def embed(texts, api_key, task, *, options: EmbeddingOptions | None = None):
    """Return validated vectors in request order. Never put the credential in a URL."""
    key = _key(api_key)
    options = options or EmbeddingOptions()
    payload = dict(input=texts, model=options.model, task=task, dimensions=options.dimensions)
    if options.model == V4_MODEL:
        payload.update(input=[{'text': text} for text in texts], embedding_type='base64')
    body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
    request = Request(options.endpoint, data=body, method='POST', headers={
        'Content-Type': 'application/json', 'Accept': 'application/json',
    })
    request.add_unredirected_header('Authorization', f'Bearer {key}')
    max_bytes = 8192 + len(texts) * options.dimensions * 40
    for attempt in range(3):
        try:
            with urlopen(request, timeout=50) as response:
                raw = response.read(max_bytes + 1)
            break
        except HTTPError as error:
            error.close()
            retry_after = error.headers.get('Retry-After', '') if error.headers else ''
            if attempt < 2 and error.code in {500, 502, 503, 504}:
                sleep(1 << attempt)
                continue
            if attempt < 2 and error.code == 429 and retry_after.isdecimal() and len(retry_after) <= 2:
                delay = int(retry_after)
                if delay <= 20:
                    sleep(max(1, delay))
                    continue
            status = {401: 'unauthorized', 403: 'unauthorized', 402: 'quota', 429: 'quota'}
            raise VectorUnavailable(status.get(error.code, 'service_error'), error.code) from None
        except (OSError, HTTPException):
            if attempt < 2:
                sleep(1 << attempt)
                continue
            raise VectorUnavailable('network') from None
        except ValueError:
            raise VectorUnavailable('network') from None

    try:
        if len(raw) > max_bytes:
            raise ValueError
        response = json.loads(raw)
        if not isinstance(response, dict) or response.get('model', options.model) != options.model:
            raise ValueError
        items = response['data']
        if not isinstance(items, list) or len(items) != len(texts):
            raise ValueError
        rows = {}
        for item in items:
            index, vector = item['index'], item['embedding']
            if options.model == V4_MODEL and isinstance(vector, str):
                raw_vector = b64decode(vector, validate=True)
                if len(raw_vector) != options.dimensions * 4:
                    raise ValueError
                vector = list(unpack(f'<{options.dimensions}f', raw_vector))
            if (type(index) is not int or index not in range(len(texts)) or index in rows
                    or not isinstance(vector, list) or len(vector) != options.dimensions
                    or any(type(number) not in (int, float) or not isfinite(number) for number in vector)):
                raise ValueError
            rows[index] = vector
        return [rows[index] for index in range(len(texts))]
    except (ValueError, TypeError, KeyError, OverflowError):
        raise VectorUnavailable('invalid_response') from None


def _normal_vectors(np, vectors):
    with np.errstate(over='ignore', invalid='ignore'):
        matrix = np.asarray(vectors, dtype=np.float32)
        norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    if not np.isfinite(norms).all() or np.any(norms == 0):
        raise VectorUnavailable('invalid_response')
    return matrix / norms


def _load_index(np, path, fingerprint, product_ids, options):
    count = len(product_ids)
    limits = {'manifest.npy': 8192, 'product_ids.npy': 4096 + count * 1024,
              'vectors.npy': 4096 + count * options.dimensions * 4}
    try:
        with path.open('rb') as stream:
            with ZipFile(stream) as archive:
                entries = archive.infolist()
                if (len(entries) != len(limits) or {item.filename for item in entries} != limits.keys()
                        or any(item.file_size > limits[item.filename] for item in entries)):
                    raise ValueError
            stream.seek(0)
            with np.load(stream, allow_pickle=False) as index:
                manifest = index['manifest']
                ids, matrix = index['product_ids'], index['vectors']
        if (manifest.shape != () or manifest.dtype.kind != 'U'
                or json.loads(manifest.item()) != _manifest(fingerprint, options)
                or ids.shape != (count,) or ids.dtype.kind != 'U'
                or set(ids.tolist()) != product_ids or matrix.shape != (count, options.dimensions)
                or matrix.dtype != np.float32 or not np.isfinite(matrix).all()
                or not np.allclose(np.linalg.norm(matrix, axis=1), 1, atol=0.001)):
            raise ValueError
    except FileNotFoundError:
        raise VectorUnavailable('index_missing') from None
    except (OSError, ValueError, TypeError, KeyError, EOFError, RuntimeError, BadZipFile, DecompressionError):
        raise VectorUnavailable('index_mismatch') from None
    return ids, matrix


def rank_products(query: str, vector_path: Path, *, dataset_fingerprint: str,
                  product_ids: set[str], api_key: str | None, limit: int,
                  options: EmbeddingOptions | None = None) -> list[str]:
    """Look up product IDs using the caller's matching catalog and one product query."""
    key = _key(api_key)
    np = _numpy()
    ids, matrix = _load_index(np, Path(vector_path), dataset_fingerprint, product_ids, options or EmbeddingOptions())
    phrase = ' '.join(unicodedata.normalize('NFKC', query).split())
    if not phrase or len(phrase) > 512:
        raise VectorUnavailable('invalid_query')
    request_options = {'options': options} if options is not None else {}
    vector = _normal_vectors(np, embed([phrase], key, QUERY_TASK, **request_options))[0]
    order = np.argsort(-(matrix @ vector), kind='stable')[:limit]
    return ids[order].tolist()


def _products(database):
    try:
        with closing(sqlite3.connect(Path(database).resolve().as_uri() + '?mode=ro', uri=True)) as conn:
            item = conn.execute("SELECT value FROM metadata WHERE key='dataset_fingerprint'").fetchone()
            rows = conn.execute('SELECT product_id, name, name_zh, aliases FROM products ORDER BY product_id')
            ids, texts = [], []
            for product_id, name, name_zh, raw_aliases in rows:
                aliases = json.loads(raw_aliases) if raw_aliases else []
                if not isinstance(aliases, list) or not all(isinstance(alias, str) for alias in aliases):
                    raise ValueError
                parts = dict.fromkeys(' '.join(value.split()) for value in [name, name_zh, *aliases]
                                      if isinstance(value, str) and value.strip())
                if not isinstance(product_id, str) or not product_id or len(product_id) > 256 or not parts:
                    raise ValueError
                ids.append(product_id)
                texts.append(' | '.join(parts))
        if not item or not isinstance(item[0], str) or not item[0] or not ids or len(set(ids)) != len(ids):
            raise ValueError
        return item[0], ids, texts
    except (sqlite3.Error, OSError, ValueError, TypeError):
        raise VectorUnavailable('catalog_unavailable') from None


def _load_batch(np, path, rows, dimensions):
    try:
        with path.open('rb') as handle:
            if os.fstat(handle.fileno()).st_size > 4096 + rows * dimensions * 4:
                return None
            matrix = np.load(handle, allow_pickle=False)
    except (OSError, ValueError, EOFError):
        return None
    if (not isinstance(matrix, np.ndarray) or matrix.shape != (rows, dimensions)
            or matrix.dtype != np.float32 or not np.isfinite(matrix).all()
            or not np.allclose(np.linalg.norm(matrix, axis=1), 1, atol=0.001)):
        return None
    return matrix


def _save_batch(np, path, matrix):
    temporary = None
    try:
        with NamedTemporaryFile(dir=path.parent, suffix='.tmp', delete=False) as handle:
            temporary = Path(handle.name)
            np.save(handle, matrix, allow_pickle=False)
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _completed_batches(acquire, starts, workers):
    if workers == 1:
        for start in starts:
            yield start, acquire(start)
        return
    starts = iter(starts)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        pending = {pool.submit(acquire, start): start for start in islice(starts, workers)}
        while pending:
            finished, _ = wait(pending, return_when=FIRST_COMPLETED)
            completed = [(pending.pop(future), future.result()) for future in finished]
            pending.update({pool.submit(acquire, start): start for start in islice(starts, len(completed))})
            yield from completed


def build_index(database: Path, output: Path, *, api_key: str | None, allow_product_upload: bool,
                options: EmbeddingOptions | None = None, progress: bool = False, workers: int = 1) -> int:
    """Send product names and aliases with explicit approval, then publish a matched NPZ."""
    if not allow_product_upload:
        raise VectorUnavailable('consent_required')
    if type(workers) is not int or not 1 <= workers <= MAX_WORKERS:
        raise VectorUnavailable('invalid_workers')
    key = _key(api_key)
    np = _numpy()
    output = Path(output)
    if output.suffix.casefold() != '.npz' or output.resolve() == Path(database).resolve():
        raise VectorUnavailable('invalid_index_path')
    fingerprint, ids, texts = _products(database)
    request_options = {'options': options} if options is not None else {}
    options = options or EmbeddingOptions()
    manifest = _manifest(fingerprint, options)
    checkpoint_id = sha256(json.dumps([manifest, BATCH_SIZE, ids, texts], ensure_ascii=False).encode()).hexdigest()
    cache = output.with_name(output.name + '.partial')
    checkpoint = cache / checkpoint_id
    starts = range(0, len(texts), BATCH_SIZE)
    shard_paths = {start: checkpoint / f'{start}.npy' for start in starts}

    def acquire(start):
        batch = texts[start:start + BATCH_SIZE]
        shard = shard_paths[start]
        matrix = _load_batch(np, shard, len(batch), options.dimensions)
        if matrix is None:
            matrix = _normal_vectors(np, embed(batch, key, DOCUMENT_TASK, **request_options))
            _save_batch(np, shard, matrix)
        return matrix

    matrices, indexed = {}, 0
    temporary = None
    try:
        checkpoint.mkdir(parents=True, exist_ok=True)
        for start, matrix in _completed_batches(acquire, starts, workers):
            matrices[start] = matrix
            indexed += len(matrix)
            if progress:
                print(f'Indexed {indexed}/{len(texts)} products', file=sys.stderr, flush=True)
        with NamedTemporaryFile(dir=output.parent, suffix='.npz', delete=False) as handle:
            temporary = Path(handle.name)
            np.savez(handle, manifest=json.dumps(manifest), product_ids=np.asarray(ids),
                     vectors=np.concatenate([matrices[start] for start in starts]))
        _load_index(np, temporary, fingerprint, set(ids), options)
        temporary.replace(output)
    except OSError:
        raise VectorUnavailable('index_write_failed') from None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    for shard in shard_paths.values():
        try:
            shard.unlink(missing_ok=True)
        except OSError:
            pass
    for directory in (checkpoint, cache):
        try:
            directory.rmdir()
        except OSError:
            pass
    return len(ids)


def verify_local_index(database: Path, vector_path: Path, options: EmbeddingOptions | None = None) -> int:
    """Verify the bundled NPZ index matches the SQLite catalog fingerprint, model, and dimensions."""
    np = _numpy()
    fingerprint, ids, _ = _products(database)
    _load_index(np, Path(vector_path), fingerprint, set(ids), options or EmbeddingOptions())
    return len(ids)


def main(argv=None):
    parser = argparse.ArgumentParser(description='可选 Jina 产品向量索引')
    commands = parser.add_subparsers(dest='command', required=True)
    check = commands.add_parser('check', help='检查本机 Jina 配置以及与本地向量索引的维度/指纹一致性')
    check.add_argument('--db', type=Path, default=ASSETS / 'background.sqlite')
    check.add_argument('--vectors', type=Path)
    build = commands.add_parser('build', help='为本地库创建匹配版本的产品向量')
    build.add_argument('--db', required=True, type=Path)
    build.add_argument('--out', required=True, type=Path)
    build.add_argument('--allow-product-upload', action='store_true', help='已核对产品文本可发给 Jina')
    build.add_argument('--workers', type=int, choices=range(1, MAX_WORKERS + 1), default=1,
                       help='产品向量批次请求并发数')
    args = parser.parse_args(argv)
    try:
        api_key, options = load_settings()
        result = {'status': 'ok', 'model': options.model, 'dimensions': options.dimensions}
        if args.command == 'check':
            vector_path = args.vectors or args.db.with_name('product_vectors.npz')
            if args.db.exists() or vector_path.exists() or args.vectors is not None:
                result['products'] = verify_local_index(args.db, vector_path, options)
                result['index_verified'] = True
            embed(['steel'], api_key, QUERY_TASK, options=options)
        else:
            result['products'] = build_index(args.db, args.out, api_key=api_key,
                                             allow_product_upload=args.allow_product_upload,
                                             options=options, progress=True, workers=args.workers)
    except VectorUnavailable as error:
        result = {'status': 'unavailable', 'reason': error.reason}
        if error.http_status is not None:
            result['http_status'] = error.http_status
        print(json.dumps(result))
        return 1
    print(json.dumps(result))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
