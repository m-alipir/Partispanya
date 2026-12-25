"""Local Multinomial Naive Bayes trainer for agent-hub decision router."""

from __future__ import annotations

import json
import math
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agent_hub.config import get_models_dir, get_outcomes_log_path, get_telemetry_log_path
from agent_hub.decision_router import (
    CLASSES,
    DECISION_MODEL_FILENAME,
    STRUCT_FEATURE_DIM,
    STRUCT_FEATURE_SCALE,
    classify_task,
    extract_structural_features,
    tokenize,
)
from agent_hub.semantic_embedder import (
    DEFAULT_EMBEDDING_MODEL,
    embed_texts,
    encode_matrix_b64,
    resolve_embedding_model_name,
)

# Balanced Turkish/English seed dataset for reliable baseline classification.
BUILTIN_SEEDS: list[tuple[str, str]] = [
    # operational
    ("sunucuyu baslat", "operational"),
    ("dev sunucuyu başlat ve portu kontrol et", "operational"),
    ("sunucuyu yeniden baslat", "operational"),
    ("loglara bak", "operational"),
    ("hata loglarını kontrol et", "operational"),
    ("son 50 satır logları göster", "operational"),
    ("dosyayı bul", "operational"),
    ("config dosyasını bul", "operational"),
    ("meta restore yap", "operational"),
    ("unity meta restore", "operational"),
    ("handoff özeti çıkar", "operational"),
    ("devir notu oluştur", "operational"),
    ("git status kontrol et", "operational"),
    ("git diff özetle", "operational"),
    ("dosyaları listele", "operational"),
    ("kısa özet ver", "operational"),
    ("paketleri kur", "operational"),
    ("build al ve sonucu bildir", "operational"),
    ("start server", "operational"),
    ("restart the dev server", "operational"),
    ("check logs for errors", "operational"),
    ("show tail logs", "operational"),
    ("find file in workspace", "operational"),
    ("locate manifest file", "operational"),
    ("restore meta files", "operational"),
    ("generate handoff summary", "operational"),
    ("check git status", "operational"),
    ("list files in src folder", "operational"),
    ("run health check on localhost", "operational"),
    ("check which process is using port 8000", "operational"),
    # standard
    ("yeni endpoint ekle ve unit test yaz", "standard"),
    ("kullanıcı profil formuna validasyon ekle", "standard"),
    ("küçük bir bug düzelt ve testi çalıştır", "standard"),
    ("README dosyasını güncelle", "standard"),
    ("modal bileşeninin stilini düzelt", "standard"),
    ("csv parser helper fonksiyonu ekle", "standard"),
    ("API yanıt formatını güncelle", "standard"),
    ("PR için code review yap", "standard"),
    ("eksik unit testleri ekle", "standard"),
    ("filtreleme özelliği ekle", "standard"),
    ("tablo sıralama butonunu düzelt", "standard"),
    ("config loader içine varsayılan değer ekle", "standard"),
    ("add REST endpoint for user preferences", "standard"),
    ("write unit tests for parser module", "standard"),
    ("fix validation bug in login form", "standard"),
    ("update docs and usage examples", "standard"),
    ("add search filter to table component", "standard"),
    ("refactor helper function for readability", "standard"),
    ("implement pagination query parameter", "standard"),
    ("add retry flag to CLI command", "standard"),
    ("fix typo in error message", "standard"),
    ("update CSS layout for settings page", "standard"),
    ("add logging field to request handler", "standard"),
    ("review pull request diff", "standard"),
    # architectural
    ("ödeme sisteminde race condition kök nedenini analiz et", "architectural"),
    ("servisler arası deadlock ve memory leak sorununu çöz", "architectural"),
    ("çoklu ajan orkestrasyon mimarisini tasarla", "architectural"),
    ("event sourcing ve distributed lock mimari kararını değerlendir", "architectural"),
    ("veritabanı schema migration ve rollback stratejisi tasarla", "architectural"),
    ("state machine geçişlerindeki derin bug nedenini bul", "architectural"),
    ("thread safety ve concurrency bug incelemesi yap", "architectural"),
    ("sistem genelinde performans darboğazı analizi", "architectural"),
    ("kimlik doğrulama ve oauth güvenlik mimarisi denetimi", "architectural"),
    ("yeni önbellek katmanı mimari refactor planı", "architectural"),
    ("zero downtime data migration architecture", "architectural"),
    ("diagnose deep race condition in async scheduler", "architectural"),
    ("fix memory leak in background worker pipeline", "architectural"),
    ("design distributed consensus and idempotency protocol", "architectural"),
    ("resolve deadlock in transaction manager", "architectural"),
    ("perform root cause analysis on intermittent crash", "architectural"),
    ("architectural refactor for multi-tenant isolation", "architectural"),
    ("design state machine for workflow orchestrator", "architectural"),
    ("security audit for authentication and encryption layer", "architectural"),
    ("investigate performance bottleneck under high concurrency", "architectural"),
    ("design sharding strategy for time series storage", "architectural"),
    ("deep bug investigation for corrupted cache state", "architectural"),
]

_MAX_SESSION_FILES = 60
_MAX_SAMPLES_PER_SESSION = 30
_MAX_SESSION_FILE_BYTES = 2 * 1024 * 1024


