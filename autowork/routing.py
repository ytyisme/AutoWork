"""按可编辑的适配度、复杂度和偏好打分。理由必须能在界面上看到。"""

from __future__ import annotations

from autowork.config import COMPLEXITIES, KINDS, PROVIDERS


def route(spec: dict, profiles: list[dict], settings: dict, discoveries: dict[str, dict]) -> dict:
    weights = _weights(settings)
    ranked: list[dict] = []
    for profile in profiles:
        if not profile.get("enabled"):
            continue
        provider = profile["provider"]
        suit = int(profile["suitability"].get(spec["kind"], 0))
        comp = int(profile["complexity"].get(spec["complexity"], 0))
        pref = int(profile["preference"])
        score = (
            suit * weights["suitability"]
            + comp * weights["complexity"]
            + pref * weights["preference"]
        )
        reasons = [
            f"档案「{profile['label']}」",
            f"适配度「{spec['kind']}」={suit}",
            f"复杂度「{spec['complexity']}」={comp}",
            f"偏好={pref}",
            f"权重 适配度 {weights['suitability']:.2f} / 复杂度 {weights['complexity']:.2f} / 偏好 {weights['preference']:.2f}",
        ]
        discovery = discoveries.get(provider) or {}
        if provider != "fixture" and discovery.get("state") != "ready":
            score -= 100
            reasons.append("本机没有可用可执行文件，已大幅降权")
        if provider == "fixture":
            reasons.append("夹具只用于本地测试")
        ranked.append(
            {
                "profile_id": profile["id"],
                "provider": provider,
                "label": profile["label"],
                "model": profile.get("model") or "",
                "score": round(score, 2),
                "reasons": reasons,
            }
        )
    ranked.sort(key=lambda item: (-item["score"], item["provider"]))
    override = spec.get("provider") or ""
    if override:
        if override not in PROVIDERS:
            raise ValueError("供应商无效")
        chosen = next((item for item in ranked if item["provider"] == override), None)
        if chosen is None:
            profile = next((item for item in profiles if item["provider"] == override), None)
            chosen = {
                "profile_id": profile["id"] if profile else "",
                "provider": override,
                "label": profile["label"] if profile else override,
                "model": (profile or {}).get("model") or "",
                "score": None,
                "reasons": ["该供应商的档案未启用，仍按手动选择使用。"],
            }
        reasons = ["用户手动指定供应商。", *chosen["reasons"]]
        provider = override
        model = chosen["model"]
        profile_id = chosen["profile_id"]
    else:
        if not ranked:
            raise ValueError("没有启用的档案，无法路由。")
        chosen = ranked[0]
        reasons = ["按本地档案分数自动选择。", *chosen["reasons"]]
        provider = chosen["provider"]
        model = chosen["model"]
        profile_id = chosen["profile_id"]
    if spec.get("model"):
        model = spec["model"]
        reasons.append("用户手动指定模型，覆盖档案里的模型。")
    elif not model:
        reasons.append("模型留空，启动时不传模型参数，沿用 CLI 自己的默认。")
    else:
        reasons.append("使用档案里手写的模型，不是在线目录查到的。")
    warnings = []
    if provider == "fixture":
        warnings.append("将运行夹具。这不是真实供应商，也没有账户配额。")
    discovery = discoveries.get(provider) or {}
    if provider != "fixture" and discovery.get("state") != "ready":
        warnings.append("选中的供应商在本机没有可执行文件。提交后会失败，不会自动改跑夹具或其他 CLI。")
    return {
        "provider": provider,
        "model": model,
        "profile_id": profile_id,
        "reasons": reasons,
        "ranked": ranked,
        "warnings": warnings,
        "fallback": "不会在失败、超时或限额之后自动更换供应商重跑。",
    }


def _weights(settings: dict) -> dict[str, float]:
    raw = settings.get("routing_weights") or {}
    values = {
        "suitability": float(raw.get("suitability", 0.5)),
        "complexity": float(raw.get("complexity", 0.3)),
        "preference": float(raw.get("preference", 0.2)),
    }
    if any(value < 0 for value in values.values()):
        raise ValueError("路由权重不能为负")
    total = sum(values.values())
    if total <= 0:
        raise ValueError("路由权重之和必须大于 0")
    return {key: value / total for key, value in values.items()}


def validate_profiles(items: list) -> list[dict]:
    if not isinstance(items, list) or not items:
        raise ValueError("至少保留一条档案")
    cleaned = []
    seen = set()
    for raw in items:
        if not isinstance(raw, dict):
            raise ValueError("档案格式无效")
        profile_id = str(raw.get("id") or "")
        if not profile_id or len(profile_id) > 40 or any(ch.isspace() for ch in profile_id):
            raise ValueError("档案编号无效")
        if profile_id in seen:
            raise ValueError("档案编号重复")
        seen.add(profile_id)
        provider = raw.get("provider")
        if provider not in PROVIDERS:
            raise ValueError("档案供应商无效")
        label = str(raw.get("label") or "").strip()
        if not label or len(label) > 80:
            raise ValueError("档案名称无效")
        model = str(raw.get("model") or "")
        if model and not _model_ok(model):
            raise ValueError("档案中的模型名无效")
        suitability = _score_map(raw.get("suitability"), KINDS, "适配度")
        complexity = _score_map(raw.get("complexity"), COMPLEXITIES, "复杂度")
        preference = _score(raw.get("preference", 0), "偏好")
        notes = str(raw.get("notes") or "")
        if len(notes) > 500:
            raise ValueError("档案备注过长")
        capabilities = raw.get("capabilities") or []
        if not isinstance(capabilities, list) or any(not isinstance(item, str) for item in capabilities):
            raise ValueError("能力标签无效")
        cleaned.append(
            {
                "id": profile_id,
                "provider": provider,
                "label": label,
                "model": model,
                "capabilities": [item[:40] for item in capabilities[:12]],
                "suitability": suitability,
                "complexity": complexity,
                "preference": preference,
                "enabled": bool(raw.get("enabled", True)),
                "cost": _score(raw.get("cost", 50), "相对成本"),
                "notes": notes,
            }
        )
    return cleaned


def _score_map(raw, keys, label: str) -> dict[str, int]:
    if not isinstance(raw, dict):
        raise ValueError(f"{label}必须是对象")
    return {key: _score(raw.get(key, 0), label) for key in keys}


def _score(value, label: str) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label}必须是整数") from exc
    if not 0 <= number <= 100:
        raise ValueError(f"{label}必须在 0 到 100")
    return number


def _model_ok(model: str) -> bool:
    if not 1 <= len(model) <= 80 or model.startswith("-"):
        return False
    return all(ch.isalnum() or ch in "._:@/-" for ch in model)
