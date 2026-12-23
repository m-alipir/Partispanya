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
    "# agents.md",
    "# global antigravity",
    "you are ",
    "act as ",
    "<user_rules>",
    "<identity>",
)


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
            if not prompt:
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
    if "<environment_context>" in low or "# agents.md instructions" in low:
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
    extra_samples: list[Any] | None = None,
) -> dict[str, Any]:
    """Train weighted unigram+bigram Multinomial NB decision + delegation models."""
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

    seed_samples: list[tuple[str, str, float]] = [(t, c, 1.0) for t, c in BUILTIN_SEEDS]
    session_samples: list[tuple[str, str, float]] = [(t, c, 1.0) for t, c in _load_session_samples(resolved_sessions)]
    telemetry_samples: list[tuple[str, str, float]] = [(t, c, 1.0) for t, c in _load_telemetry_samples(resolved_telemetry)]
    parsed_extra: list[tuple[str, str, float]] = [(t, c, 1.5) for t, c in _parse_extra_samples(extra_samples)]
    gold_cat_samples, gold_del_samples = _load_gold_samples(resolved_gold)

    all_samples = seed_samples + session_samples + telemetry_samples + parsed_extra + gold_cat_samples
    fitted = _fit_nb(all_samples, classes=CLASSES)
    accuracy = _evaluate_accuracy(all_samples, fitted)

    # Train binary delegation classifier from seeds + gold labels
    seed_del_samples: list[tuple[str, str, float]] = [
        (t, _infer_seed_delegation(t, c), 1.0) for t, c, _ in seed_samples
    ]
    all_del_samples = seed_del_samples + gold_del_samples
    delegation_model = _fit_nb(all_del_samples, classes=("delegate", "single"))

    trained_at = datetime.now(timezone.utc).isoformat()
    model_path = get_models_dir() / DECISION_MODEL_FILENAME
    model_path.parent.mkdir(parents=True, exist_ok=True)

    payload: dict[str, Any] = {
        "version": 2,
        "algorithm": "multinomial_nb_unigram_bigram",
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
        "from_gold": len(gold_cat_samples),
        "from_extra": len(parsed_extra),
        "accuracy": accuracy,
        "avg_latency_ms": avg_latency_ms,
        "model_path": str(model_path),
        "trained_at": trained_at,
    }
