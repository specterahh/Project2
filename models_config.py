"""页面上配置的模型。仍然走原来的 New API 地址和 sk- 密钥。

默认有 deepseek-flash 和 glm-4。可以再加网关里已经接上的模型名。
这里不存密钥，也不换一家供应商。
"""

from __future__ import annotations

import json
import re
from pathlib import Path

DEFAULT_MODEL = "deepseek-flash"
DEFAULTS = (
    {"name": "deepseek-flash", "temperature": 0.2},
    {"name": "glm-4", "temperature": 0.2},
)
_NAME = re.compile(r"[A-Za-z0-9._-]{1,64}")


class ModelError(Exception):
    pass


class ModelBook:
    def __init__(self, path: str | Path | None, preferred: str = ""):
        self.path = None if path is None else Path(path)
        self.error = ""
        self.models: list[dict] = []
        self.active = DEFAULT_MODEL
        self._load(preferred)

    def names(self) -> list[str]:
        return [item["name"] for item in self.models]

    def temperature_of(self, name: str) -> float:
        for item in self.models:
            if item["name"] == name:
                return float(item["temperature"])
        return 0.2

    def public(self) -> dict:
        return {
            "model": self.active,
            "models": self.names(),
            "model_options": [
                {
                    "name": item["name"],
                    "temperature": item["temperature"],
                    "active": item["name"] == self.active,
                }
                for item in self.models
            ],
            "model_warning": self.error,
        }

    def add(self, name: str, temperature=None) -> None:
        clean = _clean_name(name)
        if any(item["name"] == clean for item in self.models):
            raise ModelError("已经有这个模型。要换用它，直接在列表里改用。")
        self.models.append({"name": clean, "temperature": _temperature(temperature)})
        self._save()

    def set_active(self, name: str) -> None:
        clean = (name or "").strip()
        if clean not in self.names():
            raise ModelError(f"模型「{clean or '未命名'}」还没配置。可选 deepseek-flash 或 glm-4，也可以在页面上添加。")
        self.active = clean
        self._save()

    def remove(self, name: str) -> None:
        clean = (name or "").strip()
        if clean not in self.names():
            raise ModelError("没有这个模型。")
        if len(self.models) <= 1:
            raise ModelError("至少留一个模型。")
        if clean == self.active:
            raise ModelError("这个模型正在用。先改用另一个，再移除。")
        self.models = [item for item in self.models if item["name"] != clean]
        self._save()

    def set_temperature(self, name: str, temperature) -> None:
        clean = (name or "").strip() or self.active
        number = _temperature(temperature)
        for item in self.models:
            if item["name"] == clean:
                item["temperature"] = number
                self._save()
                return
        raise ModelError("没有这个模型。")

    def _load(self, preferred: str) -> None:
        self.models = [dict(item) for item in DEFAULTS]
        self.active = preferred if preferred in self.names() else DEFAULT_MODEL
        if self.path is None or not self.path.is_file():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            self.error = "模型配置读不了，已改用 deepseek-flash 和 glm-4。"
            return
        if not isinstance(data, dict):
            self.error = "模型配置读不了，已改用 deepseek-flash 和 glm-4。"
            return
        raw_models = data.get("models")
        cleaned: list[dict] = []
        if isinstance(raw_models, list):
            for item in raw_models:
                if not isinstance(item, dict):
                    continue
                try:
                    name = _clean_name(str(item.get("name") or ""))
                    temperature = _temperature(item.get("temperature"))
                except ModelError:
                    continue
                if any(existing["name"] == name for existing in cleaned):
                    continue
                cleaned.append({"name": name, "temperature": temperature})
        if not cleaned:
            self.error = "模型配置是空的，已改用 deepseek-flash 和 glm-4。"
            return
        self.models = cleaned
        active = data.get("active")
        if isinstance(active, str) and active in self.names():
            self.active = active
        elif preferred in self.names():
            self.active = preferred
        else:
            self.active = self.models[0]["name"]
        self.error = ""

    def _save(self) -> None:
        if self.path is None:
            return
        payload = {
            "active": self.active,
            "models": [{"name": item["name"], "temperature": item["temperature"]} for item in self.models],
        }
        text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.path.with_name(self.path.name + ".tmp")
            temporary.write_text(text, encoding="utf-8", newline="\n")
            temporary.replace(self.path)
        except OSError as exc:
            raise ModelError(f"模型配置没有保存成功：{exc}") from exc
        self.error = ""


def _clean_name(name: str) -> str:
    text = (name or "").strip()
    if not _NAME.fullmatch(text):
        raise ModelError("模型名只能用字母、数字、点、下划线和短横线，例如 deepseek-flash。")
    if text.startswith("sk-"):
        raise ModelError("这里填的是模型名，不是密钥。")
    return text


def _temperature(value) -> float:
    if value is None or value == "":
        return 0.2
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ModelError("温度要是 0 到 2 之间的数字。") from exc
    if number < 0 or number > 2:
        raise ModelError("温度要在 0 到 2 之间。")
    return round(number, 2)
