"""Draw the GitHub social preview card, 1280x640.  python3 docs/logo/social.py

Renders to social.png with headless Chrome (google-chrome must be on PATH).
"""
import pathlib
import subprocess
import tempfile

import banner
from make import INK

HERE = pathlib.Path(__file__).resolve().parent


def centred(y, size, fill, content, weight="normal"):
    return (f'<text x="640" y="{y}" text-anchor="middle" font-family="Arial, sans-serif" '
            f'font-size="{size}" font-weight="{weight}" fill="{fill}">{content}</text>')


back, front, clip = banner.home()
scene = "".join((
    back,
    f'<g clip-path="url(#inside)">{banner.crab(610, 228)}</g>',
    front,
    banner.shell(930, 276, 0.95, banner.cluster(), "K8s"),
    banner.shell(1110, 270, 0.72, banner.packages(), "Artifactory"),
))
svg = "".join((
    '<svg xmlns="http://www.w3.org/2000/svg" width="1280" height="640" viewBox="0 0 1280 640">',
    f"<defs>{clip}</defs>",
    '<rect width="1280" height="640" fill="#eaf6f6"/>',
    '<path d="M0 535 Q320 495 640 535 T1280 522 V640 H0Z" fill="#f3e2c0"/>',
    centred(140, 76, INK, "git-lfs-cache-agent", "bold"),
    centred(204, 40, "#0f6e72", "Any storage will do"),
    f'<g transform="translate(-712 106) scale(1.6)">{scene}</g>',
    centred(612, 17, INK, "Git logo by Jason Long, CC BY 3.0, adapted"),
    "</svg>",
))

with tempfile.TemporaryDirectory() as work:
    source = pathlib.Path(work, "social.svg")
    source.write_text(svg)
    subprocess.run(
        ["google-chrome", "--headless=new", "--disable-gpu", "--hide-scrollbars",
         f"--user-data-dir={work}/profile", "--window-size=1280,640",
         f"--screenshot={HERE / 'social.png'}", source.as_uri()],
        check=True, timeout=90)
