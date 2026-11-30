"""Small SVG bar charts for the analytics dashboard (drawn on the server, no JavaScript or internet needed).
Hovering a bar shows its exact value (SVG <title> tooltip)."""
from __future__ import annotations

from markupsafe import Markup, escape

SUPPLY, DEMAND, SINGLE = "#2a78d6", "#eb6834", "#2a78d6"
INK, MUTED, GRID = "#1d2a22", "#5b665f", "#e3e6e0"


def _nice_max(value: float) -> float:
    """Smallest 'round' axis maximum (1, 1.5, 2, 2.5, 3, 4, 5, 6, 8 x 10^n) that is >= value."""
    if value <= 0:
        return 1
    for power in range(-1, 8):
        for step in (1, 1.5, 2, 2.5, 3, 4, 5, 6, 8):
            top = step * 10 ** power
            if top >= value:
                return top
    return value


def _fmt(v: float) -> str:
    return f"{v:,.0f}" if abs(v) >= 10 else f"{v:,.1f}".rstrip("0").rstrip(".")


def grouped_bars(rows: list[dict], label_key: str, a_key: str, b_key: str, a_name: str, b_name: str, unit: str) -> Markup:
    """Horizontal grouped bars: two series (e.g. available supply vs open demand) per category."""
    if not rows:
        return Markup('<p class="muted">No data for these filters.</p>')
    label_w, chart_w, row_h, bar_h, top = 120, 420, 34, 11, 30
    width = label_w + chart_w + 70
    height = top + row_h * len(rows) + 30
    vmax = _nice_max(max(max(float(r[a_key]), float(r[b_key])) for r in rows))
    x = lambda v: label_w + chart_w * float(v) / vmax  # noqa: E731
    out = [f'<svg viewBox="0 0 {width} {height}" width="100%" role="img" aria-label="{escape(a_name)} and {escape(b_name)} per crop" '
           f'style="max-width:{width}px;font-family:inherit">']
    # legend (two series -> legend always present)
    out.append(f'<rect x="{label_w}" y="6" width="12" height="12" rx="2" fill="{SUPPLY}"/>'
               f'<text x="{label_w + 18}" y="16" font-size="12" fill="{INK}">{escape(a_name)}</text>'
               f'<rect x="{label_w + 150}" y="6" width="12" height="12" rx="2" fill="{DEMAND}"/>'
               f'<text x="{label_w + 168}" y="16" font-size="12" fill="{INK}">{escape(b_name)}</text>')
    for i in range(5):                                         # recessive grid + axis labels
        v = vmax * i / 4
        gx = x(v)
        out.append(f'<line x1="{gx:.1f}" y1="{top - 4}" x2="{gx:.1f}" y2="{height - 24}" stroke="{GRID}" stroke-width="1"/>'
                   f'<text x="{gx:.1f}" y="{height - 8}" font-size="11" fill="{MUTED}" text-anchor="middle">{_fmt(v)}</text>')
    out.append(f'<text x="{label_w + chart_w}" y="{height - 8}" dx="34" font-size="11" fill="{MUTED}">{escape(unit)}</text>')
    for i, r in enumerate(rows):
        y0 = top + i * row_h
        out.append(f'<text x="{label_w - 8}" y="{y0 + 16}" font-size="12" fill="{INK}" text-anchor="end">{escape(r[label_key])}</text>')
        for j, (key, colour, name) in enumerate(((a_key, SUPPLY, a_name), (b_key, DEMAND, b_name))):
            v = float(r[key])
            by = y0 + 4 + j * (bar_h + 2)
            w = max(x(v) - label_w, 0)
            tip = f"{r[label_key]} – {name}: {_fmt(v)} {unit}"
            out.append(f'<g><title>{escape(tip)}</title>'
                       f'<rect x="{label_w}" y="{by}" width="{w:.1f}" height="{bar_h}" rx="3" fill="{colour}"/>'
                       f'<rect x="{label_w}" y="{by - 2}" width="{chart_w}" height="{bar_h + 3}" fill="transparent"/>'
                       f'<text x="{label_w + w + 5:.1f}" y="{by + 9.5}" font-size="11" fill="{MUTED}">{_fmt(v)}</text></g>')
    out.append(f'<line x1="{label_w}" y1="{top - 4}" x2="{label_w}" y2="{height - 24}" stroke="{MUTED}" stroke-width="1"/>')
    out.append("</svg>")
    return Markup("".join(out))


def column_bars(rows: list[dict], label_key: str, value_key: str, value_name: str, detail_key: str | None = None) -> Markup:
    """Vertical bars, one series (e.g. number of lots per days-until-sell-by bucket)."""
    if not rows:
        return Markup('<p class="muted">No data for these filters.</p>')
    left, plot_h, col_w, gap, top = 36, 200, 64, 26, 16
    width = left + len(rows) * (col_w + gap) + 10
    height = top + plot_h + 44
    vmax = _nice_max(max(float(r[value_key]) for r in rows) or 1)
    y = lambda v: top + plot_h - plot_h * float(v) / vmax  # noqa: E731
    out = [f'<svg viewBox="0 0 {width} {height}" width="100%" role="img" aria-label="{escape(value_name)}" '
           f'style="max-width:{width}px;font-family:inherit">']
    for i in range(5):
        v = vmax * i / 4
        gy = y(v)
        out.append(f'<line x1="{left}" y1="{gy:.1f}" x2="{width - 6}" y2="{gy:.1f}" stroke="{GRID}" stroke-width="1"/>'
                   f'<text x="{left - 6}" y="{gy + 4:.1f}" font-size="11" fill="{MUTED}" text-anchor="end">{_fmt(v)}</text>')
    for i, r in enumerate(rows):
        v = float(r[value_key])
        cx = left + gap / 2 + i * (col_w + gap)
        h = plot_h * v / vmax
        tip = f"{r[label_key]}: {_fmt(v)} {value_name}" + (f" ({r[detail_key]})" if detail_key and r.get(detail_key) else "")
        out.append(f'<g><title>{escape(tip)}</title>'
                   f'<rect x="{cx:.1f}" y="{top}" width="{col_w}" height="{plot_h}" fill="transparent"/>'
                   f'<rect x="{cx:.1f}" y="{top + plot_h - h:.1f}" width="{col_w}" height="{h:.1f}" rx="3" fill="{SINGLE}"/>'
                   f'<text x="{cx + col_w / 2:.1f}" y="{top + plot_h - h - 6:.1f}" font-size="12" fill="{INK}" text-anchor="middle">{_fmt(v)}</text></g>'
                   f'<text x="{cx + col_w / 2:.1f}" y="{top + plot_h + 18}" font-size="12" fill="{INK}" text-anchor="middle">{escape(r[label_key])}</text>')
    out.append(f'<line x1="{left}" y1="{top + plot_h}" x2="{width - 6}" y2="{top + plot_h}" stroke="{MUTED}" stroke-width="1"/>')
    out.append(f'<text x="{left}" y="{height - 4}" font-size="11" fill="{MUTED}">{escape(value_name)}</text>')
    out.append("</svg>")
    return Markup("".join(out))
