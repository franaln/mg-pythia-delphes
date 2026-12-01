"""Optional dependencies are checked only at the analysis boundary."""
from importlib.util import find_spec

RUNTIME_MODULES = ('numpy', 'awkward', 'vector', 'uproot', 'matplotlib')


def missing_dependencies(modules=RUNTIME_MODULES):
    """Return the optional modules that are not installed, without importing them."""
    return [module for module in modules if find_spec(module) is None]


def require_dependencies(modules=RUNTIME_MODULES):
    missing = missing_dependencies(modules)
    if missing:
        raise ValueError('Missing analysis dependencies: ' + ', '.join(missing)
                         + ". Install with: pip install 'mg-pythia-delphes[analysis]'")
