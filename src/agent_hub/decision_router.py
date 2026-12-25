"""Zero-token local task classifier, delegation scorer, and model router."""

from __future__ import annotations

import json
import math
import re
import time
from pathlib import Path
from typing import Any

from agent_hub.config import get_models_dir, get_project_roles, normalize_role_matrix

ROUTER_CONFIG_FILENAME = "router_config.json"
DECISION_MODEL_FILENAME = "decision_model.json"

CLASSES: tuple[str, ...] = ("operational", "standard", "architectural")
OPERATIONAL_BLOCKED_DEFAULT: list[str] = ["sol", "terra", "astra", "opus", "o3"]

DEFAULT_ROUTER_CONFIG: dict[str, Any] = {
    "version": 1,
    "delegation_threshold": 75,
    "heavy_model_threshold": 75,
    "tier_models": {
        "light": ["hydrogen", "flash", "flash_lite", "haiku", "gpt-4o-mini"],
        "medium": ["helium", "sonnet", "gpt-4.1", "qwen3-coder"],
        "heavy": ["neon", "carbon", "opus", "o3", "sol", "terra", "astra"],
    },
    "operational_blocked_models": list(OPERATIONAL_BLOCKED_DEFAULT),
}

_TR_FOLD = str.maketrans("çğıöşüÇĞİÖŞÜ", "cgiosuCGIOSU")
_TOKEN_RE = re.compile(r"[a-zA-Z0-9çğıöşüÇĞİÖŞÜ_]+", re.UNICODE)

# Cached trained model keyed by (resolved_path, mtime_ns)
_MODEL_CACHE: dict[str, Any] = {"key": None, "data": None}

# Deterministic keyword/phrase tables for cold-start and safety locks
_OPERATIONAL_PHRASES: tuple[tuple[str, float], ...] = (
    ("sunucuyu baslat", 4.5),
    ("sunucu baslat", 4.2),
    ("start server", 4.0),
    ("run server", 3.6),
    ("dev server", 3.5),
    ("loglara bak", 4.5),
    ("loglari kontrol", 4.0),
    ("check logs", 4.0),
    ("show logs", 3.8),
    ("tail logs", 3.8),
    ("dosyayi bul", 4.5),
    ("dosya bul", 4.2),
    ("find file", 4.0),
    ("locate file", 4.0),
    ("meta restore", 4.8),
    ("restore meta", 4.8),
    ("handoff ozeti", 4.6),
    ("handoff summary", 4.6),
    ("devir notu", 3.8),
    ("git status", 3.8),
    ("git diff", 3.2),
    ("git log", 3.2),
    ("durumu kontrol", 3.5),
    ("check status", 3.5),
    ("restart server", 4.0),
    ("sunucuyu yeniden baslat", 4.2),
    ("portu kontrol", 3.5),
    ("check port", 3.5),
    ("list files", 3.5),
    ("dosyalari listele", 3.5),
    ("env kontrol", 3.2),
    ("health check", 3.6),
    ("paket kur", 3.2),
    ("install package", 3.2),
    ("build al", 3.0),
    ("kisa ozet", 3.4),
    ("dosyayi oku", 3.8),
    ("satir say", 3.5),
    ("temizle", 2.4),
)

_OPERATIONAL_WORDS: dict[str, float] = {
    "log": 1.8,
    "logs": 1.8,
    "loglar": 2.0,
    "loglara": 2.2,
    "sunucu": 2.0,
    "sunucuyu": 2.2,
    "server": 1.8,
    "baslat": 2.2,
    "start": 1.6,
    "restart": 2.0,
    "status": 1.8,
    "durum": 1.6,
    "bul": 1.6,
    "locate": 1.8,
    "meta": 1.9,
    "restore": 2.2,
    "handoff": 2.3,
    "ozet": 1.8,
    "ozeti": 2.1,
    "summary": 1.8,
    "listele": 1.8,
    "ls": 1.8,
    "pwd": 2.0,
    "cat": 1.6,
    "ping": 1.8,
    "port": 1.5,
    "tail": 1.8,
    "grep": 1.4,
}

