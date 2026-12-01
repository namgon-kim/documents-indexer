"""Contract 11.1 `element_types`: element type bundles (contract 2.7) and the shared identification (`identity`).

`default_registry()` holds the base bundles of first-pass documents: text, section, table (grid), figure and a
minimal form bundle. Chart, diagram, formula and dataset bundles come with their routes.
"""
from indexer.element_types.bundle import BuildContext, BundleRegistry, TypeBundle, TypeBundleError
from indexer.element_types.figure import FigureBundle
from indexer.element_types.form import FormBundle
from indexer.element_types.section import SectionBundle
from indexer.element_types.table import TableBundle
from indexer.element_types.text import TextBundle

MODEL_CORE_VERSION = "1.0.0"


def default_registry() -> BundleRegistry:
    registry = BundleRegistry()
    for bundle in (TextBundle(), SectionBundle(), TableBundle(), FigureBundle(), FormBundle()):
        registry.register(bundle)
    return registry


__all__ = ["MODEL_CORE_VERSION", "BuildContext", "BundleRegistry", "TypeBundle", "TypeBundleError",
           "default_registry"]
