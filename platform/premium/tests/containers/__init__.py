"""Tests in real containers. They run on the host, need Docker and are skipped without ZPE2E=1.

    ZPE2E=1 ZPE2E_API_IMAGE=<free API image> ZPE2E_WEB_IMAGE=<free web image> \
    python -m unittest discover -s tests/containers -t .

Every container, volume and network is called zpe2e-* and removed again. No port is published and
no network leads outside.
"""