_ARCHITECTURAL_PHRASES: tuple[tuple[str, float], ...] = (
    ("race condition", 4.8),
    ("memory leak", 4.6),
    ("bellek sizintisi", 4.6),
    ("deadlock", 4.6),
    ("state machine", 4.4),
    ("root cause", 4.2),
    ("kok neden", 4.2),
    ("derin bug", 4.5),
    ("deep bug", 4.5),
    ("mimari tasarim", 4.8),
    ("mimari karar", 4.6),
    ("mimari refactor", 4.6),
    ("architecture design", 4.8),
    ("system architecture", 4.8),
    ("distributed lock", 4.6),
    ("distributed system", 4.5),
    ("event sourcing", 4.4),
    ("data migration", 4.0),
    ("schema migration", 4.0),
    ("breaking change", 3.6),
    ("concurrency bug", 4.6),
    ("thread safety", 4.2),
    ("security audit", 4.0),
    ("guvenlik acigi", 4.0),
    ("performance bottleneck", 4.0),
    ("performans darbogazi", 4.0),
    ("cross cutting", 3.8),
    ("backward compatibility", 3.4),
)

_ARCHITECTURAL_WORDS: dict[str, float] = {
    "mimari": 3.0,
    "mimarisi": 3.0,
    "architecture": 3.0,
    "architectural": 3.2,
    "deadlock": 3.4,
    "concurrency": 2.8,
    "async": 1.4,
    "distributed": 2.8,
    "migration": 2.5,
    "schema": 2.0,
    "consensus": 3.0,
    "idempotent": 2.6,
    "idempotency": 2.6,
    "sharding": 3.0,
    "transaction": 2.1,
    "rollback": 1.8,
    "kernel": 2.6,
    "compiler": 2.6,
    "protocol": 2.2,
    "encryption": 2.5,
    "auth": 1.8,
    "oauth": 2.2,
    "bottleneck": 2.4,
    "profiler": 2.0,
    "leak": 2.2,
    "crash": 1.9,
    "corrupt": 2.4,
    "regression": 2.0,
    "pipeline": 1.7,
    "orchestrator": 2.4,
    "scheduler": 2.1,
}

_STANDARD_PHRASES: tuple[tuple[str, float], ...] = (
    ("unit test", 2.8),
    ("test yaz", 2.8),
    ("bug fix", 2.6),
    ("hata duzelt", 2.6),
    ("endpoint ekle", 2.8),
    ("add endpoint", 2.8),
    ("ozellik ekle", 2.6),
    ("add feature", 2.6),
    ("ui guncelle", 2.5),
    ("update ui", 2.5),
    ("fonksiyon ekle", 2.5),
    ("dokuman guncelle", 2.2),
    ("update docs", 2.2),
    ("pr incele", 2.4),
    ("code review", 2.4),
    ("kod incele", 2.4),
)

_STANDARD_WORDS: dict[str, float] = {
    "ekle": 1.8,
    "add": 1.5,
    "update": 1.5,
    "guncelle": 1.8,
    "fix": 1.6,
    "duzelt": 1.8,
    "test": 1.7,
    "tests": 1.7,
    "endpoint": 1.9,
    "route": 1.6,
    "component": 1.7,
    "bilesen": 1.7,
    "helper": 1.6,
    "util": 1.5,
    "button": 1.5,
    "form": 1.4,
    "modal": 1.5,
    "css": 1.6,
    "style": 1.5,
    "validation": 1.8,
    "parser": 1.8,
    "config": 1.3,
    "doc": 1.5,
    "readme": 1.6,
    "refactor": 1.8,
    "feature": 1.8,
    "ozellik": 1.8,
}

_DELEGATION_PHRASES: tuple[tuple[str, int], ...] = (
    ("genis tarama", 38),
    ("broad scan", 38),
    ("tum repoda", 36),
    ("tum repo", 34),
    ("entire repo", 36),
    ("whole repo", 36),
    ("whole codebase", 36),
    ("tum dosyalar", 32),
    ("tum dosyalari", 34),
    ("all files", 32),
    ("across the codebase", 36),
    ("across all", 32),
    ("cok adimli", 32),
    ("multi step", 30),
    ("multi-step", 30),
    ("paralel", 26),
    ("parallel", 26),
    ("batch", 26),
    ("toplu", 26),
    ("boilerplate", 28),
    ("tara ve", 24),
    ("scan all", 34),
    ("audit all", 34),
    ("every module", 30),
    ("tum moduller", 32),
    ("her modulde", 30),
    ("migrate all", 34),
    ("rename across", 32),
    ("tum referans", 32),
    ("subagent", 30),
    ("alt ajan", 30),
    ("bastan kur", 30),
    ("coklu modul", 34),
    ("multi module", 34),
    ("uctan uca", 32),
    ("end to end", 30),
    ("tum sistem", 34),
    ("tum katman", 34),
    ("katmanli", 26),
    ("yeniden tasarla", 30),
    ("birden fazla", 24),
    ("cross cutting", 32),
)


