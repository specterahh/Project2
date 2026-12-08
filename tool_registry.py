"""工具登记。

循环只跟这张表打交道：列出能调用的工具，按名字执行。
新工具在这里登记，不必改循环本身。
"""

from __future__ import annotations


class ToolRegistry:
    def __init__(self) -> None:
        self._order: list[str] = []
        self._tools: dict[str, dict] = {}

    def register(self, name: str, description: str, parameters: dict, handler, *, retry: bool = False) -> None:
        self._tools[name] = {
            "name": name,
            "description": description,
            "parameters": parameters,
            "handler": handler,
            "retry": retry,
        }
        if name not in self._order:
            self._order.append(name)

    def names(self) -> set[str]:
        return set(self._tools)

    def retries(self, name: str) -> bool:
        item = self._tools.get(name)
        return bool(item and item["retry"])

    def handler(self, name: str):
        item = self._tools.get(name)
        return item["handler"] if item else None

    def openai_tools(self) -> list[dict]:
        specs = []
        for name in self._order:
            item = self._tools[name]
            specs.append(
                {
                    "type": "function",
                    "function": {
                        "name": item["name"],
                        "description": item["description"],
                        "parameters": item["parameters"],
                    },
                }
            )
        return specs


registry = ToolRegistry()
