"""Local Multinomial Naive Bayes trainer for agent-hub decision router."""

from __future__ import annotations

import json
import math
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agent_hub.config import get_models_dir, get_telemetry_log_path
from agent_hub.decision_router import (
    CLASSES,
    DECISION_MODEL_FILENAME,
    classify_task,
    tokenize,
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


def _fit_nb(samples: list[tuple[str, str]], alpha: float = 1.0) -> dict[str, Any]:
    class_doc_counts: Counter[str] = Counter()
    class_token_counts: dict[str, Counter[str]] = {c: Counter() for c in CLASSES}
    class_total_tokens: Counter[str] = Counter()
    vocab: set[str] = set()

    for text, label in samples:
        if label not in CLASSES:
            continue
        feats = tokenize(text)
        class_doc_counts[label] += 1
        for feat in feats:
            class_token_counts[label][feat] += 1
            class_total_tokens[label] += 1
            vocab.add(feat)

    total_docs = sum(class_doc_counts.values()) or 1
    vocab_size = max(len(vocab), 1)
    log_priors: dict[str, float] = {}
    log_likelihoods: dict[str, dict[str, float]] = {}
    default_ll: dict[str, float] = {}

    for cls in CLASSES:
        log_priors[cls] = round(
            math.log((class_doc_counts[cls] + alpha) / (total_docs + alpha * len(CLASSES))),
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
        "class_counts": {c: int(class_doc_counts[c]) for c in CLASSES},
        "total_docs": total_docs,
        "alpha": alpha,
    }


def _predict_fit(model: dict[str, Any], text: str) -> str:
    feats = tokenize(text)
    log_priors = model["log_priors"]
    log_likelihoods = model["log_likelihoods"]
    default_ll = model["default_log_likelihood"]
    best_cls = CLASSES[0]
    best_score = -math.inf
    for cls in CLASSES:
        score = float(log_priors.get(cls, -1.1))
        cls_ll = log_likelihoods.get(cls, {})
        fallback = float(default_ll.get(cls, -8.5))
        for feat in feats:
            score += float(cls_ll.get(feat, fallback))
        if score > best_score:
            best_score = score
            best_cls = cls
    return best_cls


def _evaluate_accuracy(samples: list[tuple[str, str]], model: dict[str, Any]) -> float:
    """Compute deterministic 5-fold CV accuracy when feasible, else train accuracy."""
    if len(samples) < 10:
        correct = sum(1 for text, label in samples if _predict_fit(model, text) == label)
        return round(correct / max(len(samples), 1), 4)

    by_class: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for item in samples:
        by_class[item[1]].append(item)

    folds: list[list[tuple[str, str]]] = [[] for _ in range(5)]
    for cls in CLASSES:
        for idx, item in enumerate(by_class[cls]):
            folds[idx % 5].append(item)

    correct = 0
    total = 0
    for fold_idx in range(5):
        val_set = folds[fold_idx]
        if not val_set:
            continue
        train_set: list[tuple[str, str]] = []
        for other_idx in range(5):
            if other_idx != fold_idx:
                train_set.extend(folds[other_idx])
        fold_model = _fit_nb(train_set)
        for text, label in val_set:
            if _predict_fit(fold_model, text) == label:
                correct += 1
            total += 1
    return round(correct / max(total, 1), 4)


def train_decision_model(
    sessions_dir: str | Path | None = None,
    telemetry_path: str | Path | None = None,
    extra_samples: list[Any] | None = None,
) -> dict[str, Any]:
    """Train Multinomial Naive Bayes decision model and save it to models/."""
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

    seed_samples = list(BUILTIN_SEEDS)
    session_samples = _load_session_samples(resolved_sessions)
    telemetry_samples = _load_telemetry_samples(resolved_telemetry)
    parsed_extra = _parse_extra_samples(extra_samples)

    all_samples = seed_samples + session_samples + telemetry_samples + parsed_extra
    fitted = _fit_nb(all_samples)
    accuracy = _evaluate_accuracy(all_samples, fitted)
    trained_at = datetime.now(timezone.utc).isoformat()

    model_path = get_models_dir() / DECISION_MODEL_FILENAME
    model_path.parent.mkdir(parents=True, exist_ok=True)

    payload: dict[str, Any] = {
        "version": 1,
        "algorithm": "multinomial_nb",
        "trained_at": trained_at,
        "classes": list(CLASSES),
        **fitted,
        "metrics": {
            "samples_total": len(all_samples),
            "from_sessions": len(session_samples),
            "from_telemetry": len(telemetry_samples),
            "from_seeds": len(seed_samples),
            "from_extra": len(parsed_extra),
            "accuracy": accuracy,
        },
    }
    model_path.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
        newline="\n",
    )

    # Measure real inference latency against the freshly saved model.
    probe_prompts = [
        "sunucuyu başlat",
        "loglara bak",
        "dosyayı bul",
        "meta restore",
        "handoff özeti",
        "yeni endpoint ekle ve test yaz",
        "race condition ve deadlock kök neden analizi",
    ]
    t0 = time.perf_counter()
    for p in probe_prompts:
        classify_task(p)
    avg_latency_ms = round(((time.perf_counter() - t0) * 1000.0) / len(probe_prompts), 3)

    return {
        "samples_total": len(all_samples),
        "from_sessions": len(session_samples),
        "from_telemetry": len(telemetry_samples),
        "from_seeds": len(seed_samples),
        "from_extra": len(parsed_extra),
        "accuracy": accuracy,
        "avg_latency_ms": avg_latency_ms,
        "model_path": str(model_path),
        "trained_at": trained_at,
    }