def _fold_tr(text: str) -> str:
    return text.translate(_TR_FOLD).lower()


def _normalize_text(text: str) -> str:
    return " ".join(_TOKEN_RE.findall(_fold_tr(text)))


def tokenize(text: str) -> list[str]:
    """Extract normalized unigram and bigram features for NB classification."""
    raw = _fold_tr(text or "")
    words = [w for w in _TOKEN_RE.findall(raw) if len(w) > 1 or w.isdigit()]
    if not words:
        return []
    feats = list(words)
    for i in range(len(words) - 1):
        feats.append(f"{words[i]}_{words[i + 1]}")
    return feats


def get_router_config_path() -> Path:
    return get_models_dir() / ROUTER_CONFIG_FILENAME


def get_decision_model_path() -> Path:
    return get_models_dir() / DECISION_MODEL_FILENAME


def _clamp_int(value: Any, default: int, lo: int = 0, hi: int = 100) -> int:
    try:
        parsed = int(round(float(value)))
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, parsed))


def _merge_router_config(raw: dict[str, Any] | None) -> dict[str, Any]:
    src = raw if isinstance(raw, dict) else {}
    tier_models_default = DEFAULT_ROUTER_CONFIG["tier_models"]
    raw_tiers = src.get("tier_models") if isinstance(src.get("tier_models"), dict) else {}
    merged_tiers: dict[str, list[str]] = {}
    for tier, default_list in tier_models_default.items():
        candidate = raw_tiers.get(tier)
        if isinstance(candidate, list) and candidate:
            merged_tiers[tier] = [str(m).strip() for m in candidate if str(m).strip()]
        else:
            merged_tiers[tier] = list(default_list)

    raw_blocked = src.get("operational_blocked_models")
    if isinstance(raw_blocked, list):
        blocked = [str(m).strip() for m in raw_blocked if str(m).strip()]
    else:
        blocked = list(OPERATIONAL_BLOCKED_DEFAULT)

    return {
        "version": 1,
        "delegation_threshold": _clamp_int(
            src.get("delegation_threshold"),
            DEFAULT_ROUTER_CONFIG["delegation_threshold"],
        ),
        "heavy_model_threshold": _clamp_int(
            src.get("heavy_model_threshold"),
            DEFAULT_ROUTER_CONFIG["heavy_model_threshold"],
        ),
        "tier_models": merged_tiers,
        "operational_blocked_models": blocked,
    }


def load_router_config() -> dict[str, Any]:
    """Load router_config.json from models dir, falling back to defaults."""
    path = get_router_config_path()
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return _merge_router_config(data)
        except (OSError, ValueError, TypeError):
            pass
    return _merge_router_config(None)


