"""Identidad del formato de artifact (lienzo): un ZIP con ``index.html`` en la raíz.

Vive en ``shared`` porque lo leen dos módulos que no se conocen: la tool que empaqueta
(``inaki/tools/builtin/artifact_packager.py``) y el canal gateway, que lo reconoce por la
extensión al guardarlo (``safe_mime``). La app cliente detecta el artifact por el mime.

v1: sin manifest. Si un día hace falta uno, su presencia marca la v2.
"""

from __future__ import annotations

ARTIFACT_EXTENSION = ".iart"
ARTIFACT_MIME = "application/vnd.inaki.artifact+zip"
ARTIFACT_ENTRY_POINT = "index.html"
"""El fichero que abre el cliente, en la raíz del ZIP."""
