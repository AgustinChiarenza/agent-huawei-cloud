# Imagen hwc-ops extendida con tools de BSS (billing/cost).
# FROM la imagen base del registry, instala huaweicloudsdkbssintl y agrega
# los tools BSS sobre la misma instancia FastMCP.
FROM swr.la-south-2.myhuaweicloud.com/imagenes-varias/mcp-server-hwc-ops:dev

USER root
RUN pip install --no-cache-dir huaweicloudsdkbssintl==3.1.212

COPY bss_tools.py /usr/local/lib/python3.12/site-packages/mcp_server_hwc_ops/bss_tools.py
COPY entrypoint.py /app/entrypoint.py

ENTRYPOINT ["python3", "/app/entrypoint.py"]