def save_router_config(cfg: dict[str, Any]) -> dict[str, Any]:
    """Persist validated router configuration to models/router_config.json."""
    merged = _merge_router_config(cfg)
    path = get_router_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(merged, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return merged


STRUCT_FEATURE_DIM = 8
STRUCT_FEATURE_SCALE = 0.35
_PATH_RE = re.compile(r"(?:[A-Za-z]:[\\/][^\s\"'`]+|[.\w-]+(?:[\\/][.\w-]+)+|\b[\w-]+\.(?:py|mjs|js|ts|tsx|cs|json|md|toml|yaml|yml)\b)")
_ERROR_SIGNAL_RE = re.compile(
    r"\b(?:error|exception|traceback|failed|failure|crash|bug|deadlock|race condition|hata|çökme|kırık)\b",
    re.I,
)
_MULTI_STEP_RE = re.compile(
    r"(?:\b(?:and then|after that|step \d|first.*then|sonra|ardından|hem\s+.+\s+hem)\b|\n\s*(?:\d+\.|[-*])\s+)",
    re.I | re.S,
)


def extract_structural_features(
    text: str,
    file_count: int = 0,
    retry_count: int = 0,
    tier: str = "medium",
) -> list[float]:
    """Extract 8 bounded [0, 1] structural task signals for the hybrid router head."""
    raw = text or ""
    path_hits = len(_PATH_RE.findall(raw))
    eff_files = max(0, int(file_count or 0), path_hits)
    eff_retries = max(0, int(retry_count or 0))
    tier_val = {"small": 0.0, "medium": 0.5, "large": 1.0}.get(str(tier or "medium").lower(), 0.5)
    return [
        min(math.log1p(len(raw)) / 7.0, 1.0),
        min(len(raw.split()) / 60.0, 1.0),
        min(path_hits / 5.0, 1.0),
        min(eff_files / 15.0, 1.0),
        min(eff_retries / 5.0, 1.0),
        1.0 if ("```" in raw or _ERROR_SIGNAL_RE.search(raw)) else 0.0,
        1.0 if _MULTI_STEP_RE.search(raw) else 0.0,
        tier_val,
    ]


def _decode_semantic_head(raw_head: dict[str, Any]) -> dict[str, Any] | None:
    try:
        import numpy as np
        from agent_hub.semantic_embedder import decode_matrix_b64

        centroids = decode_matrix_b64(raw_head["centroids"])
        head_type = str(raw_head.get("head_type") or "ridge_hybrid")
        default_temp = 1.0 if head_type == "logreg_hybrid" else 0.15
        return {
            "classes": list(raw_head["classes"]),
            "W": decode_matrix_b64(raw_head["W"]),
            "b": np.asarray(raw_head["b"], dtype=np.float32),
            "centroids": centroids,
            "exemplar_X": decode_matrix_b64(raw_head["exemplar_X"]),
            "exemplar_y": np.asarray(raw_head["exemplar_y"], dtype=np.int64),
            "exemplar_w": np.asarray(raw_head["exemplar_w"], dtype=np.float32),
            "k": int(raw_head.get("k", 7)),
            "knn_temp": float(raw_head.get("knn_temp", 0.05)),
            "centroid_temp": float(raw_head.get("centroid_temp", 0.07)),
            "blend": list(raw_head.get("blend", [0.55, 0.35, 0.10])),
            "emb_dim": int(raw_head.get("emb_dim", centroids.shape[1])),
            "struct_dim": int(raw_head.get("struct_dim", 0)),
            "struct_scale": float(raw_head.get("struct_scale", STRUCT_FEATURE_SCALE)),
            "logit_temp": float(raw_head.get("logit_temp", default_temp)),
            "head_type": head_type,
        }
    except Exception:
        return None


def _load_trained_model() -> dict[str, Any] | None:
    path = get_decision_model_path()
    if not path.is_file():
        _MODEL_CACHE["key"] = None
        _MODEL_CACHE["data"] = None
        return None
    try:
        stat = path.stat()
        key = (str(path.resolve()), stat.st_mtime_ns, stat.st_size)
        if _MODEL_CACHE["key"] == key and _MODEL_CACHE["data"] is not None:
            return _MODEL_CACHE["data"]
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
        algo = str(data.get("algorithm") or "")
        if algo == "semantic_router_onnx" and isinstance(data.get("semantic_head"), dict):
            decoded_cat = _decode_semantic_head(data["semantic_head"])
            if decoded_cat is not None:
                decoded_del = (
                    _decode_semantic_head(data["delegation_head"])
                    if isinstance(data.get("delegation_head"), dict)
                    else None
                )
                data["_decoded_semantic_head"] = decoded_cat
                data["_decoded_delegation_head"] = decoded_del
                _MODEL_CACHE["key"] = key
                _MODEL_CACHE["data"] = data
                return data
            return None
        if (
            algo.startswith("multinomial_nb")
            and isinstance(data.get("log_priors"), dict)
            and isinstance(data.get("log_likelihoods"), dict)
        ):
            _MODEL_CACHE["key"] = key
            _MODEL_CACHE["data"] = data
            return data
    except (OSError, ValueError, TypeError):
        return None
    return None


def _softmax_probs(scores: dict[str, float]) -> dict[str, float]:
    max_s = max(scores.values())
    exps = {k: math.exp(max(-60.0, min(0.0, v - max_s))) for k, v in scores.items()}
    total = sum(exps.values()) or 1.0
    return {k: v / total for k, v in exps.items()}


def _to_percent_dict(probs: dict[str, float]) -> dict[str, int]:
    """Convert unit probabilities to integer percentages summing to 100."""
    raw = {c: max(0.0, probs.get(c, 0.0)) * 100.0 for c in CLASSES}
    floored = {c: int(math.floor(raw[c])) for c in CLASSES}
    remainder = 100 - sum(floored.values())
    order = sorted(CLASSES, key=lambda c: raw[c] - floored[c], reverse=True)
    for i in range(max(0, remainder)):
        floored[order[i % len(CLASSES)]] += 1
    return floored


def _score_cold_start(norm_text: str, words: list[str]) -> tuple[dict[str, float], float, float]:
    """Return (raw_scores, operational_guard_strength, architectural_signal_strength)."""
    scores: dict[str, float] = {
        "operational": 0.4,
        "standard": 1.2,
        "architectural": 0.3,
    }
    op_guard = 0.0
    arch_signal = 0.0

    for phrase, weight in _OPERATIONAL_PHRASES:
        if phrase in norm_text:
            scores["operational"] += weight
            op_guard += weight

    for phrase, weight in _ARCHITECTURAL_PHRASES:
        if phrase in norm_text:
            scores["architectural"] += weight
            arch_signal += weight

    for phrase, weight in _STANDARD_PHRASES:
        if phrase in norm_text:
            scores["standard"] += weight

    seen: set[str] = set()
    for w in words:
        if w in seen:
            continue
        seen.add(w)
        if w in _OPERATIONAL_WORDS:
            scores["operational"] += _OPERATIONAL_WORDS[w]
            op_guard += _OPERATIONAL_WORDS[w] * 0.65
        if w in _ARCHITECTURAL_WORDS:
            scores["architectural"] += _ARCHITECTURAL_WORDS[w]
            arch_signal += _ARCHITECTURAL_WORDS[w] * 0.8
        if w in _STANDARD_WORDS:
            scores["standard"] += _STANDARD_WORDS[w]

    # Very short prompts without architectural hints lean slightly operational/standard.
    if len(words) <= 5 and arch_signal == 0.0 and op_guard > 0.0:
        scores["operational"] += 1.5

    return scores, op_guard, arch_signal


def _predict_semantic_head(
    head: dict[str, Any],
    q_vec: Any,
    struct_vec: list[float] | None = None,
) -> dict[str, float]:
    import numpy as np

    classes: list[str] = head["classes"]
    c = len(classes)

    struct_dim = int(head.get("struct_dim", 0) or 0)
    if struct_dim > 0 and struct_vec is not None and len(struct_vec) == struct_dim:
        s_arr = np.asarray(struct_vec, dtype=np.float32) * float(head.get("struct_scale", STRUCT_FEATURE_SCALE))
        lin_vec = np.concatenate([q_vec, s_arr])
    elif struct_dim > 0 and head["W"].shape[0] == q_vec.shape[0] + struct_dim:
        lin_vec = np.concatenate([q_vec, np.zeros((struct_dim,), dtype=np.float32)])
    else:
        lin_vec = q_vec

    logit_temp = max(float(head.get("logit_temp", 0.15)), 1e-4)
    logits = (lin_vec @ head["W"] + head["b"]) / logit_temp
    logits = logits - float(np.max(logits))
    exp_l = np.exp(np.clip(logits, -50.0, 0.0))
    log_probs = exp_l / max(float(np.sum(exp_l)), 1e-12)

    sims = head["exemplar_X"] @ q_vec
    k = min(int(head["k"]), sims.shape[0])
    top_idx = np.argpartition(sims, -k)[-k:] if k < sims.shape[0] else np.arange(sims.shape[0])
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

    cen_sims = (head["centroids"] @ q_vec) / max(float(head["centroid_temp"]), 1e-4)
    cen_sims = cen_sims - float(np.max(cen_sims))
    exp_c = np.exp(np.clip(cen_sims, -50.0, 0.0))
    cen_probs = exp_c / max(float(np.sum(exp_c)), 1e-12)

    w_log, w_knn, w_cen = head["blend"]
    probs = w_log * log_probs + w_knn * knn_probs + w_cen * cen_probs
    total = float(np.sum(probs))
    probs = probs / total if total > 1e-12 else np.full((c,), 1.0 / c, dtype=np.float32)
    return {cls: float(probs[i]) for i, cls in enumerate(classes)}


def _predict_semantic(
    model: dict[str, Any],
    text: str,
    file_count: int = 0,
    retry_count: int = 0,
    tier: str = "medium",
) -> tuple[dict[str, float] | None, float | None]:
    """Run single ONNX embedding forward pass and return (class_probs, delegate_prob)."""
    from agent_hub.semantic_embedder import DEFAULT_EMBEDDING_MODEL, embed_query

    cat_head = model.get("_decoded_semantic_head")
    if not isinstance(cat_head, dict):
        return None, None
    model_name = str(model.get("embedding_model") or DEFAULT_EMBEDDING_MODEL)
    q_vec = embed_query(text, model_name=model_name, use_cache=False)
    if q_vec is None:
        return None, None

    expected_dim = int(cat_head.get("emb_dim", cat_head["centroids"].shape[1]))
    if q_vec.shape[0] != expected_dim:
        return None, None

    struct_vec = extract_structural_features(text, file_count=file_count, retry_count=retry_count, tier=tier)
    cat_probs = _predict_semantic_head(cat_head, q_vec, struct_vec=struct_vec)
    del_prob: float | None = None
    del_head = model.get("_decoded_delegation_head")
    if isinstance(del_head, dict):
        d_probs = _predict_semantic_head(del_head, q_vec, struct_vec=struct_vec)
        del_prob = float(d_probs.get("delegate", 0.5))
    return cat_probs, del_prob


def _predict_nb(model: dict[str, Any], features: list[str]) -> dict[str, float]:
    log_priors: dict[str, float] = model["log_priors"]
    log_likelihoods: dict[str, dict[str, float]] = model["log_likelihoods"]
    default_ll: dict[str, float] = model.get("default_log_likelihood", {})

    scores: dict[str, float] = {}
    for cls in CLASSES:
        total = float(log_priors.get(cls, math.log(1.0 / len(CLASSES))))
        cls_ll = log_likelihoods.get(cls, {})
        fallback = float(default_ll.get(cls, -8.5))
        for feat in features:
            total += float(cls_ll.get(feat, fallback))
        scores[cls] = total
    return _softmax_probs(scores)


def _predict_delegation_nb(model: dict[str, Any] | None, features: list[str]) -> float | None:
    """Return learned delegation probability (0..1) if delegation_model is present."""
    if not model or not features:
        return None
    d_model = model.get("delegation_model")
    if not isinstance(d_model, dict):
        return None
    log_priors = d_model.get("log_priors") or {}
    log_likelihoods = d_model.get("log_likelihoods") or {}
    default_ll = d_model.get("default_log_likelihood") or {}
    if "delegate" not in log_priors or "single" not in log_priors:
        return None
    scores: dict[str, float] = {}
    for cls in ("delegate", "single"):
        total = float(log_priors.get(cls, -0.693))
        cls_ll = log_likelihoods.get(cls) or {}
        fallback = float(default_ll.get(cls, -8.5))
        for feat in features:
            total += float(cls_ll.get(feat, fallback))
        scores[cls] = total
    probs = _softmax_probs(scores)
    return probs.get("delegate")


def _compute_delegation_score(
    norm_text: str,
    word_count: int,
    path_count: int,
    file_count: int,
    task_type: str,
    learned_delegate_prob: float | None = None,
) -> int:
    score = 12
    matched_delegation = False
    for phrase, pts in _DELEGATION_PHRASES:
        if phrase in norm_text:
            score += pts
            matched_delegation = True

    if file_count >= 50:
        score += 58
    elif file_count >= 15:
        score += 48
    elif file_count >= 10:
        score += 40
    elif file_count >= 5:
        score += 24
    elif file_count >= 2:
        score += 10

    if path_count >= 8:
        score += 36
    elif path_count >= 4:
        score += 24
    elif path_count >= 2:
        score += 12

    # Multi-step connectors ("sonra", "ardindan", "ayrica", "1.", "2.", "3.")
    step_markers = sum(
        1 for marker in (" sonra ", " ardindan ", " ayrica ", " then ", " also ", " finally ")
        if marker in f" {norm_text} "
    )
    if step_markers >= 2:
        score += 24
    elif step_markers == 1:
        score += 10

    if word_count >= 35:
        score += 14
    elif word_count >= 20:
        score += 8

    # Blend learned Teacher-Student delegation probability when available
    if learned_delegate_prob is not None:
        learned_score = int(round(learned_delegate_prob * 100.0))
        score = int(round(0.70 * score + 0.30 * learned_score))

    # Calibrated guardrails:
    # - Simple single-file/non-architectural tasks stay < 45%
    if (
        task_type != "architectural"
        and not matched_delegation
        and file_count <= 1
        and path_count <= 1
        and step_markers == 0
    ):
        score = min(score, 40)

    if task_type == "operational" and not matched_delegation and file_count < 10 and path_count < 4:
        score = min(score, 38)

    # - Multi-file or multi-module architectural tasks reliably trigger delegation (>= 78%)
    if task_type == "architectural":
        if file_count >= 10 or path_count >= 4 or (matched_delegation and (file_count >= 3 or step_markers >= 1)):
            score = max(score, 82)
        elif file_count >= 5 or path_count >= 2 or matched_delegation or step_markers >= 1:
            score = max(score, 78)
        else:
            score = max(score, 58)

    return max(0, min(100, int(score)))


def _compute_complexity_score(
    task_type: str,
    probs: dict[str, float],
    delegation_score: int,
    arch_signal: float,
    file_count: int,
    word_count: int,
    heavy_threshold: int,
) -> int:
    base = (
        probs.get("operational", 0.0) * 18.0
        + probs.get("standard", 0.0) * 52.0
        + probs.get("architectural", 0.0) * 88.0
    )
    bonus = 0.0
    if arch_signal >= 4.0:
        bonus += 14.0
    elif arch_signal >= 2.5:
        bonus += 8.0
    if file_count >= 20:
        bonus += 10.0
    elif file_count >= 10:
        bonus += 6.0
    if word_count >= 30:
        bonus += 6.0
    if delegation_score >= 75:
        bonus += 8.0

    score = int(round(base + bonus))
    if task_type == "operational" and arch_signal < 3.0 and file_count < 10:
        score = min(score, 35)
    elif task_type == "architectural":
        score = max(score, heavy_threshold)
    return max(0, min(100, score))


def _evaluate_expert_escalation(
    retry_count: int,
    is_critical_review: bool,
    platform: str,
    role_matrix: dict[str, dict[str, str]],
) -> dict[str, Any]:
    """Compute 2-stage Expert escalation policy from retry count and review flag."""
    effective_retries = max(0, int(retry_count or 0))
    critical = bool(is_critical_review)
    plat_key = (platform or "codex").strip().lower()
    plat_roles = role_matrix.get(plat_key) or role_matrix.get("codex") or {}

    if effective_retries >= 5:
        stage = 2
        mode = "surgical_edit"
        invoke_expert = True
        allowed_scope = "single_blocking_point"
        recommended_role = "expert"
    elif effective_retries >= 2 or critical:
        stage = 1
        mode = "read_only_diagnosis"
        invoke_expert = True
        allowed_scope = "diagnosis_and_prescription_only"
        recommended_role = "expert"
    else:
        stage = 0
        mode = "worker_only"
        invoke_expert = False
        allowed_scope = "normal_execution"
        recommended_role = "worker"

    return {
        "stage": stage,
        "mode": mode,
        "invoke_expert": invoke_expert,
        "allowed_scope": allowed_scope,
        "recommended_role": recommended_role,
        "recommended_model": plat_roles.get(recommended_role, ""),
        "platform": plat_key,
        "retry_count": effective_retries,
        "is_critical_review": critical,
    }


def classify_task(
    prompt: str,
    target_paths: list[str] | None = None,
    file_count: int = 0,
    retry_count: int = 0,
    platform: str = "codex",
    project_roles: dict[str, Any] | None = None,
    is_critical_review: bool = False,
) -> dict[str, Any]:
    """Classify a task locally with zero API calls in <30ms."""
    cfg = load_router_config()
    trained_model = _load_trained_model()
    if (
        trained_model is not None
        and trained_model.get("algorithm") == "semantic_router_onnx"
    ):
        from agent_hub.semantic_embedder import DEFAULT_EMBEDDING_MODEL, get_embedder

        get_embedder(str(trained_model.get("embedding_model") or DEFAULT_EMBEDDING_MODEL))

    started = time.perf_counter()
    text = prompt or ""
    norm_text = _normalize_text(text)
    words = norm_text.split() if norm_text else []
    features = tokenize(text)
    paths = [p for p in (target_paths or []) if p]
    effective_file_count = max(int(file_count or 0), len(paths))

    rule_scores, op_guard, arch_signal = _score_cold_start(norm_text, words)
    rule_probs = _softmax_probs(rule_scores)

    learned_delegate_prob: float | None = None

    if (
        trained_model is not None
        and trained_model.get("algorithm") == "semantic_router_onnx"
        and text.strip()
    ):
        sem_probs, sem_del_prob = _predict_semantic(
            trained_model,
            text,
            file_count=effective_file_count,
            retry_count=retry_count,
            tier="medium",
        )
        if sem_probs is not None:
            model_source = "trained"
            learned_delegate_prob = sem_del_prob
            probs = {
                c: 0.85 * sem_probs.get(c, 0.0) + 0.15 * rule_probs.get(c, 0.0)
                for c in CLASSES
            }
            if op_guard >= 3.5 and arch_signal < 3.0 and effective_file_count < 10:
                probs["operational"] = max(probs["operational"], 0.72)
                probs["architectural"] = min(probs["architectural"], 0.08)
                norm_sum = sum(probs.values()) or 1.0
                probs = {c: v / norm_sum for c, v in probs.items()}
            elif arch_signal >= 4.0 and op_guard < 3.5:
                probs["architectural"] = max(probs["architectural"], 0.68)
                norm_sum = sum(probs.values()) or 1.0
                probs = {c: v / norm_sum for c, v in probs.items()}
        else:
            model_source = "cold_start"
            probs = rule_probs
    elif trained_model is not None and features:
        nb_probs = _predict_nb(trained_model, features)
        model_source = "trained"
        learned_delegate_prob = _predict_delegation_nb(trained_model, features)
        # Blend NB probability with lightweight operational/architectural safety priors.
        probs = {
            c: 0.72 * nb_probs.get(c, 0.0) + 0.28 * rule_probs.get(c, 0.0)
            for c in CLASSES
        }
        # Operational protection lock: prevent heavy models on clear operational tasks.
        if op_guard >= 3.5 and arch_signal < 3.0 and effective_file_count < 10:
            probs["operational"] = max(probs["operational"], 0.72)
            probs["architectural"] = min(probs["architectural"], 0.08)
            norm_sum = sum(probs.values()) or 1.0
            probs = {c: v / norm_sum for c, v in probs.items()}
        elif arch_signal >= 4.0 and op_guard < 3.5:
            probs["architectural"] = max(probs["architectural"], 0.68)
            norm_sum = sum(probs.values()) or 1.0
            probs = {c: v / norm_sum for c, v in probs.items()}
    else:
        model_source = "cold_start"
        probs = rule_probs

    task_type = max(CLASSES, key=lambda c: probs.get(c, 0.0))

    delegation_score = _compute_delegation_score(
        norm_text=norm_text,
        word_count=len(words),
        path_count=len(paths),
        file_count=effective_file_count,
        task_type=task_type,
        learned_delegate_prob=learned_delegate_prob,
    )
    delegation_threshold = int(cfg["delegation_threshold"])
    heavy_threshold = int(cfg["heavy_model_threshold"])
    should_delegate = delegation_score >= delegation_threshold

    complexity_score = _compute_complexity_score(
        task_type=task_type,
        probs=probs,
        delegation_score=delegation_score,
        arch_signal=arch_signal,
        file_count=effective_file_count,
        word_count=len(words),
        heavy_threshold=heavy_threshold,
    )

    if task_type == "operational" and complexity_score < 50:
        recommended_tier = "light"
    elif task_type == "architectural" or complexity_score >= heavy_threshold:
        recommended_tier = "heavy"
    else:
        recommended_tier = "medium"

    tier_models: dict[str, list[str]] = cfg["tier_models"]
    recommended_models = list(tier_models.get(recommended_tier, tier_models["medium"]))

    if task_type == "operational" or recommended_tier == "light":
        blocked_models = list(cfg["operational_blocked_models"])
    else:
        blocked_models = []

    handoff_plan: dict[str, Any] | None = None
    if should_delegate:
        handoff_plan = {
            "mode": "parallel_subagents" if effective_file_count >= 10 or len(paths) >= 4 else "single_subagent",
            "recommended_tier": recommended_tier,
            "recommended_models": recommended_models[:3],
            "file_count": effective_file_count,
            "target_paths": paths[:10],
            "steps": [
                "Partition scope into independent, stateless briefs (<=15 lines each).",
                "Require summary-only results (changed files + verification outcome).",
                "Run final integration verification in the primary agent.",
            ],
        }

    role_matrix = (
        normalize_role_matrix(project_roles)
        if project_roles is not None
        else get_project_roles()
    )
    expert_escalation = _evaluate_expert_escalation(
        retry_count=retry_count,
        is_critical_review=is_critical_review,
        platform=platform,
        role_matrix=role_matrix,
    )

    latency_ms = round((time.perf_counter() - started) * 1000.0, 3)

    return {
        "task_type": task_type,
        "delegation_score": delegation_score,
        "should_delegate": should_delegate,
        "complexity_score": complexity_score,
        "recommended_tier": recommended_tier,
        "recommended_models": recommended_models,
        "blocked_models": blocked_models,
        "probabilities": _to_percent_dict(probs),
        "handoff_plan": handoff_plan,
        "role_matrix": role_matrix,
        "expert_escalation": expert_escalation,
        "latency_ms": latency_ms,
        "model_source": model_source,
    }
