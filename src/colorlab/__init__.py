"""ColorLab: two-station RGB -> CMYK lookup bench.

Package layout::

    colorlab.common          - table layout, deterministic mapping, sample plan
    colorlab.tablegen       - generate the 64 MiB table + 20 sample batches
    colorlab.station_server - resident query station (one process per path)
    colorlab.web_server     - Flask query page + proxy/control API
"""

__version__ = "1.0.0"
