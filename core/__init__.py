import os as _os
import sys as _sys

# The bundled sentence encoder and the vector store multiply small matrices from several threads at once (indexer workers, request
# threads). With OpenBLAS's default of one thread per CPU, those calls oversubscribe the machine: on a 12-thread Windows PC encoding
# 8 sentences took over 100 s instead of 0.4 s. One BLAS thread is never slower for these sizes. This only takes effect if numpy has
# not been imported yet; DATAPILOT_BLAS_THREADS overrides it.
if "numpy" not in _sys.modules:
    _n = _os.environ.get("DATAPILOT_BLAS_THREADS", "1")
    for _var in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
        _os.environ.setdefault(_var, _n)
