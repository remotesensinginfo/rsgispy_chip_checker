"""A minimal QgisInterface stand-in with a real map canvas, for tests without the QGIS GUI."""

from qgis.core import QgsProject
from qgis.gui import QgsLayerTreeMapCanvasBridge, QgsMapCanvas
from qgis.PyQt.QtWidgets import QMainWindow, QToolBar

from rsgispy_chip_checker.compat import QAction


class _Bar:
    """Records messages instead of showing them."""

    def __init__(self, store):
        self.store = store

    def pushMessage(self, title, text, level=None, duration=0):  # noqa: N802
        self.store.append(text)


class FakeIface:
    def __init__(self):
        self.window = QMainWindow()
        self.window.resize(1000, 800)
        self.canvas = QgsMapCanvas(self.window)
        self.canvas.resize(800, 700)
        self.window.setCentralWidget(self.canvas)
        self.bridge = QgsLayerTreeMapCanvasBridge(QgsProject.instance().layerTreeRoot(),
                                                  self.canvas)
        self.messages = []
        self.bar = _Bar(self.messages)
        self.pan = QAction("Pan", self.window)
        self.pan.triggered.connect(lambda: self.canvas.unsetMapTool(self.canvas.mapTool())
                                   if self.canvas.mapTool() else None)
        self.docks = []

    def mainWindow(self):  # noqa: N802
        return self.window

    def mapCanvas(self):  # noqa: N802
        return self.canvas

    def messageBar(self):  # noqa: N802
        return self.bar

    def addToolBar(self, name):  # noqa: N802
        bar = QToolBar(name, self.window)
        self.window.addToolBar(bar)
        return bar

    def addPluginToMenu(self, *args):  # noqa: N802
        pass

    def removePluginMenu(self, *args):  # noqa: N802
        pass

    def addDockWidget(self, area, dock):  # noqa: N802
        self.window.addDockWidget(area, dock)
        self.docks.append(dock)

    def removeDockWidget(self, dock):  # noqa: N802
        self.window.removeDockWidget(dock)

    def actionPan(self):  # noqa: N802
        return self.pan
