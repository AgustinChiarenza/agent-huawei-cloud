# Imagen hwc-ops extendida con tools de BSS (billing/cost) y credenciales por request.
# FROM la imagen base del registry, instala huaweicloudsdkbssintl y agrega
# los tools BSS sobre la misma instancia FastMCP.
FROM swr.la-south-2.myhuaweicloud.com/imagenes-varias/mcp-server-hwc-ops:dev

USER root
RUN pip install --no-cache-dir huaweicloudsdkbssintl==3.1.212

# per_request_creds parchea el único punto por donde los 38 tools obtienen
# credenciales, para que cada request use la cuenta de su usuario en vez de la
# única AK/SK del entorno (ver el módulo para el detalle).
COPY per_request_creds.py /usr/local/lib/python3.12/site-packages/mcp_server_hwc_ops/per_request_creds.py
COPY bss_tools.py /usr/local/lib/python3.12/site-packages/mcp_server_hwc_ops/bss_tools.py
COPY entrypoint.py /app/entrypoint.py

ENTRYPOINT ["python3", "/app/entrypoint.py"]
