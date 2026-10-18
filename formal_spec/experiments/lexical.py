"""Explicit local BM25 alternative to the official embedding retrieval.

Index the same ``combined`` text as the official corpus, never FixedCode. Scores
are FTS5 BM25 scores, not cosine similarities; the embedding threshold does not
apply. Original CSV and embeddings remain untouched.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import time
import uuid

VERSION = 'sqlite-fts5-bm25-v1'


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open('rb') as handle:
        for block in iter(lambda: handle.read(8 * 1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def build_index(corpus: Path, output: Path, expected_sha256: str) -> dict:
    if output.exists():
        raise FileExistsError('Refusing to overwrite a retrieval index')
    started = time.monotonic()
    identity = corpus.stat()
    actual = sha256(corpus)
    if actual != expected_sha256:
        raise ValueError('Corpus checksum differs from configured retrieval input')
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_name(output.name + '.' + uuid.uuid4().hex + '.pending')
    rows = headers = 0
    try:
        with sqlite3.connect(temporary) as db:
            db.execute('CREATE TABLE metadata (json TEXT NOT NULL)')
            db.execute('CREATE TABLE examples (id INTEGER PRIMARY KEY, buggy TEXT, fixed TEXT, cause TEXT)')
            db.execute("CREATE VIRTUAL TABLE search USING fts5(combined, tokenize='unicode61')")
            csv.field_size_limit(16 * 1024 * 1024)
            with corpus.open(newline='', encoding='utf-8') as handle:
                reader = csv.DictReader(handle)
                required = {'BuggyCode', 'FixedCode', 'RootCause', 'combined', 'ada_embedding'}
                if not required <= set(reader.fieldnames or []):
                    raise ValueError('Corpus does not contain official retrieval columns')
                for row in reader:
                    if all(row.get(key) == key for key in required):
                        headers += 1
                        continue
                    # Original vectors were validated separately; do not parse
                    # hundreds of millions of floats for a text-only index.
                    if not row['combined'] or not (row['ada_embedding'] or '').lstrip().startswith('['):
                        raise ValueError('Unexpected non-vector row in the verified corpus')
                    rows += 1
                    db.execute('INSERT INTO examples VALUES (?,?,?,?)',
                               (rows, row['BuggyCode'], row['FixedCode'], row['RootCause']))
                    db.execute('INSERT INTO search(rowid, combined) VALUES (?,?)', (rows, row['combined']))
            if not rows:
                raise ValueError('Empty retrieval corpus')
            if corpus.stat().st_size != identity.st_size or corpus.stat().st_mtime_ns != identity.st_mtime_ns:
                raise ValueError('Corpus changed while indexing')
            metadata = {'backend': VERSION, 'corpus_sha256': actual,
                        'corpus_bytes': identity.st_size, 'rows': rows,
                        'repeated_headers_skipped': headers, 'indexed_field': 'combined',
                        'sqlite_version': sqlite3.sqlite_version, 'seconds': time.monotonic() - started}
            db.execute('INSERT INTO metadata VALUES (?)', (json.dumps(metadata),))
            db.execute("INSERT INTO search(search) VALUES ('optimize')")
        temporary.replace(output)
    finally:
        temporary.unlink(missing_ok=True)
    return {**metadata, 'index_sha256': sha256(output), 'index_bytes': output.stat().st_size}


class BM25Index:
    def __init__(self, path: Path, expected_corpus_sha256: str):
        self.path = path.resolve()
        with self.connect() as db:
            self.metadata = json.loads(db.execute('SELECT json FROM metadata').fetchone()[0])
        if self.metadata.get('backend') != VERSION or self.metadata.get('corpus_sha256') != expected_corpus_sha256:
            raise ValueError('Retrieval index version/corpus checksum mismatch')

    def connect(self):
        return sqlite3.connect(self.path.as_uri() + '?mode=ro', uri=True)

    def search(self, query: str, n: int = 1) -> list[dict]:
        if not isinstance(query, str) or not query.strip():
            raise ValueError('Nonempty query text required')
        if type(n) is not int or not 1 <= n <= 20:
            raise ValueError('n must be an integer from 1 to 20')
        # Parameterize MATCH and quote each token; arbitrary FTS operators never
        # enter the query. Fixed first-64 distinct tokens bound retrieval work.
        terms = list(dict.fromkeys(re.findall(r'\w+', query.lower())))[:64]
        if not terms:
            return []
        match = ' OR '.join('"' + term + '"' for term in terms)
        with self.connect() as db:
            rows = db.execute('''SELECT e.id,e.buggy,e.fixed,e.cause,bm25(search)
                FROM search JOIN examples e ON e.id=search.rowid
                WHERE search MATCH ? ORDER BY bm25(search),e.id LIMIT ?''', (match, n)).fetchall()
        return [{'example_id': row[0], 'buggy_code': row[1], 'fixed_code': row[2],
                 'root_cause': row[3], 'bm25_score': -row[4], 'retrieval_backend': VERSION,
                 'cosine_threshold_applied': False} for row in rows]


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('corpus', type=Path)
    parser.add_argument('output', type=Path)
    parser.add_argument('--sha256', required=True)
    args = parser.parse_args()
    print(json.dumps(build_index(args.corpus, args.output, args.sha256), indent=2))
