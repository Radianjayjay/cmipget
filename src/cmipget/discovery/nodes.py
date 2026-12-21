from cmipget.models import SingleProject

NODES: dict[str, tuple[str, dict[SingleProject, str]]] = {
    "west": ("https://discovery.west.esgf.io", {"cmip7": "cmip7", "cmip6": "cmip6"}),
    "east": ("https://discovery.east.esgf.io", {"cmip7": "CMIP7", "cmip6": "CMIP6"}),
}
