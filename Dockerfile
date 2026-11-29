FROM python:3.15-slim@sha256:65a65fc7b30b06cb6df4930fd4650697cb23f4c2698ab81fc87e4b031bc36928

WORKDIR /app
ENV PYTHONPATH=/app

# `upgrade` pulls the Debian security fixes published after the base image. A
# release build passes DEBIAN_REFRESH (its run id), so every step below runs again
# instead of reusing a cached layer that predates a fix; CI leaves it unset.
ARG DEBIAN_REFRESH=""
RUN echo "Debian refresh: ${DEBIAN_REFRESH:-cached layers allowed}" && \
    apt-get update && apt-get -y upgrade && apt-get install -y --no-install-recommends \
    curl \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

RUN install -m 0755 -d /etc/apt/keyrings && \
    curl -fsSL https://download.docker.com/linux/debian/gpg -o /etc/apt/keyrings/docker.asc && \
    chmod a+r /etc/apt/keyrings/docker.asc

RUN echo \
    "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/debian \
    $(. /etc/os-release && echo \"$VERSION_CODENAME\") stable" | \
    tee /etc/apt/sources.list.d/docker.list > /dev/null

RUN apt-get update && apt-get install -y --no-install-recommends \
    docker-ce-cli \
    docker-compose-plugin \
    docker-buildx-plugin \
    && rm -rf /var/lib/apt/lists/*

# The two dependencies composer does not reimplement.
#
# `pypi-attestations` mirrors django-lux[updater]'s trust decisions, including
# its refusal to install a wheel it cannot verify — without this the whole
# inline update path fails closed, on every release, in every deployment. Same
# floor as the extra.
#
# `packaging` is the reference PEP 440 implementation. Composer must order
# `1.9.0b2 < 1.9.0b10 < 1.9.0rc1 < 1.9.0` and must not let `1.4.0b1` satisfy
# `>=1.4.0`; the regexes that preceded it got both wrong. See composer/versions.py.
# `cryptography` is what the egress relay's sealed secrets use (composer/relay.py).
# It arrives today as a dependency of pypi-attestations, but this image relies on
# it directly, so it is named here rather than left to a transitive install.
# `sigstore` verifies the signed digest statement every Composer update pins
# (composer/image_pin.py). It also arrives through pypi-attestations, in the
# same range that package requires, and is named for the same reason.
# pip goes afterwards: Composer never calls it, and image scanners flag the
# packages it vendors.
RUN pip install --no-cache-dir "pypi-attestations>=0.0.29" "sigstore>=4.6,<5" "packaging>=23.2" "cryptography>=42" && \
    python -m pip uninstall --yes pip

COPY composer /app/composer
COPY release-manifest.json /app/release-manifest.json
# Deployed wrappers and older Composer images read /app/VERSION; derive it.
RUN python -c "import json; open('/app/VERSION', 'w').write(json.load(open('/app/release-manifest.json'))['version'] + '\\n')"
ARG COMPOSER_RELEASE_MANIFEST=""
LABEL org.dlux.composer.release-manifest="${COMPOSER_RELEASE_MANIFEST}"
# Reference wrappers for `composer check`: a deployment compares its start.sh /
# start.ps1 against the composer it is actually running, with no registry call.
COPY start.sh start.ps1 wrappers-history.json /app/wrappers/
# Tells a wrapper this image understands `update self --pin` (.composer-image),
# read with `docker image inspect` before anything from the image runs.
LABEL org.dlux.composer.image-pin="1"
COPY entrypoint.sh /app/entrypoint.sh
RUN chmod +x /app/entrypoint.sh

# Forward arguments from the wrapper script to the entrypoint router
ENTRYPOINT ["/app/entrypoint.sh"]
