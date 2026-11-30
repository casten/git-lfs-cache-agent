"""Colours and shapes used by banner.py."""

CORAL, INK, SAND = "#ff7a59", "#12343b", "#ffd9a0"


def git_mark(x, y, size):
    """A redrawing of the Git icon (Git Logo by Jason Long, CC BY 3.0), centred on x, y."""
    return f'''<g transform="translate({x} {y}) scale({size / 100})">
<rect x="-36" y="-36" width="72" height="72" rx="8" fill="#f05032" transform="rotate(45)"/>
<g stroke="#fff" stroke-width="7" fill="none" stroke-linecap="round">
<path d="M-18 -33 L0 -15 V22 M0 -15 L17 2"/></g>
<g fill="#fff"><circle cx="0" cy="-15" r="8"/><circle cx="0" cy="22" r="8"/><circle cx="17" cy="2" r="8"/></g></g>'''


def edge(fill):
    """Fill and outline attributes shared by the solid shapes."""
    return f'fill="{fill}" stroke="{INK}" stroke-width="5" stroke-linejoin="round"'