def _extract_text(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                txt = item.get("text") or item.get("content")
                if isinstance(txt, str):
                    parts.append(txt)
        return " ".join(parts).strip()
    return ""


def _auto_label_weak(text: str) -> str | None:
    """Use cold-start classifier to weakly label unlabeled logs when confident."""
    result = classify_task(text)
    probs = result.get("probabilities") or {}
    task_type = result.get("task_type")
    if task_type not in CLASSES:
        return None
    if int(probs.get(task_type, 0)) >= 62:
        return task_type
    return None


def _load_session_samples(sessions_dir: Path) -> list[tuple[str, str]]:
    if not sessions_dir.is_dir():
        return []
    samples: list[tuple[str, str]] = []
    files = sorted(sessions_dir.rglob("*.jsonl"))[:_MAX_SESSION_FILES]
    for path in files:
        try:
            if path.stat().st_size > _MAX_SESSION_FILE_BYTES:
                continue
            count = 0
            with path.open("r", encoding="utf-8", errors="ignore") as fh:
                for line in fh:
                    if count >= _MAX_SAMPLES_PER_SESSION:
                        break
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    text = ""
                    label = obj.get("task_type") or obj.get("label")
                    if obj.get("role") == "user":
                        text = _extract_text(obj.get("content"))
                    elif isinstance(obj.get("payload"), dict):
                        payload = obj["payload"]
                        if payload.get("role") == "user":
                            text = _extract_text(payload.get("content"))
                        label = label or payload.get("task_type") or payload.get("label")
                    elif isinstance(obj.get("prompt"), str):
                        text = obj["prompt"].strip()
                    if not text or len(text) < 4 or len(text) > 1200:
                        continue
                    if label not in CLASSES:
                        label = _auto_label_weak(text)
                    if label in CLASSES:
                        samples.append((text, label))
                        count += 1
        except OSError:
            continue
    return samples


def _load_telemetry_samples(telemetry_path: Path) -> list[tuple[str, str]]:
    if not telemetry_path.is_file():
        return []
    samples: list[tuple[str, str]] = []
    try:
        with telemetry_path.open("r", encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(obj, dict):
                    continue
                text = ""
                for key in ("prompt", "task", "description", "command", "summary"):
                    val = obj.get(key)
                    if isinstance(val, str) and val.strip():
                        text = val.strip()
                        break
                if not text or len(text) < 4:
                    continue
                label = obj.get("task_type") or obj.get("label")
                if label not in CLASSES:
                    label = _auto_label_weak(text)
                if label in CLASSES:
                    samples.append((text, label))
    except OSError:
        return []
    return samples


def _parse_extra_samples(extra_samples: list[Any] | None) -> list[tuple[str, str]]:
    if not extra_samples:
        return []
    parsed: list[tuple[str, str]] = []
    for item in extra_samples:
        text = ""
        label = None
        if isinstance(item, (tuple, list)) and len(item) >= 2:
            text = str(item[0]).strip()
            label = str(item[1]).strip()
        elif isinstance(item, dict):
            text = str(item.get("text") or item.get("prompt") or "").strip()
            raw_label = item.get("label") or item.get("task_type")
            label = str(raw_label).strip() if raw_label is not None else None
        if text and label in CLASSES:
            parsed.append((text, label))
    return parsed


def _fit_nb(
    samples: list[tuple[str, str, float]] | list[tuple[str, str]],
    classes: tuple[str, ...] = CLASSES,
    alpha: float = 1.0,
) -> dict[str, Any]:
    class_doc_counts: dict[str, float] = {c: 0.0 for c in classes}
    class_token_counts: dict[str, dict[str, float]] = {c: defaultdict(float) for c in classes}
    class_total_tokens: dict[str, float] = {c: 0.0 for c in classes}
    vocab: set[str] = set()

    for item in samples:
        if len(item) == 3:
            text, label, weight = item[0], item[1], float(item[2])
        else:
            text, label, weight = item[0], item[1], 1.0
        if label not in classes or weight <= 0:
            continue
        feats = tokenize(text)
        class_doc_counts[label] += weight
        for feat in feats:
            class_token_counts[label][feat] += weight
            class_total_tokens[label] += weight
            vocab.add(feat)

    total_docs = sum(class_doc_counts.values()) or 1.0
    vocab_size = max(len(vocab), 1)
    log_priors: dict[str, float] = {}
    log_likelihoods: dict[str, dict[str, float]] = {}
    default_ll: dict[str, float] = {}

    for cls in classes:
        log_priors[cls] = round(
            math.log((class_doc_counts[cls] + alpha) / (total_docs + alpha * len(classes))),
            6,
        )
        denom = class_total_tokens[cls] + alpha * vocab_size
        default_ll[cls] = round(math.log(alpha / denom), 6)
        log_likelihoods[cls] = {
            tok: round(math.log((cnt + alpha) / denom), 6)
            for tok, cnt in class_token_counts[cls].items()
        }

    return {
        "log_priors": log_priors,
        "log_likelihoods": log_likelihoods,
        "default_log_likelihood": default_ll,
        "vocab_size": vocab_size,
        "class_counts": {c: round(class_doc_counts[c], 2) for c in classes},
        "total_docs": round(total_docs, 2),
        "alpha": alpha,
    }


def _predict_fit(model: dict[str, Any], text: str, classes: tuple[str, ...] = CLASSES) -> str:
    feats = tokenize(text)
    log_priors = model["log_priors"]
    log_likelihoods = model["log_likelihoods"]
    default_ll = model["default_log_likelihood"]
    best_cls = classes[0]
    best_score = -math.inf
    for cls in classes:
        score = float(log_priors.get(cls, -1.1))
        cls_ll = log_likelihoods.get(cls, {})
        fallback = float(default_ll.get(cls, -8.5))
        for feat in feats:
            score += float(cls_ll.get(feat, fallback))
        if score > best_score:
            best_score = score
            best_cls = cls
    return best_cls


def _evaluate_accuracy(samples: list[tuple[str, str, float]], model: dict[str, Any]) -> float:
    """Compute deterministic 5-fold CV accuracy when feasible, else train accuracy."""
    if len(samples) < 10:
        correct = sum(1 for text, label, _ in samples if _predict_fit(model, text) == label)
        return round(correct / max(len(samples), 1), 4)

    by_class: dict[str, list[tuple[str, str, float]]] = defaultdict(list)
    for item in samples:
        by_class[item[1]].append(item)

    folds: list[list[tuple[str, str, float]]] = [[] for _ in range(5)]
    for cls in CLASSES:
        for idx, item in enumerate(by_class[cls]):
            folds[idx % 5].append(item)

    correct = 0
    total = 0
    for fold_idx in range(5):
        val_set = folds[fold_idx]
        if not val_set:
            continue
        train_set: list[tuple[str, str, float]] = []
        for other_idx in range(5):
            if other_idx != fold_idx:
                train_set.extend(folds[other_idx])
        fold_model = _fit_nb(train_set)
        for text, label, _ in val_set:
            if _predict_fit(fold_model, text) == label:
                correct += 1
            total += 1
    return round(correct / max(total, 1), 4)


GOLD_TRAINING_FILENAME = "gold_training.jsonl"
UNLABELED_PROMPTS_FILENAME = "unlabeled_prompts.jsonl"

_DELEGATE_SEED_HINTS = (
    "tum ",
    "tüm ",
    "all ",
    "entire ",
    "whole ",
    "across ",
    "paralel",
    "parallel",
    "subagent",
    "alt ajan",
    "cok adim",
    "çok adım",
    "multi-step",
    "multi step",
    "coklu modul",
    "çoklu modül",
    "bastan kur",
    "baştan kur",
    "uctan uca",
    "uçtan uca",
    "mimari",
    "architect",
    "migration",
    "deadlock",
    "race condition",
)

_SYSTEM_BOILERPLATE_PREFIXES = (
    "<instructions>",
    "<environment_context>",
    "<system_message>",
    "<turn_aborted>",
    "<collaboration_mode>",
    "<skill>",
    "<codex_internal_context>",
    "<user_instructions>",
    "# agents.md",
    "# global antigravity",
    "you are ",
    "act as ",
    "<user_rules>",
    "<identity>",
)

_SYSTEM_XML_TAGS = (
    "<skill>",
    "</skill>",
    "<codex_internal_context>",
    "</codex_internal_context>",
    "<instructions>",
    "</instructions>",
    "<environment_context>",
    "</environment_context>",
    "<user_instructions>",
    "<system_message>",
    "# agents.md instructions",
)


def _contains_system_xml(text: str) -> bool:
    low = (text or "").lower()
    return any(tag in low for tag in _SYSTEM_XML_TAGS)


def _softmax_2d(logits: Any) -> Any:
    import numpy as np

    shifted = logits - np.max(logits, axis=1, keepdims=True)
    exps = np.exp(np.clip(shifted, -50.0, 0.0))
    return exps / np.sum(exps, axis=1, keepdims=True)


def _fit_semantic_arrays(
    X: Any,
    labels: list[str],
    weights: list[float],
    classes: tuple[str, ...],
    S: Any | None = None,
    reg: float = 0.08,
    epochs: int = 280,
    lr: float = 0.18,
    k: int = 7,
) -> dict[str, Any]:
    """Fit pure-numpy v4 hybrid (Weighted L2 Multinomial LogReg + bias + Weighted Cosine k-NN + Centroids)."""
    import numpy as np

    n, emb_dim = X.shape
    c = len(classes)
    cls_to_idx = {cls: i for i, cls in enumerate(classes)}
    y_idx = np.array([cls_to_idx[lbl] for lbl in labels], dtype=np.int64)
    w_arr = np.array([max(0.05, float(w)) for w in weights], dtype=np.float32)
    sw = (w_arr / max(float(np.sum(w_arr)), 1e-6)).astype(np.float64)

    # Concatenate bounded structural features for the linear Logistic Regression head only
    if S is not None and S.shape[0] == n and S.shape[1] > 0:
        struct_dim = int(S.shape[1])
        X_lin = np.hstack([X.astype(np.float64), float(STRUCT_FEATURE_SCALE) * S.astype(np.float64)])
    else:
        struct_dim = 0
        X_lin = X.astype(np.float64)

    d_lin = X_lin.shape[1]
    Y = np.zeros((n, c), dtype=np.float64)
    Y[np.arange(n), y_idx] = 1.0

    # 1) Weighted L2-Regularized Multinomial Logistic Regression (exact cross-entropy, Adam optimizer, unregularized bias)
    W = np.zeros((d_lin, c), dtype=np.float64)
    b = np.zeros((c,), dtype=np.float64)
    mW = np.zeros_like(W)
    vW = np.zeros_like(W)
    mb = np.zeros_like(b)
    vb = np.zeros_like(b)
    beta1, beta2, eps = 0.9, 0.999, 1e-8
    reg_eff = float(reg) / max(float(n), 1.0) * 10.0

    for t in range(1, max(1, int(epochs)) + 1):
        logits = X_lin @ W + b
        logits -= np.max(logits, axis=1, keepdims=True)
        exp_l = np.exp(np.clip(logits, -40.0, 0.0))
        probs = exp_l / np.maximum(np.sum(exp_l, axis=1, keepdims=True), 1e-12)
        diff = (probs - Y) * sw[:, None]
        gW = X_lin.T @ diff + reg_eff * W
        gb = np.sum(diff, axis=0)

        mW = beta1 * mW + (1.0 - beta1) * gW
        vW = beta2 * vW + (1.0 - beta2) * (gW * gW)
        mW_hat = mW / (1.0 - beta1**t)
        vW_hat = vW / (1.0 - beta2**t)
        W -= lr * mW_hat / (np.sqrt(vW_hat) + eps)

        mb = beta1 * mb + (1.0 - beta1) * gb
        vb = beta2 * vb + (1.0 - beta2) * (gb * gb)
        mb_hat = mb / (1.0 - beta1**t)
        vb_hat = vb / (1.0 - beta2**t)
        b -= lr * mb_hat / (np.sqrt(vb_hat) + eps)

    # 2) Weighted L2-normalized Class Centroids (semantic embedding space only)
    centroids = np.zeros((c, emb_dim), dtype=np.float32)
    for ci in range(c):
        mask = y_idx == ci
        if np.any(mask):
            cw = w_arr[mask].reshape(-1, 1)
            vec = np.sum(X[mask] * cw, axis=0)
            norm = float(np.linalg.norm(vec))
            centroids[ci] = vec / norm if norm > 1e-12 else vec

    return {
        "classes": list(classes),
        "head_type": "logreg_hybrid",
        "emb_dim": int(emb_dim),
        "struct_dim": int(struct_dim),
        "struct_scale": float(STRUCT_FEATURE_SCALE),
        "logit_temp": 1.0,
        "W": W.astype(np.float32),
        "b": b.astype(np.float32),
        "centroids": centroids,
        "exemplar_X": X.astype(np.float32),
        "exemplar_y": y_idx,
        "exemplar_w": np.log1p(w_arr).astype(np.float32),
        "k": min(k, max(1, n)),
        "knn_temp": 0.05,
        "centroid_temp": 0.07,
        "blend": [0.75, 0.20, 0.05],
    }


def _predict_semantic_arrays(head: dict[str, Any], q_vec: Any, s_vec: Any | None = None) -> Any:
    """Return class probability vector for a single L2-normalized query embedding (+ optional structural vector)."""
    import numpy as np

    c = len(head["classes"])
    struct_dim = int(head.get("struct_dim", 0) or 0)
    if struct_dim > 0 and s_vec is not None:
        lin_vec = np.concatenate([q_vec, float(head.get("struct_scale", STRUCT_FEATURE_SCALE)) * s_vec])
    elif struct_dim > 0 and head["W"].shape[0] == q_vec.shape[0] + struct_dim:
        lin_vec = np.concatenate([q_vec, np.zeros((struct_dim,), dtype=np.float32)])
    else:
        lin_vec = q_vec

    # 1) Logistic Regression (exact cross-entropy softmax)
    logit_temp = max(float(head.get("logit_temp", 1.0)), 1e-4)
    logits = (lin_vec @ head["W"] + head["b"]) / logit_temp
    logits = logits - float(np.max(logits))
    exp_l = np.exp(np.clip(logits, -50.0, 0.0))
    log_probs = exp_l / max(float(np.sum(exp_l)), 1e-12)

    # 2) Weighted Cosine k-NN
    sims = head["exemplar_X"] @ q_vec
    k = min(int(head["k"]), sims.shape[0])
    if k < sims.shape[0]:
        top_idx = np.argpartition(sims, -k)[-k:]
    else:
        top_idx = np.arange(sims.shape[0])
    top_sims = sims[top_idx]
    top_y = head["exemplar_y"][top_idx]
    top_w = head["exemplar_w"][top_idx]
    temp = float(head["knn_temp"])
    scaled = np.exp(np.clip((top_sims - float(np.max(top_sims))) / max(temp, 1e-4), -50.0, 0.0)) * top_w
    knn_scores = np.zeros((c,), dtype=np.float32)
    for idx_val, score_val in zip(top_y, scaled):
        knn_scores[int(idx_val)] += float(score_val)
    knn_sum = float(np.sum(knn_scores))
    knn_probs = knn_scores / knn_sum if knn_sum > 1e-12 else np.full((c,), 1.0 / c, dtype=np.float32)

    # 3) Class Centroids
    cen_sims = (head["centroids"] @ q_vec) / max(float(head["centroid_temp"]), 1e-4)
    cen_sims = cen_sims - float(np.max(cen_sims))
    exp_c = np.exp(np.clip(cen_sims, -50.0, 0.0))
    cen_probs = exp_c / max(float(np.sum(exp_c)), 1e-12)

    w_log, w_knn, w_cen = head["blend"]
    probs = w_log * log_probs + w_knn * knn_probs + w_cen * cen_probs
    total = float(np.sum(probs))
    return probs / total if total > 1e-12 else np.full((c,), 1.0 / c, dtype=np.float32)


def _serialize_semantic_head(head: dict[str, Any]) -> dict[str, Any]:
    return {
        "classes": list(head["classes"]),
        "head_type": str(head.get("head_type", "logreg_hybrid")),
        "emb_dim": int(head.get("emb_dim", head["centroids"].shape[1])),
        "struct_dim": int(head.get("struct_dim", 0)),
        "struct_scale": float(head.get("struct_scale", STRUCT_FEATURE_SCALE)),
        "logit_temp": float(head.get("logit_temp", 1.0)),
        "W": encode_matrix_b64(head["W"]),
        "b": [round(float(x), 6) for x in head["b"].tolist()],
        "centroids": encode_matrix_b64(head["centroids"]),
        "exemplar_X": encode_matrix_b64(head["exemplar_X"]),
        "exemplar_y": [int(x) for x in head["exemplar_y"].tolist()],
        "exemplar_w": [round(float(x), 4) for x in head["exemplar_w"].tolist()],
        "k": int(head["k"]),
        "knn_temp": float(head["knn_temp"]),
        "centroid_temp": float(head["centroid_temp"]),
        "blend": list(head["blend"]),
    }


def _evaluate_semantic_cv(
    X: Any,
    labels: list[str],
    weights: list[float],
    classes: tuple[str, ...] = CLASSES,
    n_folds: int = 5,
    S: Any | None = None,
    aux_X: Any | None = None,
    aux_S: Any | None = None,
    aux_labels: list[str] | None = None,
    aux_weights: list[float] | None = None,
) -> float:
    """Deterministic 5-fold stratified CV accuracy on L2-normalized embeddings (+ structural features)."""
    import numpy as np

    n = len(labels)
    if n < 10:
        head = _fit_semantic_arrays(X, labels, weights, classes, S=S)
        correct = sum(
            1
            for i in range(n)
            if classes[int(np.argmax(_predict_semantic_arrays(head, X[i], S[i] if S is not None else None)))]
            == labels[i]
        )
        return round(correct / max(n, 1), 4)

    by_cls: dict[str, list[int]] = defaultdict(list)
    for idx, lbl in enumerate(labels):
        by_cls[lbl].append(idx)

    folds: list[list[int]] = [[] for _ in range(n_folds)]
    for cls in classes:
        for pos, idx in enumerate(by_cls[cls]):
            folds[pos % n_folds].append(idx)

    correct = 0
    total = 0
    for f_idx in range(n_folds):
        val_idx = folds[f_idx]
        if not val_idx:
            continue
        train_idx: list[int] = []
        for other in range(n_folds):
            if other != f_idx:
                train_idx.extend(folds[other])
        X_tr = X[train_idx]
        S_tr = S[train_idx] if S is not None else None
        y_tr = [labels[i] for i in train_idx]
        w_tr = [weights[i] for i in train_idx]
        if aux_X is not None and aux_labels and aux_weights:
            X_tr = np.vstack([X_tr, aux_X])
            if S_tr is not None and aux_S is not None:
                S_tr = np.vstack([S_tr, aux_S])
            y_tr = y_tr + list(aux_labels)
            w_tr = w_tr + list(aux_weights)
        fold_head = _fit_semantic_arrays(X_tr, y_tr, w_tr, classes, S=S_tr)
        for vi in val_idx:
            pred = classes[int(np.argmax(_predict_semantic_arrays(fold_head, X[vi], S[vi] if S is not None else None)))]
            if pred == labels[vi]:
                correct += 1
            total += 1
    return round(correct / max(total, 1), 4)


def _infer_seed_delegation(text: str, label: str) -> str:
    low = text.lower()
    if label == "architectural" or any(h in low for h in _DELEGATE_SEED_HINTS):
        return "delegate"
    return "single"


def _load_gold_samples(
    gold_path: Path,
) -> tuple[list[tuple[str, str, float]], list[tuple[str, str, float]]]:
    """Load Teacher-Student gold_training.jsonl with sample weights."""
    cat_samples: list[tuple[str, str, float]] = []
    del_samples: list[tuple[str, str, float]] = []
    if not gold_path.is_file():
        return cat_samples, del_samples
    try:
        for line in gold_path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue
            prompt = str(obj.get("prompt") or "").strip()
            if not prompt or _contains_system_xml(prompt):
                continue
            category = str(obj.get("category") or obj.get("label") or "").strip().lower()
            weight = float(obj.get("weight", 3.0) or 3.0)
            if category in CLASSES:
                cat_samples.append((prompt, category, weight))
            if "should_delegate" in obj:
                del_label = "delegate" if bool(obj["should_delegate"]) else "single"
                del_samples.append((prompt, del_label, weight))
            elif "delegation_target_score" in obj:
                del_label = "delegate" if float(obj["delegation_target_score"]) >= 75 else "single"
                del_samples.append((prompt, del_label, weight))
    except OSError:
        return cat_samples, del_samples
    return cat_samples, del_samples


def _load_outcome_samples(
    outcomes_path: Path,
) -> tuple[list[tuple[str, str, float, dict[str, Any]]], list[tuple[str, str, float, dict[str, Any]]]]:
    """Load RouteLLM closed-loop feedback samples from outcomes.jsonl."""
    cat_samples: list[tuple[str, str, float, dict[str, Any]]] = []
    del_samples: list[tuple[str, str, float, dict[str, Any]]] = []
    if not outcomes_path.is_file():
        return cat_samples, del_samples
    try:
        for line in outcomes_path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue
            prompt = str(obj.get("prompt") or "").strip()
            if not prompt or _contains_system_xml(prompt):
                continue
            weight = 3.0 if obj.get("explicit") else 2.0
            meta = {
                "file_count": int(obj.get("file_count", 0) or 0),
                "retry_count": int(obj.get("retry_count", 0) or 0),
                "tier": str(obj.get("tier") or "medium"),
            }
            cat = str(obj.get("resolved_category") or "").strip().lower()
            if cat in CLASSES:
                cat_samples.append((prompt, cat, weight, meta))
            if obj.get("resolved_delegate") is not None:
                del_label = "delegate" if bool(obj["resolved_delegate"]) else "single"
                del_samples.append((prompt, del_label, weight, meta))
    except OSError:
        return cat_samples, del_samples
    return cat_samples, del_samples


def _clean_user_prompt(raw: str, max_chars: int = 500) -> str | None:
    """Strip system/instruction boilerplate and return clean user prompt or None."""
    text = raw.strip()
    if not text:
        return None
    # Unwrap <USER_REQUEST> if present
    if "<USER_REQUEST>" in text and "</USER_REQUEST>" in text:
        start = text.index("<USER_REQUEST>") + len("<USER_REQUEST>")
        end = text.index("</USER_REQUEST>", start)
        text = text[start:end].strip()
    low = text.lower()
    if any(low.startswith(pref) for pref in _SYSTEM_BOILERPLATE_PREFIXES):
        return None
    if _contains_system_xml(text):
        return None
    # Collapse whitespace
    cleaned = " ".join(text.split())
    if len(cleaned) < 12:
        return None
    if len(cleaned) > max_chars:
        cleaned = cleaned[: max_chars - 3].rstrip() + "..."
    return cleaned


def export_unlabeled_prompts(
    sessions_dir: str | Path | None = None,
    output_path: str | Path | None = None,
    max_prompts: int = 200,
    max_chars_per_prompt: int = 500,
    max_total_bytes: int = 78_000,
) -> dict[str, Any]:
    """Extract clean unique user prompts from Codex sessions for Teacher-Student labeling (<80KB)."""
    resolved_sessions = (
        Path(sessions_dir).expanduser()
        if sessions_dir is not None
        else Path.home() / ".codex" / "sessions"
    )
    resolved_out = (
        Path(output_path).expanduser()
        if output_path is not None
        else get_models_dir() / UNLABELED_PROMPTS_FILENAME
    )
    resolved_out.parent.mkdir(parents=True, exist_ok=True)

    rows: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    sessions_scanned = 0
    total_bytes = 0

    if resolved_sessions.is_dir():
        jsonl_files = sorted(
            resolved_sessions.rglob("*.jsonl"),
            key=lambda p: p.stat().st_mtime if p.exists() else 0.0,
            reverse=True,
        )
        for path in jsonl_files:
            if len(rows) >= max_prompts or total_bytes >= max_total_bytes:
                break
            sessions_scanned += 1
            session_prompts: list[str] = []
            observed_steps = 0
            files_touched: set[str] = set()
            project_hint = ""

            try:
                with path.open("r", encoding="utf-8", errors="replace") as fh:
                    for raw_line in fh:
                        raw_line = raw_line.strip()
                        if not raw_line:
                            continue
                        try:
                            obj = json.loads(raw_line)
                        except json.JSONDecodeError:
                            continue
                        if not isinstance(obj, dict):
                            continue

                        rec_type = str(obj.get("type") or "")
                        payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}

                        if rec_type == "session_meta" and not project_hint:
                            cwd = str(payload.get("cwd") or "")
                            if cwd:
                                project_hint = Path(cwd).name

                        if rec_type in ("response_item", "event_msg") or obj.get("role"):
                            observed_steps += 1

                        # Track touched file paths roughly from tool calls
                        if rec_type == "response_item" and payload.get("type") in ("function_call", "custom_tool_call"):
                            args_str = str(payload.get("arguments") or payload.get("input") or "")
                            for token in args_str.split():
                                if ("/" in token or "\\" in token) and "." in token and len(token) < 120:
                                    files_touched.add(token.strip("\"',{}[]()"))

                        # Extract user message text
                        role = str(obj.get("role") or payload.get("role") or "").lower()
                        candidate_text = ""
                        if rec_type == "event_msg" and payload.get("type") == "user_message":
                            candidate_text = _extract_text(payload.get("message") or payload.get("text"))
                        elif role == "user":
                            candidate_text = _extract_text(
                                obj.get("content") or payload.get("content") or obj.get("prompt")
                            )
                        if candidate_text:
                            cleaned = _clean_user_prompt(candidate_text, max_chars=max_chars_per_prompt)
                            if cleaned:
                                session_prompts.append(cleaned)
            except OSError:
                continue

            for prompt_text in session_prompts:
                if len(rows) >= max_prompts:
                    break
                dedup_key = " ".join(prompt_text.lower().split())[:160]
                if dedup_key in seen_keys:
                    continue
                row = {
                    "id": f"p_{len(rows) + 1:03d}",
                    "prompt": prompt_text,
                    "observed_steps": max(1, observed_steps),
                    "observed_files_touched": len(files_touched),
                    "project_hint": project_hint or "unknown",
                }
                encoded = (json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8")
                if total_bytes + len(encoded) > max_total_bytes:
                    break
                seen_keys.add(dedup_key)
                rows.append(row)
                total_bytes += len(encoded)

    content = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)
    resolved_out.write_text(content, encoding="utf-8", newline="\n")
    actual_bytes = resolved_out.stat().st_size

    return {
        "output_path": str(resolved_out),
        "exported_count": len(rows),
        "total_bytes": actual_bytes,
        "sessions_scanned": sessions_scanned,
    }


def train_decision_model(
    sessions_dir: str | Path | None = None,
    telemetry_path: str | Path | None = None,
    gold_file: str | Path | None = None,
    outcomes_file: str | Path | None = None,
    extra_samples: list[Any] | None = None,
    embedding_model: str = DEFAULT_EMBEDDING_MODEL,
) -> dict[str, Any]:
    """Train ONNX Semantic Router v4 (LogReg + bias + structural features + RouteLLM outcomes) with NB fallback."""
    embedding_model = resolve_embedding_model_name(embedding_model)
    resolved_sessions = (
        Path(sessions_dir).expanduser()
        if sessions_dir is not None
        else Path.home() / ".codex" / "sessions"
    )
    resolved_telemetry = (
        Path(telemetry_path).expanduser()
        if telemetry_path is not None
        else get_telemetry_log_path()
    )
    resolved_gold = (
        Path(gold_file).expanduser()
        if gold_file is not None
        else get_models_dir() / GOLD_TRAINING_FILENAME
    )
    resolved_outcomes = (
        Path(outcomes_file).expanduser()
        if outcomes_file is not None
        else get_outcomes_log_path()
    )

    gold_cat_samples, gold_del_samples = _load_gold_samples(resolved_gold)
    outcome_cat_raw, outcome_del_raw = _load_outcome_samples(resolved_outcomes)
    outcome_cat_samples: list[tuple[str, str, float]] = [(t, c, w) for t, c, w, _ in outcome_cat_raw]
    outcome_del_samples: list[tuple[str, str, float]] = [(t, c, w) for t, c, w, _ in outcome_del_raw]
    has_gold = len(gold_cat_samples) > 0

    if has_gold:
        seed_samples: list[tuple[str, str, float]] = [(t, c, 1.0) for t, c in BUILTIN_SEEDS]
        session_samples: list[tuple[str, str, float]] = []
        telemetry_samples: list[tuple[str, str, float]] = []
    else:
        seed_samples = [(t, c, 1.0) for t, c in BUILTIN_SEEDS]
        session_samples = [(t, c, 1.0) for t, c in _load_session_samples(resolved_sessions)]
        telemetry_samples = [(t, c, 1.0) for t, c in _load_telemetry_samples(resolved_telemetry)]

    parsed_extra: list[tuple[str, str, float]] = [(t, c, 1.5) for t, c in _parse_extra_samples(extra_samples)]
    all_samples = seed_samples + session_samples + telemetry_samples + parsed_extra + gold_cat_samples + outcome_cat_samples

    default_meta: dict[str, Any] = {"file_count": 0, "retry_count": 0, "tier": "medium"}
    all_meta: list[dict[str, Any]] = (
        [default_meta] * (len(seed_samples) + len(session_samples) + len(telemetry_samples) + len(parsed_extra) + len(gold_cat_samples))
        + [m for _, _, _, m in outcome_cat_raw]
    )

    seed_del_samples: list[tuple[str, str, float]] = [
        (t, _infer_seed_delegation(t, c), 0.5 if has_gold else 1.0) for t, c, _ in seed_samples
    ]
    all_del_samples = seed_del_samples + gold_del_samples + outcome_del_samples
    del_meta: list[dict[str, Any]] = (
        [default_meta] * (len(seed_del_samples) + len(gold_del_samples))
        + [m for _, _, _, m in outcome_del_raw]
    )

    trained_at = datetime.now(timezone.utc).isoformat()
    model_path = get_models_dir() / DECISION_MODEL_FILENAME
    model_path.parent.mkdir(parents=True, exist_ok=True)

    all_texts = [t for t, _, _ in all_samples]
    X_all = embed_texts(all_texts, model_name=embedding_model, use_cache=True)

    if X_all is not None:
        import numpy as np

        S_all = np.asarray(
            [
                extract_structural_features(
                    t,
                    file_count=int(m.get("file_count", 0)),
                    retry_count=int(m.get("retry_count", 0)),
                    tier=str(m.get("tier", "medium")),
                )
                for (t, _, _), m in zip(all_samples, all_meta)
            ],
            dtype=np.float32,
        )
        all_labels = [c for _, c, _ in all_samples]
        all_weights = [w for _, _, w in all_samples]
        cat_head = _fit_semantic_arrays(X_all, all_labels, all_weights, classes=CLASSES, S=S_all)

        if len(gold_cat_samples) >= 10:
            gold_start = len(seed_samples) + len(session_samples) + len(telemetry_samples) + len(parsed_extra)
            gold_end = gold_start + len(gold_cat_samples)
            X_cv = X_all[gold_start:gold_end]
            S_cv = S_all[gold_start:gold_end]
            y_cv = [c for _, c, _ in gold_cat_samples]
            w_cv = [1.0 for _ in gold_cat_samples]
            X_aux = X_all[: len(seed_samples)] if seed_samples else None
            S_aux = S_all[: len(seed_samples)] if seed_samples else None
            y_aux = [c for _, c, _ in seed_samples] if seed_samples else None
            w_aux = [1.0 for _ in seed_samples] if seed_samples else None
            cv_accuracy = _evaluate_semantic_cv(
                X_cv,
                y_cv,
                w_cv,
                classes=CLASSES,
                S=S_cv,
                aux_X=X_aux,
                aux_S=S_aux,
                aux_labels=y_aux,
                aux_weights=w_aux,
            )
        else:
            cv_accuracy = _evaluate_semantic_cv(X_all, all_labels, all_weights, classes=CLASSES, S=S_all)

        del_texts = [t for t, _, _ in all_del_samples]
        X_del = embed_texts(del_texts, model_name=embedding_model, use_cache=True)
        delegation_head_payload: dict[str, Any] | None = None
        if X_del is not None and len(all_del_samples) >= 2:
            S_del = np.asarray(
                [
                    extract_structural_features(
                        t,
                        file_count=int(m.get("file_count", 0)),
                        retry_count=int(m.get("retry_count", 0)),
                        tier=str(m.get("tier", "medium")),
                    )
                    for (t, _, _), m in zip(all_del_samples, del_meta)
                ],
                dtype=np.float32,
            )
            del_labels = [c for _, c, _ in all_del_samples]
            del_weights = [w for _, _, w in all_del_samples]
            del_head = _fit_semantic_arrays(X_del, del_labels, del_weights, classes=("delegate", "single"), S=S_del)
            delegation_head_payload = _serialize_semantic_head(del_head)

        algorithm = "semantic_router_onnx"
        accuracy = cv_accuracy
        payload: dict[str, Any] = {
            "version": 4,
            "algorithm": algorithm,
            "embedding_model": embedding_model,
            "trained_at": trained_at,
            "classes": list(CLASSES),
            "semantic_head": _serialize_semantic_head(cat_head),
            "delegation_head": delegation_head_payload,
            "metrics": {
                "samples_total": len(all_samples),
                "from_sessions": len(session_samples),
                "from_telemetry": len(telemetry_samples),
                "from_seeds": len(seed_samples),
                "from_gold": len(gold_cat_samples),
                "from_outcomes": len(outcome_cat_samples),
                "from_extra": len(parsed_extra),
                "struct_feature_dim": STRUCT_FEATURE_DIM,
                "accuracy": accuracy,
                "cv_accuracy": cv_accuracy,
            },
        }
    else:
        fitted = _fit_nb(all_samples, classes=CLASSES)
        cv_accuracy = _evaluate_accuracy(gold_cat_samples if len(gold_cat_samples) >= 10 else all_samples, fitted)
        delegation_model = _fit_nb(all_del_samples, classes=("delegate", "single"))
        algorithm = "multinomial_nb_unigram_bigram"
        accuracy = cv_accuracy
        payload = {
            "version": 2,
            "algorithm": algorithm,
            "trained_at": trained_at,
            "classes": list(CLASSES),
            **fitted,
            "delegation_model": delegation_model,
            "metrics": {
                "samples_total": len(all_samples),
                "from_sessions": len(session_samples),
                "from_telemetry": len(telemetry_samples),
                "from_seeds": len(seed_samples),
                "from_gold": len(gold_cat_samples),
                "from_outcomes": len(outcome_cat_samples),
                "from_extra": len(parsed_extra),
                "accuracy": accuracy,
                "cv_accuracy": cv_accuracy,
            },
        }

    model_path.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
        newline="\n",
    )

    # Warm up once, then measure real single-query CPU inference latency.
    probe_prompts = [
        "sunucuyu başlat",
        "loglara bak",
        "dosyayı bul",
        "meta restore",
        "handoff özeti",
        "yeni endpoint ekle ve test yaz",
        "race condition ve deadlock kök neden analizi",
    ]
    classify_task(probe_prompts[0])
    t0 = time.perf_counter()
    for p in probe_prompts:
        classify_task(p)
    avg_latency_ms = round(((time.perf_counter() - t0) * 1000.0) / len(probe_prompts), 3)

    return {
        "algorithm": algorithm,
        "embedding_model": embedding_model if algorithm == "semantic_router_onnx" else None,
        "samples_total": len(all_samples),
        "from_sessions": len(session_samples),
        "from_telemetry": len(telemetry_samples),
        "from_seeds": len(seed_samples),
        "from_gold": len(gold_cat_samples),
        "from_outcomes": len(outcome_cat_samples),
        "from_extra": len(parsed_extra),
        "accuracy": accuracy,
        "cv_accuracy": cv_accuracy,
        "avg_latency_ms": avg_latency_ms,
        "model_path": str(model_path),
        "trained_at": trained_at,
    }
