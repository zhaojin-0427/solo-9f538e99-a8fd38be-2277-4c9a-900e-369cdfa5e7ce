"""GST thin-archive -> regular archive conversion service.

The package is intentionally pure-Python for the conversion path: GNU thin
archives are parsed and regular GNU archives (with the 32-bit big-endian
symbol map) are written by this package, so the service image does not need
binutils.  GNU ld is only used by the external link-verification harness.
"""

__version__ = "1.0.0"
