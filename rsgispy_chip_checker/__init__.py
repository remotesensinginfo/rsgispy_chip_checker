"""RSGISPy Chip Checker: review and edit rsgispy chip datasets in QGIS."""


def classFactory(iface):  # noqa: N802 (QGIS API)
    from .plugin import ChipCheckerPlugin  # pylint: disable=import-outside-toplevel

    return ChipCheckerPlugin(iface)
