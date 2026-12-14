"""Build or query the restricted 408 page index. Run from repository root."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
HOME = ROOT / "仅本机"
DATA = HOME / "408"
sys.path.insert(0, str(HOME / "408deps"))
os.environ["OPENBLAS_NUM_THREADS"] = "1"
os.environ["OMP_NUM_THREADS"] = "1"
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.neural_network import MLPClassifier
from sklearn.metrics import confusion_matrix
from sklearn.model_selection import GroupShuffleSplit
import numpy as np

SUBJECTS = ["数据结构", "计算机组成原理", "操作系统", "计算机网络"]


def pages():
    for book, subject in enumerate(SUBJECTS):
        folder = DATA / str(book)
        meta = json.loads((folder / "meta.json").read_bytes())
        for n in range(1, meta["pages"] + 1):
            path = folder / f"{n}.txt"
            raw = path.read_text(encoding="utf8") if path.exists() else ""
            text = re.sub(r"(?<=[\u3400-\u9fff])\s+(?=[\u3400-\u9fff])", "", raw)
            text = re.sub(r"[ \t]+", " ", text).strip()
            yield {"subject": subject, "pdf_page": n, "sha256": meta["sha"],
                   "text": text, "method": "pdf_text" if book < 2 or (book, n) == (2, 635) else "windows_ocr",
                   "status": "missing" if not path.exists() else "sparse" if len(text) < 80 else "candidate",
                   "content_hash": hashlib.sha256(raw.encode()).hexdigest()}


def vectorizer():
    return TfidfVectorizer(analyzer="char", ngram_range=(2, 3), min_df=3,
                           max_features=16000, sublinear_tf=True, dtype=np.float32)


def fit(rows):
    labels = np.array([SUBJECTS.index(row["subject"]) for row in rows])
    groups = [f"{r['subject']}-{(r['pdf_page'] - 1)//12}" for r in rows]
    texts = [r["text"] for r in rows]
    split = GroupShuffleSplit(n_splits=1, test_size=.2, random_state=408)
    train, test = next(split.split(texts, labels, groups))
    vector = vectorizer()
    x = vector.fit_transform([texts[i] for i in train])
    model = MLPClassifier(hidden_layer_sizes=(32,), max_iter=100, random_state=408,
                          batch_size=64, learning_rate_init=.005)
    model.fit(x, labels[train])
    predicted = model.predict(vector.transform([texts[i] for i in test]))
    return {"subject_order": SUBJECTS, "train": len(train), "test": len(test),
            "features": x.shape[1], "iterations": model.n_iter_,
            "confusion_matrix": confusion_matrix(labels[test], predicted).tolist(),
            "page_source_accuracy": float(np.mean(predicted == labels[test]))}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("query", nargs="?")
    parser.add_argument("--subject", choices=SUBJECTS)
    args = parser.parse_args()
    records = list(pages())
    good = [r for r in records if r["status"] == "candidate"]
    if args.query:
        vector = vectorizer()
        matrix = vector.fit_transform([r["text"] for r in good])
        scores = (matrix @ vector.transform([args.query]).T).toarray().ravel()
        hits = [i for i in np.argsort(-scores) if scores[i] > 0
                and (not args.subject or good[i]["subject"] == args.subject)]
        for i in hits[:8]:
            print(good[i]["subject"], good[i]["pdf_page"], round(float(scores[i]), 4))
        return
    if any(row["status"] == "missing" for row in records):
        raise SystemExit("Incomplete page cache")
    report = fit(good)
    report["pages"] = len(records)
    report["sparse"] = len(records) - len(good)
    for label in SUBJECTS:
        subset = [r for r in records if r["subject"] == label]
        report[label] = [len(subset), sum(r["status"] == "candidate" for r in subset)]
    temporary = DATA / "pages.tmp"
    with temporary.open("w", encoding="utf8") as stream:
        for row in records:
            stream.write(json.dumps(row, ensure_ascii=False) + "\n")
    temporary.replace(DATA / "pages.jsonl")
    (DATA / "evaluation.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf8")
    print(report)


if __name__ == "__main__":
    main()
