import os

from flask import Flask, request, jsonify
import pandas as pd
import ast
import gc
import openai
from functools import lru_cache
from openai import OpenAI
from scipy.spatial.distance import cosine

from src.config import OPENAI_API_KEY

if not os.environ.get("OPENAI_API_KEY") and OPENAI_API_KEY:
    os.environ["OPENAI_API_KEY"] = OPENAI_API_KEY
app = Flask(__name__)

retrieval_backend = os.environ.get('REINFIX_RETRIEVAL_BACKEND', 'embedding')
if retrieval_backend not in ('embedding', 'bm25'):
    raise ValueError('Unknown ReInFix retrieval backend')
client = OpenAI() if retrieval_backend == 'embedding' else None


@lru_cache(maxsize=None)
def load_data(file_path):
    df = pd.read_csv(file_path)
    print("Loading data...")

    def safe_eval(x):
        try:
            return ast.literal_eval(x)
        except:
            return None

    # Parsing 97k flat numeric arrays creates many temporary AST nodes.
    # Cyclic GC otherwise repeatedly traverses all retained vector lists.
    # Reference counting still releases each temporary parse tree; restore the
    # caller's GC state even if pandas fails. Parsing/results stay unchanged.
    gc_enabled = gc.isenabled()
    try:
        gc.disable()
        df['ada_embedding'] = df['ada_embedding'].apply(safe_eval)
    finally:
        if gc_enabled:
            gc.enable()
    print("Loading completed")
    df = df.dropna(subset=['ada_embedding'])
    return df


def get_embedding(text, model="text-embedding-3-large"):
    # text = text.replace("\n", " ")
    return client.embeddings.create(input=[text], model=model).data[0].embedding


def search_reviews(df, input_pattern, n, threshold):
    input_embedding = get_embedding(input_pattern, model=os.environ.get("REINFIX_EMBEDDING_MODEL", "text-embedding-3-large"))
    df["similarity"] = df.ada_embedding.apply(lambda x: 1 - cosine(x, input_embedding))
    filtered_df = df[df["similarity"] > threshold]

    if filtered_df.empty:
        return pd.DataFrame()

    results = (
        filtered_df.sort_values("similarity", ascending=False)
        .head(n)
    )

    return results


datafile_path = os.environ.get("REINFIX_RAG_CORPUS", "../retrieval_base/embedded_cause_97k.csv")
if retrieval_backend == 'bm25':
    from pathlib import Path
    from formal_spec.experiments.lexical import BM25Index
    lexical_index = BM25Index(Path(os.environ['REINFIX_BM25_INDEX']), os.environ['REINFIX_CORPUS_SHA256'])
    df = None
else:
    df = load_data(datafile_path)
print("Data loaded successfully.")


@app.route('/search', methods=['POST'])
def search():
    data = request.json
    query = data.get('query')
    n = data.get('n')
    threshold = data.get('threshold')

    if not query:
        return jsonify({"error": "No query provided"}), 400

    if retrieval_backend == 'bm25':
        try:
            results = lexical_index.search(query, n)
        except ValueError as exc:
            return jsonify({'error': str(exc)}), 400
        trace = os.environ.get('REINFIX_RETRIEVAL_TRACE')
        if trace:
            import json
            with open(trace, 'a', encoding='utf-8') as handle:
                handle.write(json.dumps({'query': query, 'n': n, 'ignored_cosine_threshold': threshold,
                                         'backend': 'sqlite-fts5-bm25-v1', 'results': results}) + '\n')
        return jsonify(results or [{'message': 'No lexical matches', 'retrieval_backend': 'sqlite-fts5-bm25-v1'}])

    results = search_reviews(df, query, n=n, threshold=threshold)

    response = []
    if results.empty:
        response.append({"message": "No examples with similarity greater than the threshold"})
    else:
        for _, row in results.iterrows():
            response.append({
                "similarity": float(row['similarity']),
                "buggy_code": row['BuggyCode'],
                "fixed_code": row['FixedCode'],
                "root_cause": row['RootCause']
            })

    return jsonify(response)


if __name__ == '__main__':
    app.run(host="127.0.0.1", port=int(os.environ.get("REINFIX_RAG_PORT", "5000")), debug=False, use_reloader=False)
