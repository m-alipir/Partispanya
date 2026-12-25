"""Leakage-controlled semantic model measurement for the T3b gold corpus."""
from __future__ import annotations

import argparse
import hashlib
import json
import time
from collections import Counter
from pathlib import Path

import numpy as np

from agent_hub.decision_router import CLASSES, _load_trained_model, _predict_semantic_head, extract_structural_features
from agent_hub.semantic_embedder import embed_texts, resolve_embedding_model_name
from agent_hub.trainer import (
    BUILTIN_SEEDS,
    _evaluate_semantic_cv,
    _fit_semantic_arrays,
    _predict_semantic_arrays,
    train_decision_model,
)


def load(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def cv_confusion(X, labels, S, seed_X, seed_labels, seed_S):
    by_class = {label: [] for label in CLASSES}
    for index, label in enumerate(labels):
        by_class[label].append(index)
    folds = [[] for _ in range(5)]
    for label in CLASSES:
        for position, index in enumerate(by_class[label]):
            folds[position % 5].append(index)
    matrix = {expected: {predicted: 0 for predicted in CLASSES} for expected in CLASSES}
    for fold_index, validation_indices in enumerate(folds):
        training_indices = [i for f, items in enumerate(folds) if f != fold_index for i in items]
        X_train = np.vstack([X[training_indices], seed_X])
        S_train = np.vstack([S[training_indices], seed_S])
        y_train = [labels[i] for i in training_indices] + list(seed_labels)
        weights = [1.0] * len(y_train)
        head = _fit_semantic_arrays(X_train, y_train, weights, classes=CLASSES, S=S_train)
        for index in validation_indices:
            scores = _predict_semantic_arrays(head, X[index], S[index])
            predicted = CLASSES[int(np.argmax(scores))]
            matrix[labels[index]][predicted] += 1
    return matrix


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--train", type=Path, required=True)
    parser.add_argument("--holdout", type=Path, required=True)
    parser.add_argument("--cv-corpus", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    train, holdout = load(args.train), load(args.holdout)
    train_hashes = {hashlib.sha256(x["prompt"].strip().encode()).hexdigest() for x in train}
    hold_hashes = {hashlib.sha256(x["prompt"].strip().encode()).hexdigest() for x in holdout}
    if train_hashes & hold_hashes:
        raise SystemExit("leakage: duplicate prompt found across train and holdout")
    if not train or not holdout:
        raise SystemExit("empty train or holdout corpus")
    cv_records = load(args.cv_corpus) if args.cv_corpus else train
    result = {
        "train_count": len(train),
        "train_distribution": dict(Counter(x["category"] for x in train)),
        "cv_count": len(cv_records),
        "cv_distribution": dict(Counter(x["category"] for x in cv_records)),
        "holdout_count": len(holdout),
        "holdout_distribution": dict(Counter(x["category"] for x in holdout)),
        "overlap": 0,
        "models": {},
    }
    for alias in ("potion-multi", "qwen3-q"):
        model_name = resolve_embedding_model_name(alias)
        cv_texts = [x["prompt"] for x in cv_records]
        cv_X = embed_texts(cv_texts, model_name=model_name, use_cache=True)
        seed_texts = [x[0] for x in BUILTIN_SEEDS]
        seed_X = embed_texts(seed_texts, model_name=model_name, use_cache=True)
        if cv_X is None or seed_X is None:
            raise SystemExit(f"embedding unavailable: {alias}")
        cv_y = [x["category"] for x in cv_records]
        cv_S = np.asarray([extract_structural_features(x["prompt"]) for x in cv_records], dtype=np.float32)
        seed_S = np.asarray([extract_structural_features(text) for text in seed_texts], dtype=np.float32)
        cv = _evaluate_semantic_cv(
            cv_X, cv_y, [1.0] * len(cv_y), classes=CLASSES, S=cv_S,
            aux_X=seed_X, aux_S=seed_S,
            aux_labels=[x[1] for x in BUILTIN_SEEDS], aux_weights=[1.0] * len(BUILTIN_SEEDS),
        )
        cv_matrix = cv_confusion(
            cv_X, cv_y, cv_S, seed_X, [x[1] for x in BUILTIN_SEEDS], seed_S
        )
        cv_correct = sum(cv_matrix[label][label] for label in CLASSES)
        if round(cv_correct / len(cv_y), 4) != cv:
            raise SystemExit(f"CV matrix does not match trainer accuracy for {alias}")
        fit_started = time.perf_counter()
        train_decision_model(gold_file=args.train, embedding_model=alias)
        fit_seconds = time.perf_counter() - fit_started
        model = _load_trained_model()
        if not model or not isinstance(model.get("_decoded_semantic_head"), dict):
            raise SystemExit(f"trained semantic head unavailable: {alias}")
        head = model["_decoded_semantic_head"]
        hold_texts = [x["prompt"] for x in holdout]
        # Warmup is outside the timed uncached inference pass.
        embed_texts([hold_texts[0]], model_name=model_name, use_cache=False)
        inference_started = time.perf_counter()
        ho = embed_texts(hold_texts, model_name=model_name, use_cache=False)
        if ho is None:
            raise SystemExit(f"holdout embedding unavailable: {alias}")
        S_ho = np.asarray([extract_structural_features(x["prompt"]) for x in holdout], dtype=np.float32)
        cm = {expected: {predicted: 0 for predicted in CLASSES} for expected in CLASSES}
        for idx, item in enumerate(holdout):
            probs = _predict_semantic_head(head, ho[idx], struct_vec=S_ho[idx])
            predicted = max(CLASSES, key=lambda label: probs[label])
            cm[item["category"]][predicted] += 1
        inference_seconds = time.perf_counter() - inference_started
        correct = sum(cm[c][c] for c in CLASSES)
        result["models"][alias] = {
            "resolved_model": model_name,
            "cv5_accuracy": cv,
            "cv5_confusion_matrix": cv_matrix,
            "cv5_correct": cv_correct,
            "holdout_accuracy": round(correct / len(holdout), 4),
            "confusion_matrix": cm,
            "holdout_uncached_inference_seconds_after_warmup": round(inference_seconds, 4),
            "fit_seconds": round(fit_seconds, 4),
            "total_seconds": round(fit_seconds + inference_seconds, 4),
        }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
