# CloudflareBypassForScraping 3.0.0 (MIT, github.com/sarperavci/CloudflareBypassForScraping), pinned by index
# digest: it brings Brave, DrissionPage and the browser pool. adapter.py uses the pool's internals, so a new
# digest needs the adapter tests and the smoke test to pass again.
FROM ghcr.io/sarperavci/cloudflarebypassforscraping@sha256:ced0642fa548e0fcb2b8afce0d38c72542716f6bd02c46151f323caf1ad1a5cd

COPY --chmod=0444 LICENSE.CloudflareBypassForScraping /licenses/CloudflareBypassForScraping
COPY --chmod=0444 adapter.py egress.py server.py /app/

# Everything the browser writes goes to /tmp, so the root filesystem can stay read-only.
ENV PORT=8191 CF_BROWSERS=2 HOME=/tmp XDG_CACHE_HOME=/tmp/cache XDG_CONFIG_HOME=/tmp/config
# Headless mode gives the browser away. server.py runs a normal one without a display instead.
ENV CF_HEADLESS=false

USER 1000:1000
EXPOSE 8191

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD ["python3", "-c", "import os,sys,urllib.request;sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:'+os.environ['PORT']+'/health',timeout=4).status==200 else 1)"]
