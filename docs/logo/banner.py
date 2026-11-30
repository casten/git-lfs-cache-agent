"""Draw the README banner.  python3 docs/logo/banner.py

The storage icons are original drawings, not the vendors' logos.
"""
import math
import pathlib

from make import CORAL, INK, SAND, edge, git_mark

HERE = pathlib.Path(__file__).parent


def bucket():  # S3
    return f'''<path d="M-34 -24 L-24 34 Q0 44 24 34 L34 -24Z" {edge("#3f8f4f")}/>
<ellipse cx="0" cy="-24" rx="34" ry="10" {edge("#6bbf7a")}/>'''


def cluster():  # Kubernetes: three pods in a hexagon
    points = " ".join(f"{40 * math.sin(math.pi * i / 3):.1f},{-40 * math.cos(math.pi * i / 3):.1f}"
                      for i in range(6))
    pods = "".join(f'<rect x="{x}" y="{y}" width="17" height="17" rx="3" fill="#fff"/>'
                   for x, y in ((-8.5, -23), (-21, 2), (4, 2)))
    return f'<polygon points="{points}" {edge("#3b6fd4")}/>{pods}'


def packages():  # Artifactory: stacked packages
    return "".join(f'<rect x="{x}" y="{y}" width="32" height="30" rx="3" {edge("#8bbf3f")}/>'
                   f'<path d="M{x + 16} {y} v11" stroke="{INK}" stroke-width="4"/>'
                   for x, y in ((-34, 4), (2, 4), (-16, -28)))


def shell(x, y, scale, icon, name):
    """A spiral shell with its base centred on x, y."""
    return f'''<g transform="translate({x} {y}) scale({scale})">
<path d="M-70 0 C-110 -80 -60 -168 10 -164 C90 -160 112 -60 78 0 Z" {edge(SAND)}/>
<path d="M48 -138 C14 -166 -50 -148 -66 -96 M72 -108 C62 -128 42 -138 22 -140" fill="none" stroke="{INK}" stroke-width="5" stroke-linecap="round"/>
<ellipse cx="-62" cy="-36" rx="17" ry="29" {edge("#8a5a3b")}/>
<g transform="translate(18 -82)">{icon}</g>
<text x="18" y="-14" text-anchor="middle" font-family="Arial, sans-serif" font-size="21" font-weight="bold" fill="{INK}">{name}</text></g>'''


def home():
    """The S3 shell the crab lives in: (behind the crab, in front of it, the crab's clip)."""
    back = f'''<path d="M622 178 C618 104 704 52 768 82 C836 118 842 224 778 266 C740 288 672 282 622 278Z" {edge(SAND)}/>
<path d="M800 140 C780 88 708 78 670 114 M814 190 C812 160 796 138 772 128" fill="none" stroke="{INK}" stroke-width="5" stroke-linecap="round"/>
<g transform="translate(730 168)">{bucket()}</g>
<text x="732" y="248" text-anchor="middle" font-family="Arial, sans-serif" font-size="29" font-weight="bold" fill="{INK}">S3</text>
<ellipse cx="622" cy="228" rx="30" ry="50" {edge("#8a5a3b")}/>'''
    # the rim nearest the viewer, drawn over the crab's back end
    front = f'''<path d="M622 178 C662 178 662 278 622 278 C678 284 678 172 622 178Z" {edge(SAND)}/>'''
    clip = '<clipPath id="inside"><path d="M0 0 H660 V178 H622 C662 178 662 278 622 278 V320 H0Z"/></clipPath>'
    return back, front, clip


def crab(x, y):
    legs = "".join(f'<path d="M{a} 12 Q{a - 22} 26 {a - 24} 50"/>' for a in (-30, 4))
    claw = f'<path d="M-52 18 C-92 26 -108 -4 -92 -30 L-76 -10 L-68 -36 C-42 -22 -32 8 -52 18Z" {edge(CORAL)}/>'
    return f'''<g transform="translate({x} {y})">
<g fill="none" stroke="{CORAL}" stroke-width="13" stroke-linecap="round">{legs}</g>
<g stroke="{CORAL}" stroke-width="11" stroke-linecap="round"><path d="M-30 -30 L-44 -82"/><path d="M4 -34 L6 -90"/></g>
<g fill="#fff" stroke="{INK}" stroke-width="5"><circle cx="-45" cy="-88" r="17"/><circle cx="6" cy="-96" r="17"/></g>
<g fill="{INK}"><circle cx="-49" cy="-87" r="7"/><circle cx="2" cy="-95" r="7"/></g>
<ellipse cx="0" cy="0" rx="66" ry="45" {edge(CORAL)}/>{claw}
{git_mark(14, 2, 56)}
<path d="M-48 8 Q-36 19 -24 9" fill="none" stroke="{INK}" stroke-width="4" stroke-linecap="round"/></g>'''


def text(x, y, size, fill, content, weight="normal"):
    return (f'<text x="{x}" y="{y}" font-family="Arial, sans-serif" font-size="{size}" '
            f'font-weight="{weight}" fill="{fill}">{content}</text>')


back, front, clip = home()
body = "".join((
    '<rect width="1200" height="320" rx="20" fill="#eaf6f6"/>',
    '<path d="M0 270 Q300 245 600 270 T1200 262 V300 Q1200 320 1180 320 H20 Q0 320 0 300Z" fill="#f3e2c0"/>',
    text(44, 132, 40, INK, "git-lfs-cache-agent", "bold"),
    text(46, 180, 26, "#0f6e72", "Any storage will do"),
    f"<defs>{clip}</defs>",
    back,
    f'<g clip-path="url(#inside)">{crab(610, 228)}</g>',
    front,
    shell(930, 276, 0.95, cluster(), "K8s"),
    shell(1110, 270, 0.72, packages(), "Artifactory"),
))
(HERE / "banner.svg").write_text(
    '<svg xmlns="http://www.w3.org/2000/svg" width="1200" height="320" viewBox="0 0 1200 320">\n'
    "<!-- Contains a redrawing of the Git icon, adapted from the Git Logo by Jason Long, "
    f"CC BY 3.0. -->\n{body}\n</svg>\n")
