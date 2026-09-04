"""Entrypoint de la imagen hwc-ops extendida con BSS.

Importa bss_tools (side-effect: registra los tools BSS sobre la instancia `mcp`
compartida) y después arranca el server original sin tocar su transporte/args.
"""
import mcp_server_hwc_ops.bss_tools  # noqa: F401  — registra tools BSS
from mcp_server_hwc_ops.run import main

if __name__ == "__main__":
    main()
