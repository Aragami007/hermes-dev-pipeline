#!/usr/bin/env python3
"""Zero-token architecture diagram generator (Mermaid + lightweight SVG)."""

from __future__ import annotations

import argparse
import json
import re
from dataclasses import dataclass
from pathlib import Path
from xml.sax.saxutils import escape


@dataclass(frozen=True)
class ModuleNode:
    """Single module box extracted from a repo's module_map."""

    id: str
    label: str
    description: str


def _slugify(text: str, index: int) -> str:
    slug = re.sub(r"[^a-zA-Z0-9]+", "_", text).strip("_").lower()
    return f"m_{slug or index}"


def parse_modules(module_map: str | list[str | dict[str, str]]) -> list[ModuleNode]:
    """Normalize string or structured module_map into ModuleNode entries."""
    nodes: list[ModuleNode] = []
    if isinstance(module_map, str):
        raw_items: list[str | dict[str, str]] = [
            line.strip() for line in module_map.splitlines() if line.strip()
        ]
    else:
        raw_items = list(module_map)

    for idx, item in enumerate(raw_items, start=1):
        if isinstance(item, dict):
            label = str(item.get("path") or item.get("name") or f"module-{idx}").strip()
            desc = str(item.get("description") or "").strip()
        else:
            line = str(item).lstrip("-* ").strip()
            if not line:
                continue
            parts = re.split(r"\s+(?:—|--|-|:)\s+", line, maxsplit=1)
            label = parts[0].strip().strip("`")
            desc = parts[1].strip() if len(parts) > 1 else ""
        nodes.append(ModuleNode(id=_slugify(label, idx), label=label, description=desc))

    if not nodes:
        nodes.append(ModuleNode(id="m_core", label="src/", description="Core application"))
    return nodes


def render_mermaid(project_name: str, nodes: list[ModuleNode]) -> str:
    """Render a deterministic Mermaid flowchart block."""
    lines = ["```mermaid", "flowchart LR"]
    root_label = project_name.replace('"', "'")
    lines.append(f'  root["{root_label}"]')
    for node in nodes:
        desc = f"\\n{node.description[:48]}" if node.description else ""
        safe_label = f"{node.label}{desc}".replace('"', "'")
        lines.append(f'  {node.id}["{safe_label}"]')
        lines.append(f"  root --> {node.id}")
    lines.append("```")
    return "\n".join(lines)


def render_svg(project_name: str, nodes: list[ModuleNode]) -> str:
    """Render a clean, self-contained SVG architecture diagram at 0 tokens."""
    cols = min(3, max(1, len(nodes)))
    rows = (len(nodes) + cols - 1) // cols
    card_w = 240
    card_h = 76
    gap_x = 24
    gap_y = 20
    pad_x = 32
    header_h = 72

    width = pad_x * 2 + cols * card_w + (cols - 1) * gap_x
    height = header_h + 24 + rows * card_h + (rows - 1) * gap_y + 32

    parts: list[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" role="img" '
        f'aria-label="{escape(project_name)} architecture">',
        "  <style>",
        "    .bg { fill: #0f172a; }",
        "    .title { fill: #f8fafc; font: 700 20px system-ui, -apple-system, sans-serif; }",
        "    .sub { fill: #94a3b8; font: 400 12px system-ui, -apple-system, sans-serif; }",
        "    .card { fill: #1e293b; stroke: #334155; stroke-width: 1.5; rx: 10; }",
        "    .name { fill: #38bdf8; font: 600 13px ui-monospace, SFMono-Regular, monospace; }",
        "    .desc { fill: #cbd5e1; font: 400 11px system-ui, -apple-system, sans-serif; }",
        "  </style>",
        f'  <rect class="bg" width="{width}" height="{height}" rx="12" />',
        f'  <text class="title" x="{pad_x}" y="38">{escape(project_name)}</text>',
        f'  <text class="sub" x="{pad_x}" y="58">Module Architecture</text>',
    ]

    for idx, node in enumerate(nodes):
        row = idx // cols
        col = idx % cols
        x = pad_x + col * (card_w + gap_x)
        y = header_h + 16 + row * (card_h + gap_y)
        short_label = node.label if len(node.label) <= 28 else node.label[:25] + "..."
        short_desc = (
            node.description if len(node.description) <= 34 else node.description[:31] + "..."
        )
        parts.extend(
            [
                f'  <rect class="card" x="{x}" y="{y}" width="{card_w}" height="{card_h}" />',
                f'  <text class="name" x="{x + 14}" y="{y + 28}">{escape(short_label)}</text>',
                f'  <text class="desc" x="{x + 14}" y="{y + 52}">{escape(short_desc)}</text>',
            ]
        )

    parts.append("</svg>")
    return "\n".join(parts) + "\n"


def build_editorial_digest(
    project_name: str,
    nodes: list[ModuleNode],
    out_path: str = "docs/architecture.svg",
) -> str:
    """Build a compact ~10-line M3 graph digest for an isolated diagram-design subagent."""
    node_list = ", ".join(node.label for node in nodes[:8])
    edge_list = ", ".join(f"{project_name}->{node.label}" for node in nodes[:6])
    return "\n".join(
        [
            f"TITLE: {project_name} Architecture",
            f"ZONES: Core ({project_name}), Modules ({len(nodes)})",
            f"NODES: {node_list}",
            f"EDGES: {edge_list}",
            f"FOCAL: {nodes[0].label}",
            f"OUT_PATH: {out_path}",
        ]
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate 0-token Mermaid and SVG architecture.")
    parser.add_argument("--input", required=True, help="JSON file with project_name & module_map")
    parser.add_argument("--out-svg", help="Output path for SVG diagram")
    parser.add_argument("--out-mmd", help="Output path for Mermaid markdown block")
    parser.add_argument("--digest", action="store_true", help="Print M3 editorial graph digest")
    args = parser.parse_args(argv)

    data = json.loads(Path(args.input).read_text(encoding="utf-8"))
    project_name = str(data.get("project_name") or data.get("name") or "Project")
    nodes = parse_modules(data.get("module_map", []))

    if args.out_svg:
        svg_path = Path(args.out_svg)
        svg_path.parent.mkdir(parents=True, exist_ok=True)
        svg_path.write_text(render_svg(project_name, nodes), encoding="utf-8")

    if args.out_mmd:
        mmd_path = Path(args.out_mmd)
        mmd_path.parent.mkdir(parents=True, exist_ok=True)
        mmd_path.write_text(render_mermaid(project_name, nodes) + "\n", encoding="utf-8")

    if args.digest:
        print(build_editorial_digest(project_name, nodes, args.out_svg or "docs/architecture.svg"))

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
