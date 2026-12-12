# Release dependency locks

build.lock is the complete Python 3.11 release-builder dependency closure,
including pip/setuptools. test.lock is the complete artifact-test runtime closure.
Both are generated with pip-tools --generate-hashes --allow-unsafe; installation
must use pip --require-hashes. Lock changes require review and pip-audit.

The signed release workflow builds before installing any runtime dependencies,
in a dedicated build venv. It compares two fresh Git-tree builds and checks every
packaged product byte against the Git source. Artifact tests use a different
venv and install the product wheel with --no-deps. The signing job installs no
runtime Python dependencies.

Regenerate with Python 3.11:

    python -m piptools compile --generate-hashes --allow-unsafe --strip-extras --no-emit-index-url -o requirements/build.lock requirements/build.in
    python -m piptools compile --generate-hashes --allow-unsafe --strip-extras --no-emit-index-url -o requirements/test.lock requirements/test.in
    pip-audit --disable-pip -r requirements/build.lock -r requirements/test.lock

No private index credentials or URLs belong in these files. Manual installation
and standalone tools retain their existing dependency interface. Signed updates
retain installed runtime dependencies and reject dependency-fingerprint changes;
this lock is not a silent production dependency migration.
